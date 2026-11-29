"""Unit tests for Mempool admission, deterministic selection, reconciliation and T05."""

import pytest

from src.core.execution import LedgerSnapshot, build_block, validate_block
from src.core.mempool import AdmissionResult, Mempool
from src.core.primitives import ValidationError, api_error_code

TS = 1_763_784_000_000


def _expect(code, func, *args, **kwargs):
    with pytest.raises(ValidationError) as exc:
        func(*args, **kwargs)
    assert exc.value.code == code


def test_admit_new_and_idempotent_retry_do_not_mutate_snapshot(chain):
    pool = Mempool()
    tx = chain.tx(chain.alice, chain.bob, 20, 1)

    first = pool.admit_transaction(tx, chain.snapshot, chain.context, now_s=10.0)
    assert first == AdmissionResult(tx_id=tx["tx_id"], admission="accepted", status="pending")
    assert len(pool) == 1
    assert pool.lookup(tx["tx_id"], now_s=10.0) == ("pending", None)

    # Retrying the exact same tx_id is idempotent and does not duplicate.
    retry = pool.admit_transaction(tx, chain.snapshot, chain.context, now_s=20.0)
    assert retry == AdmissionResult(tx_id=tx["tx_id"], admission="already-known", status="pending")
    assert len(pool) == 1

    # Snapshot balances remain untouched while tx is only pending.
    balances = {acc["address"]: acc["balance"] for acc in chain.snapshot.accounts}
    assert balances[chain.alice.address] == 100
    assert balances[chain.bob.address] == 50


def test_t05_committed_retry_returns_already_known_committed_and_never_reapplies(chain):
    pool = Mempool()
    tx = chain.tx(chain.alice, chain.bob, 20, 1)
    pool.admit_transaction(tx, chain.snapshot, chain.context, now_s=1.0)

    selected = pool.select_for_proposal(chain.snapshot, chain.context, now_s=2.0)
    assert [item["tx_id"] for item in selected] == [tx["tx_id"]]

    block = build_block(chain.snapshot, selected, chain.context, timestamp_ms=TS)
    result = validate_block(block, chain.snapshot, chain.context)
    after = LedgerSnapshot.from_accounts(1, block["block_hash"], result.accounts)
    committed_ids = set(result.tx_ids)

    removed = pool.reconcile_committed(after, chain.context, committed_ids, now_s=3.0)
    assert removed == [tx["tx_id"]]
    assert len(pool) == 0

    # Retrying the committed tx returns already-known committed without re-admitting.
    retry = pool.admit_transaction(
        tx, after, chain.context, committed_tx_ids=committed_ids, now_s=4.0
    )
    assert retry == AdmissionResult(
        tx_id=tx["tx_id"], admission="already-known", status="committed"
    )
    assert len(pool) == 0

    # Replay of the same block from genesis produces the exact same state hash.
    replayed = validate_block(block, chain.snapshot, chain.context)
    assert replayed.state_hash == result.state_hash
    assert replayed.accounts == result.accounts


def test_pending_conflict_and_capacity_limit(chain):
    pool = Mempool(max_size=1)
    tx_alice_1 = chain.tx(chain.alice, chain.bob, 10, 1)
    tx_alice_alt = chain.tx(chain.alice, chain.carol, 15, 1)
    tx_bob_1 = chain.tx(chain.bob, chain.carol, 5, 1)

    pool.admit_transaction(tx_alice_1, chain.snapshot, chain.context, now_s=1.0)
    _expect(
        "PENDING_CONFLICT",
        pool.admit_transaction,
        tx_alice_alt,
        chain.snapshot,
        chain.context,
        now_s=2.0,
    )
    _expect(
        "MEMPOOL_FULL",
        pool.admit_transaction,
        tx_bob_1,
        chain.snapshot,
        chain.context,
        now_s=2.0,
    )
    assert api_error_code("PENDING_CONFLICT") == "PENDING_CONFLICT"
    assert api_error_code("MEMPOOL_FULL") == "MEMPOOL_FULL"


def test_invalid_signature_is_rejected_even_if_tx_id_is_known(chain):
    pool = Mempool()
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    pool.admit_transaction(tx, chain.snapshot, chain.context, now_s=1.0)

    bad = dict(tx, signature="0" * 128)
    _expect("INVALID_SIGNATURE", pool.admit_transaction, bad, chain.snapshot, chain.context)


def test_deterministic_selection_order_is_independent_of_arrival_order(chain):
    tx_alice = chain.tx(chain.alice, chain.carol, 10, 1)
    tx_bob = chain.tx(chain.bob, chain.carol, 10, 1)

    pool_ab = Mempool()
    pool_ab.admit_transaction(tx_alice, chain.snapshot, chain.context, now_s=1.0)
    pool_ab.admit_transaction(tx_bob, chain.snapshot, chain.context, now_s=2.0)

    pool_ba = Mempool()
    pool_ba.admit_transaction(tx_bob, chain.snapshot, chain.context, now_s=1.0)
    pool_ba.admit_transaction(tx_alice, chain.snapshot, chain.context, now_s=2.0)

    sel_ab = pool_ab.select_for_proposal(chain.snapshot, chain.context, now_s=3.0)
    sel_ba = pool_ba.select_for_proposal(chain.snapshot, chain.context, now_s=3.0)
    assert [t["tx_id"] for t in sel_ab] == [t["tx_id"] for t in sel_ba]
    assert len(sel_ab) == 2


def test_ttl_expiration_moves_tx_to_rejected_and_allows_resubmission(chain):
    pool = Mempool(ttl_s=300.0)
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    pool.admit_transaction(tx, chain.snapshot, chain.context, now_s=0.0)

    assert pool.lookup(tx["tx_id"], now_s=299.0) == ("pending", None)
    assert pool.lookup(tx["tx_id"], now_s=300.0) == ("rejected", "MEMPOOL_EXPIRED")
    assert len(pool) == 0

    # Rejected trace does not block resubmitting a still-valid transaction.
    again = pool.admit_transaction(tx, chain.snapshot, chain.context, now_s=310.0)
    assert again == AdmissionResult(tx_id=tx["tx_id"], admission="accepted", status="pending")
    assert pool.lookup(tx["tx_id"], now_s=310.0) == ("pending", None)


def test_reconcile_evicts_conflicting_pending_tx_with_reason(chain):
    pool = Mempool()
    tx_local = chain.tx(chain.alice, chain.bob, 10, 1)
    tx_other = chain.tx(chain.alice, chain.carol, 20, 1)
    pool.admit_transaction(tx_local, chain.snapshot, chain.context, now_s=1.0)

    # Another block commits tx_other for alice nonce 1; tx_local becomes stale.
    block = build_block(chain.snapshot, [tx_other], chain.context, timestamp_ms=TS)
    result = validate_block(block, chain.snapshot, chain.context)
    after = LedgerSnapshot.from_accounts(1, block["block_hash"], result.accounts)

    evicted = pool.reconcile_committed(after, chain.context, result.tx_ids, now_s=5.0)
    assert evicted == [tx_local["tx_id"]]
    assert pool.lookup(tx_local["tx_id"], now_s=5.0) == ("rejected", "NONCE_CONFLICT")
