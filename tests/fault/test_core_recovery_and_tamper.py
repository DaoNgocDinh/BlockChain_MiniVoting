"""Fault tests for double spend, cross-block replay, tamper and recovery (Issue #13 / T26)."""

import copy
from dataclasses import dataclass

import pytest

from src.core.execution import (
    ChainContext,
    LedgerSnapshot,
    build_block,
    execute_block,
    validate_block,
)
from src.core.genesis import build_genesis
from src.core.keys import generate_private_key_hex, public_key_hex
from src.core.mempool import Mempool
from src.core.models import address_from_public_key, compute_block_hash
from src.core.primitives import NODE_IDS, ValidationError
from src.core.recovery import replay_chain, verify_snapshot_integrity
from src.core.signing import build_signed_transaction

TS = 1_763_784_000_000


@dataclass(frozen=True)
class _Wallet:
    private_key: str
    address: str


@dataclass(frozen=True)
class _Env:
    context: ChainContext
    genesis_snapshot: LedgerSnapshot
    alice: _Wallet
    bob: _Wallet
    carol: _Wallet

    def tx(self, sender: _Wallet, recipient: _Wallet, amount: int, nonce: int):
        return build_signed_transaction(
            sender.private_key,
            chain_id=self.context.chain_id,
            recipient=recipient.address,
            amount=amount,
            nonce=nonce,
        )

    def commit(self, snapshot: LedgerSnapshot, txs, *, ts_offset: int = 0):
        block = build_block(snapshot, txs, self.context, timestamp_ms=TS + ts_offset)
        result = validate_block(block, snapshot, self.context)
        next_snap = LedgerSnapshot.from_accounts(
            snapshot.committed_height + 1, block["block_hash"], result.accounts
        )
        return block, next_snap


@pytest.fixture
def env() -> _Env:
    def make_wallet() -> _Wallet:
        priv = generate_private_key_hex()
        return _Wallet(priv, address_from_public_key(public_key_hex(priv)))

    alice, bob, carol = make_wallet(), make_wallet(), make_wallet()
    validators = {node: public_key_hex(generate_private_key_hex()) for node in NODE_IDS}
    record = build_genesis("minivoting-fault", validators, {alice.address: 100, bob.address: 50})
    context = ChainContext.from_genesis_record(record)
    return _Env(context, LedgerSnapshot.genesis(context), alice, bob, carol)


def _build_three_block_chain(env: _Env):
    b1, s1 = env.commit(env.genesis_snapshot, [env.tx(env.alice, env.bob, 40, 1)], ts_offset=1000)
    b2, s2 = env.commit(s1, [env.tx(env.bob, env.carol, 30, 1)], ts_offset=2000)
    b3, s3 = env.commit(
        s2,
        [env.tx(env.alice, env.carol, 60, 2), env.tx(env.carol, env.alice, 10, 1)],
        ts_offset=3000,
    )
    return [b1, b2, b3], [s1, s2, s3]


def test_deterministic_multi_block_replay_matches_stored_snapshot(env: _Env):
    blocks, snapshots = _build_three_block_chain(env)
    report_a = verify_snapshot_integrity(snapshots[-1], blocks, env.context)
    report_b = replay_chain(blocks, env.context)

    assert report_a.snapshot == snapshots[-1]
    assert report_a.snapshot.state_hash == report_b.snapshot.state_hash
    assert len(report_a.applied_tx_ids) == 4

    balances = {
        acc["address"]: (acc["balance"], acc["nonce"]) for acc in report_a.snapshot.accounts
    }
    assert balances[env.alice.address] == (10, 2)
    assert balances[env.bob.address] == (60, 1)
    assert balances[env.carol.address] == (80, 1)


def test_double_spend_across_blocks_and_competing_mempool_tx_is_blocked(env: _Env):
    # Alice has 100. Two competing txs each try to spend 70 (same nonce or next nonce).
    tx_to_bob = env.tx(env.alice, env.bob, 70, 1)
    tx_to_carol_same_nonce = env.tx(env.alice, env.carol, 70, 1)
    tx_to_carol_next_nonce = env.tx(env.alice, env.carol, 70, 2)

    pool = Mempool()
    pool.admit_transaction(tx_to_bob, env.genesis_snapshot, env.context, now_s=1.0)
    with pytest.raises(ValidationError) as exc:
        pool.admit_transaction(tx_to_carol_same_nonce, env.genesis_snapshot, env.context, now_s=2.0)
    assert exc.value.code == "PENDING_CONFLICT"

    # Commit tx_to_bob in block 1 -> Alice has 30 left.
    _, snap1 = env.commit(env.genesis_snapshot, [tx_to_bob])
    pool.reconcile_committed(snap1, env.context, [tx_to_bob["tx_id"]], now_s=3.0)

    # Spending 70 again at nonce 2 fails with INSUFFICIENT_FUNDS.
    with pytest.raises(ValidationError) as exc:
        execute_block(snap1, [tx_to_carol_next_nonce], env.context)
    assert exc.value.code == "INSUFFICIENT_FUNDS"


def test_cross_block_replay_of_historical_tx_is_rejected(env: _Env):
    tx1 = env.tx(env.alice, env.bob, 10, 1)
    b1, snap1 = env.commit(env.genesis_snapshot, [tx1], ts_offset=1000)
    b2, snap2 = env.commit(snap1, [env.tx(env.bob, env.carol, 5, 1)], ts_offset=2000)

    # Replaying tx1 at block 3 is rejected by nonce check.
    with pytest.raises(ValidationError) as exc:
        execute_block(snap2, [tx1], env.context)
    assert exc.value.code == "NONCE_CONFLICT"

    # Full chain replay confirms only the 2 valid blocks applied.
    report = verify_snapshot_integrity(snap2, [b1, b2], env.context)
    assert report.applied_tx_ids == {tx1["tx_id"], b2["transactions"][0]["tx_id"]}


def test_t26_debited_balance_without_committed_block_is_detected(env: _Env):
    # Simulates a partial/corrupted state where balance was debited but no block was committed.
    corrupted_accounts = [
        {"address": env.alice.address, "balance": 80, "nonce": 1},
        {"address": env.bob.address, "balance": 70, "nonce": 0},
    ]
    corrupted_snapshot = LedgerSnapshot.from_accounts(
        0, env.context.genesis_hash, sorted(corrupted_accounts, key=lambda a: a["address"])
    )
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(corrupted_snapshot, [], env.context)
    assert exc.value.code == "CORRUPTED_LEDGER"


def test_t26_tampered_stored_state_hash_is_detected(env: _Env):
    blocks, snapshots = _build_three_block_chain(env)
    tampered = LedgerSnapshot(
        committed_height=snapshots[-1].committed_height,
        tip_hash=snapshots[-1].tip_hash,
        state_hash="f" * 64,
        accounts=snapshots[-1].accounts,
    )
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(tampered, blocks, env.context)
    assert exc.value.code == "CORRUPTED_LEDGER"


def test_t26_tampered_historical_block_in_local_storage_is_detected(env: _Env):
    blocks, snapshots = _build_three_block_chain(env)

    # Case 1: Tamper historical tx amount in block 1.
    bad_tx_blocks = copy.deepcopy(blocks)
    bad_tx_blocks[0]["transactions"][0]["amount"] = 99
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(snapshots[-1], bad_tx_blocks, env.context)
    assert exc.value.code == "CORRUPTED_LEDGER"

    # Case 2: Tamper header timestamp and re-hash block 2 (breaks block 3 prev_hash link).
    bad_link_blocks = copy.deepcopy(blocks)
    bad_link_blocks[1]["header"]["timestamp_ms"] += 1
    bad_link_blocks[1]["block_hash"] = compute_block_hash(bad_link_blocks[1]["header"])
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(snapshots[-1], bad_link_blocks, env.context)
    assert exc.value.code == "CORRUPTED_LEDGER"


def test_t26_missing_middle_block_or_truncated_chain_is_detected(env: _Env):
    blocks, snapshots = _build_three_block_chain(env)

    # Missing block 2 breaks height/prev_hash continuity.
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(snapshots[-1], [blocks[0], blocks[2]], env.context)
    assert exc.value.code == "CORRUPTED_LEDGER"

    # Truncated block list does not match stored committed_height / tip_hash.
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(snapshots[-1], blocks[:2], env.context)
    assert exc.value.code == "CORRUPTED_LEDGER"
