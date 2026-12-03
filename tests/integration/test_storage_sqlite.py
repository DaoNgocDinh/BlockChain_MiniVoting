"""Durable SQLite repository integration tests for MiniVoting v1 (Issue #7).

Covers docs/module-interfaces.md §3 and test matrix T05, T11, T17, T23, T26, T29:
- WAL + synchronous=FULL verification on write connections
- Genesis initialization idempotency and context mismatch rejection
- Persist-Before-Send lifecycle (leader proposal, atomic lock + PREPARE, PreparedCert + COMMIT)
- Recovery state restoration across simulated restarts
- Concurrent conflicting persist_prepare race (T29)
- Order-independent idempotent equivocation evidence (T17)
- Atomic apply_committed_block (APPLIED, DUPLICATE, STALE_SNAPSHOT, CONFLICTING_FINALIZED)
- Conflicting local lock override by valid finalized block (T26)
- Full rollback on duplicate tx_id and DB CHECK constraints
- SQLITE_BUSY contention mapping to StorageBusyError
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from src.api.schemas import (
    AccountState,
    CommitCertificate,
    FinalizedBlock,
    GenesisRecord,
    PreparedCertificate,
    Proposal,
    Vote,
)
from src.storage import (
    ExecutionResult,
    NodeStorage,
    StorageBusyError,
    StorageConflictError,
    StorageNotFoundError,
    compute_accounts_state_hash,
)

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"


def _load_wire_fixture() -> dict[str, Any]:
    with open(FIXTURE_PATH, encoding="utf-8") as f:
        return json.load(f)


def _alt_hash(hex_char: str) -> str:
    return hex_char * 64


def _alt_sig(hex_char: str) -> str:
    return hex_char * 128


def _make_conflicting_proposal(proposal: Proposal, new_block_hash: str) -> Proposal:
    raw = proposal.model_dump()
    raw["block_hash"] = new_block_hash
    raw["block"]["block_hash"] = new_block_hash
    raw["signature"] = _alt_sig("a")
    return Proposal.model_validate(raw)


def _make_conflicting_vote(vote: Vote, new_block_hash: str, sig_char: str = "b") -> Vote:
    raw = vote.model_dump()
    raw["block_hash"] = new_block_hash
    raw["signature"] = _alt_sig(sig_char)
    return Vote.model_validate(raw)


def _make_height2_finalized(
    fixture: dict[str, Any],
    prev_hash: str,
    *,
    block_hash: str,
    reuse_tx_id: str | None = None,
) -> tuple[FinalizedBlock, ExecutionResult]:
    raw = json.loads(json.dumps(fixture["finalized_block"]))
    tx = raw["proposal"]["block"]["transactions"][0]
    tx["nonce"] = 2
    tx["amount"] = 10
    if reuse_tx_id is not None:
        tx["tx_id"] = reuse_tx_id
    else:
        tx["tx_id"] = _alt_hash("9")

    accounts_h2 = [
        AccountState(
            address="067bd8fae4ca0c3d10cc3502783ac051adb7e9f53ef17b4da7acd2430605c7d0",
            balance=70,
            nonce=2,
        ),
        AccountState(
            address="202a38ef89aef92d549d836af42d331a53ace4b2ae1b53a98cc44c18757f7151",
            balance=30,
            nonce=0,
        ),
        AccountState(
            address="48f65017a2c1c73f2f66452ba515d9384068f03be46184fdab356141c626fe84",
            balance=0,
            nonce=0,
        ),
    ]
    state_hash_h2 = compute_accounts_state_hash(accounts_h2)

    header = raw["proposal"]["block"]["header"]
    header["height"] = 2
    header["prev_hash"] = prev_hash
    header["timestamp_ms"] = 1763784005000
    header["state_hash"] = state_hash_h2
    raw["proposal"]["height"] = 2
    raw["proposal"]["block_hash"] = block_hash
    raw["proposal"]["block"]["block_hash"] = block_hash
    raw["certificate"]["height"] = 2
    raw["certificate"]["block_hash"] = block_hash

    finalized = FinalizedBlock.model_validate(raw)
    exec_result = ExecutionResult(
        state_hash=state_hash_h2,
        updated_accounts={acc.address: acc for acc in accounts_h2},
        tx_ids=(tx["tx_id"],),
    )
    return finalized, exec_result


def test_durability_pragmas_wal_and_full_verified(tmp_path: Path) -> None:
    db_path = tmp_path / "node1" / "ledger.sqlite"
    storage = NodeStorage(db_path, chain_id="minivoting-wire-test-1")

    journal_mode, synchronous = storage.verify_durability_pragmas()
    assert journal_mode == "wal"
    assert synchronous == 2  # SQLite PRAGMA synchronous = FULL


def test_genesis_init_idempotent_and_rejects_mismatch(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    chain_id = genesis_record.genesis.chain_id
    storage = NodeStorage(tmp_path / "node1" / "ledger.sqlite", chain_id=chain_id)

    with pytest.raises(StorageNotFoundError) as exc_info:
        storage.load_snapshot()
    assert exc_info.value.code == "CONSENSUS_NOT_READY"

    snap1 = storage.initialize_genesis(genesis_record)
    assert snap1.committed_height == 0
    assert snap1.target_height == 1
    assert snap1.tip_hash == genesis_record.genesis_hash
    assert len(snap1.accounts) == 2

    # Idempotent replay on restart returns exact same snapshot.
    snap2 = storage.initialize_genesis(genesis_record)
    assert snap2 == snap1

    # Conflicting genesis hash must be rejected.
    bad_genesis_raw = genesis_record.model_dump()
    bad_genesis_raw["genesis_hash"] = _alt_hash("f")
    bad_genesis = GenesisRecord.model_validate(bad_genesis_raw)
    with pytest.raises(StorageConflictError) as conflict_exc:
        storage.initialize_genesis(bad_genesis)
    assert conflict_exc.value.code == "CONTEXT_MISMATCH"

    # Wrong chain_id must be rejected.
    wrong_chain_storage = NodeStorage(tmp_path / "node2" / "ledger.sqlite", chain_id="other-chain")
    with pytest.raises(StorageConflictError) as chain_exc:
        wrong_chain_storage.initialize_genesis(genesis_record)
    assert chain_exc.value.code == "CONTEXT_MISMATCH"


def test_persist_before_send_lifecycle_and_restart_recovery(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized = FinalizedBlock.model_validate(fixture["finalized_block"])
    proposal = finalized.proposal
    own_prepare = Vote.model_validate(fixture["prepare_votes"][0])
    prepared_cert = PreparedCertificate.model_validate(fixture["prepared_certificate"])
    own_commit = Vote.model_validate(fixture["commit_votes"][0])

    db_path = tmp_path / "node1" / "ledger.sqlite"
    storage = NodeStorage(db_path, chain_id=genesis_record.genesis.chain_id)
    base = storage.initialize_genesis(genesis_record)

    # 1. Leader proposal persistence is idempotent and rejects conflicting hash.
    saved_prop = storage.persist_leader_proposal(proposal, base)
    assert saved_prop == proposal
    assert storage.persist_leader_proposal(proposal, base) == proposal

    conflicting_prop = _make_conflicting_proposal(proposal, _alt_hash("c"))
    with pytest.raises(StorageConflictError) as prop_err:
        storage.persist_leader_proposal(conflicting_prop, base)
    assert prop_err.value.code == "PROPOSAL_CONFLICT"

    # 2. Atomic persist_prepare locks height + writes own PREPARE.
    saved_prepare = storage.persist_prepare(proposal, own_prepare, base)
    assert saved_prepare == own_prepare

    # Replay returns verbatim persisted vote (even if caller passes a newly constructed object).
    replayed_prepare = storage.persist_prepare(proposal, own_prepare, base)
    assert replayed_prepare.signature == own_prepare.signature

    # Conflicting hash at same height is rejected before any vote can be sent.
    conflicting_prepare = _make_conflicting_vote(own_prepare, _alt_hash("c"), "d")
    with pytest.raises(StorageConflictError) as lock_err:
        storage.persist_prepare(conflicting_prop, conflicting_prepare, base)
    assert lock_err.value.code == "PROPOSAL_CONFLICT"

    # 3. Atomic persist_commit writes PreparedCertificate + own COMMIT.
    saved_commit = storage.persist_commit(prepared_cert, own_commit, base)
    assert saved_commit == own_commit
    assert storage.persist_commit(prepared_cert, own_commit, base).signature == own_commit.signature

    conflicting_cert_raw = prepared_cert.model_dump()
    conflicting_cert_raw["block_hash"] = _alt_hash("e")
    conflicting_cert = PreparedCertificate.model_validate(conflicting_cert_raw)
    conflicting_commit = _make_conflicting_vote(own_commit, _alt_hash("e"), "e")
    with pytest.raises(StorageConflictError) as commit_err:
        storage.persist_commit(conflicting_cert, conflicting_commit, base)
    assert commit_err.value.code == "VOTE_CONFLICT"

    # 4. Simulated process restart with a fresh NodeStorage instance recovers exact round state.
    restarted = NodeStorage(db_path, chain_id=genesis_record.genesis.chain_id)
    recovery = restarted.load_recovery_state()
    assert recovery.target_height == 1
    assert recovery.pending_proposal == proposal
    assert recovery.locked_block_hash == proposal.block_hash
    assert recovery.own_prepare_vote == own_prepare
    assert recovery.prepared_certificate == prepared_cert
    assert recovery.own_commit_vote == own_commit
    assert restarted.get_own_signed_vote(1, "PREPARE") == own_prepare
    assert restarted.get_own_signed_vote(1, "COMMIT") == own_commit
    assert restarted.get_proposal(1) == proposal


def test_persist_commit_requires_matching_lock_and_own_prepare(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal
    prepared_cert = PreparedCertificate.model_validate(fixture["prepared_certificate"])
    own_commit = Vote.model_validate(fixture["commit_votes"][0])

    storage = NodeStorage(
        tmp_path / "node2" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    base = storage.initialize_genesis(genesis_record)
    storage.persist_leader_proposal(proposal, base)

    with pytest.raises(StorageConflictError) as exc_info:
        storage.persist_commit(prepared_cert, own_commit, base)
    assert exc_info.value.code == "VOTE_CONFLICT"


def test_concurrent_persist_prepare_conflict_allows_single_winner_t29(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal_a = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal
    vote_a = Vote.model_validate(fixture["prepare_votes"][1])

    proposal_b = _make_conflicting_proposal(proposal_a, _alt_hash("b"))
    vote_b = _make_conflicting_vote(vote_a, _alt_hash("b"), "f")

    storage = NodeStorage(
        tmp_path / "node2" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    base = storage.initialize_genesis(genesis_record)

    barrier = threading.Barrier(2)
    successes: list[str] = []
    conflicts: list[str] = []
    unexpected: list[Exception] = []
    result_lock = threading.Lock()

    def worker(prop: Proposal, vote: Vote) -> None:
        barrier.wait()
        try:
            saved = storage.persist_prepare(prop, vote, base)
            with result_lock:
                successes.append(saved.block_hash)
        except StorageConflictError as exc:
            with result_lock:
                conflicts.append(exc.code)
        except Exception as exc:  # pragma: no cover - assertion catches unexpected errors
            with result_lock:
                unexpected.append(exc)

    t1 = threading.Thread(target=worker, args=(proposal_a, vote_a))
    t2 = threading.Thread(target=worker, args=(proposal_b, vote_b))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert unexpected == []
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0] in {"PROPOSAL_CONFLICT", "VOTE_CONFLICT"}

    winner_hash = successes[0]
    recovery = storage.load_recovery_state()
    assert recovery.locked_block_hash == winner_hash
    assert recovery.own_prepare_vote is not None
    assert recovery.own_prepare_vote.block_hash == winner_hash
    assert recovery.pending_proposal is not None
    assert recovery.pending_proposal.block_hash == winner_hash


def test_equivocation_evidence_order_independent_and_idempotent_t17(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    vote_a = Vote.model_validate(fixture["prepare_votes"][1])
    vote_b = _make_conflicting_vote(vote_a, _alt_hash("f"), "e")

    storage_ab = NodeStorage(
        tmp_path / "node3_ab" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    storage_ba = NodeStorage(
        tmp_path / "node3_ba" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    storage_ab.initialize_genesis(genesis_record)
    storage_ba.initialize_genesis(genesis_record)

    # First save records vote_a; duplicate -> (False, None); conflict -> (False, vote_a).
    assert storage_ab.save_received_vote(vote_a) == (True, None)
    assert storage_ab.save_received_vote(vote_a) == (False, None)
    is_new, conflicting = storage_ab.save_received_vote(vote_b)
    assert is_new is False
    assert conflicting == vote_a

    # Save in (A, B) then replay in (B, A) on DB1; save in (B, A) on DB2.
    storage_ab.save_equivocation_evidence(vote_a, vote_b)
    storage_ab.save_equivocation_evidence(vote_b, vote_a)
    storage_ba.save_equivocation_evidence(vote_b, vote_a)

    eq_ab = storage_ab.list_equivocations(height=1)
    eq_ba = storage_ba.list_equivocations(height=1)
    assert len(eq_ab) == 1
    assert len(eq_ba) == 1
    assert eq_ab[0].vote_a == eq_ba[0].vote_a
    assert eq_ab[0].vote_b == eq_ba[0].vote_b
    assert eq_ab[0].vote_a.block_hash < eq_ab[0].vote_b.block_hash


def test_atomic_apply_committed_block_updates_ledger_and_preserves_audit_history(
    tmp_path: Path,
) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized = FinalizedBlock.model_validate(fixture["finalized_block"])
    post_state = [AccountState.model_validate(item) for item in fixture["post_state"]]
    own_prepare = Vote.model_validate(fixture["prepare_votes"][0])
    prepared_cert = PreparedCertificate.model_validate(fixture["prepared_certificate"])
    own_commit = Vote.model_validate(fixture["commit_votes"][0])
    byzantine_a = Vote.model_validate(fixture["prepare_votes"][2])
    byzantine_b = _make_conflicting_vote(byzantine_a, _alt_hash("d"), "d")

    # Verify our canonical state hash matches wire-v1.json fixture exactly.
    computed_state_hash = compute_accounts_state_hash(post_state)
    assert computed_state_hash == finalized.proposal.block.header.state_hash

    storage = NodeStorage(
        tmp_path / "node1" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    base = storage.initialize_genesis(genesis_record)
    storage.persist_prepare(finalized.proposal, own_prepare, base)
    storage.persist_commit(prepared_cert, own_commit, base)
    storage.save_equivocation_evidence(byzantine_a, byzantine_b)

    exec_result = ExecutionResult(
        state_hash=computed_state_hash,
        updated_accounts={acc.address: acc for acc in post_state},
        tx_ids=(finalized.proposal.block.transactions[0].tx_id,),
    )
    apply_result = storage.apply_committed_block(finalized, base, exec_result)
    assert apply_result.status == "APPLIED"
    assert apply_result.committed_height == 1
    assert apply_result.tip_hash == finalized.proposal.block_hash

    # Verify consistent snapshot + account queries + block pagination + tx index.
    snap = storage.load_snapshot()
    assert snap.committed_height == 1
    assert snap.target_height == 2
    assert snap.tip_hash == finalized.proposal.block_hash
    assert snap.state_hash == computed_state_hash

    sender_addr = "067bd8fae4ca0c3d10cc3502783ac051adb7e9f53ef17b4da7acd2430605c7d0"
    recipient_addr = "202a38ef89aef92d549d836af42d331a53ace4b2ae1b53a98cc44c18757f7151"
    unseen_addr = _alt_hash("7")
    assert storage.get_account_view(sender_addr).account.balance == 80
    assert storage.get_account_view(sender_addr).account.nonce == 1
    assert storage.get_account_view(recipient_addr).account.balance == 20
    assert storage.get_account_view(unseen_addr).account.balance == 0
    assert storage.get_account_view(unseen_addr).account.nonce == 0

    tx_id = finalized.proposal.block.transactions[0].tx_id
    tx_rec = storage.get_committed_transaction(tx_id)
    assert tx_rec is not None
    assert tx_rec.height == 1
    assert tx_rec.tx_index == 0
    assert tx_rec.block_hash == finalized.proposal.block_hash

    assert storage.get_block_record(0) == genesis_record
    assert storage.get_block_record(1) == finalized
    assert storage.get_finalized(1) == finalized
    assert storage.get_proposal(1) == finalized.proposal

    page0 = storage.list_block_summaries(from_height=0, limit=1)
    assert len(page0.items) == 1
    assert page0.items[0].height == 0
    assert page0.next_from_height == 1
    assert page0.committed_height == 1

    page1 = storage.list_block_summaries(from_height=1, limit=20)
    assert len(page1.items) == 1
    assert page1.items[0].height == 1
    assert page1.items[0].transaction_count == 1
    assert page1.next_from_height is None

    # Locks and pending proposals cleaned for height 1, while own_votes & equivocations remain.
    recovery = storage.load_recovery_state()
    assert recovery.target_height == 2
    assert recovery.locked_block_hash is None
    assert recovery.pending_proposal is None
    assert recovery.equivocation_count == 1
    assert storage.get_own_signed_vote(1, "PREPARE") == own_prepare
    assert storage.get_own_signed_vote(1, "COMMIT") == own_commit
    assert len(storage.list_equivocations()) == 1

    # Signing for already-committed height <= committed_height is forbidden.
    with pytest.raises(StorageConflictError) as old_height_err:
        storage.persist_prepare(finalized.proposal, own_prepare, snap)
    assert old_height_err.value.code == "CONTEXT_MISMATCH"


def test_apply_committed_block_duplicate_stale_and_conflicting(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized = FinalizedBlock.model_validate(fixture["finalized_block"])
    post_state = [AccountState.model_validate(item) for item in fixture["post_state"]]
    exec_result = ExecutionResult(
        state_hash=finalized.proposal.block.header.state_hash,
        updated_accounts={acc.address: acc for acc in post_state},
        tx_ids=(finalized.proposal.block.transactions[0].tx_id,),
    )

    storage = NodeStorage(
        tmp_path / "node3" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    base_h0 = storage.initialize_genesis(genesis_record)

    assert storage.apply_committed_block(finalized, base_h0, exec_result).status == "APPLIED"

    # 1. Replay with a DIFFERENT valid signer subset for same block_hash returns DUPLICATE.
    alt_cert_raw = finalized.certificate.model_dump()
    alt_cert_raw["signatures"].pop("node3")
    alt_cert_raw["signatures"]["node4"] = _alt_sig("4")
    finalized_diff_cert = FinalizedBlock(
        proposal=finalized.proposal,
        certificate=CommitCertificate.model_validate(alt_cert_raw),
    )
    dup_res = storage.apply_committed_block(finalized_diff_cert, base_h0, exec_result)
    assert dup_res.status == "DUPLICATE"
    assert dup_res.committed_height == 1

    # 2. Same height with DIFFERENT block_hash returns CONFLICTING_FINALIZED without mutation.
    conflict_prop = _make_conflicting_proposal(finalized.proposal, _alt_hash("c"))
    conflict_cert_raw = finalized.certificate.model_dump()
    conflict_cert_raw["block_hash"] = _alt_hash("c")
    conflict_finalized = FinalizedBlock(
        proposal=conflict_prop,
        certificate=CommitCertificate.model_validate(conflict_cert_raw),
    )
    conflict_res = storage.apply_committed_block(conflict_finalized, base_h0, exec_result)
    assert conflict_res.status == "CONFLICTING_FINALIZED"
    assert storage.load_snapshot().tip_hash == finalized.proposal.block_hash

    # 3. Height 2 applied against stale base_h0 returns STALE_SNAPSHOT.
    finalized_h2, exec_h2 = _make_height2_finalized(
        fixture,
        prev_hash=finalized.proposal.block_hash,
        block_hash=_alt_hash("2"),
    )
    stale_res = storage.apply_committed_block(finalized_h2, base_h0, exec_h2)
    assert stale_res.status == "STALE_SNAPSHOT"
    assert storage.load_snapshot().committed_height == 1


def test_apply_committed_block_overrides_conflicting_local_lock_t26(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized = FinalizedBlock.model_validate(fixture["finalized_block"])
    post_state = [AccountState.model_validate(item) for item in fixture["post_state"]]

    # Node2 previously locked height 1 on an alternative proposal hash.
    alt_prop = _make_conflicting_proposal(finalized.proposal, _alt_hash("a"))
    alt_prepare = _make_conflicting_vote(
        Vote.model_validate(fixture["prepare_votes"][1]),
        _alt_hash("a"),
        "a",
    )

    storage = NodeStorage(
        tmp_path / "node2" / "ledger.sqlite",
        chain_id=genesis_record.genesis.chain_id,
    )
    base = storage.initialize_genesis(genesis_record)
    storage.persist_prepare(alt_prop, alt_prepare, base)
    assert storage.load_recovery_state().locked_block_hash == _alt_hash("a")

    # Later, node2 verifies and commits the finalized block with the canonical hash.
    exec_result = ExecutionResult(
        state_hash=finalized.proposal.block.header.state_hash,
        updated_accounts={acc.address: acc for acc in post_state},
        tx_ids=(finalized.proposal.block.transactions[0].tx_id,),
    )
    res = storage.apply_committed_block(finalized, base, exec_result)
    assert res.status == "APPLIED"
    assert res.tip_hash == finalized.proposal.block_hash

    # Stale lock & pending proposal are removed, while historical own PREPARE is preserved.
    recovery = storage.load_recovery_state()
    assert recovery.target_height == 2
    assert recovery.locked_block_hash is None
    assert recovery.pending_proposal is None
    assert storage.get_finalized(1) == finalized
    assert storage.get_own_signed_vote(1, "PREPARE") == alt_prepare


def test_apply_committed_block_rolls_back_on_duplicate_tx_and_check_constraints(
    tmp_path: Path,
) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized_h1 = FinalizedBlock.model_validate(fixture["finalized_block"])
    post_state = [AccountState.model_validate(item) for item in fixture["post_state"]]
    exec_h1 = ExecutionResult(
        state_hash=finalized_h1.proposal.block.header.state_hash,
        updated_accounts={acc.address: acc for acc in post_state},
        tx_ids=(finalized_h1.proposal.block.transactions[0].tx_id,),
    )

    db_path = tmp_path / "node4" / "ledger.sqlite"
    storage = NodeStorage(db_path, chain_id=genesis_record.genesis.chain_id)
    base_h0 = storage.initialize_genesis(genesis_record)
    assert storage.apply_committed_block(finalized_h1, base_h0, exec_h1).status == "APPLIED"

    base_h1 = storage.load_snapshot()
    # Build height 2 reusing height 1's tx_id -> must violate committed_transactions PK & rollback!
    dup_tx_id = finalized_h1.proposal.block.transactions[0].tx_id
    finalized_h2_dup, exec_h2_dup = _make_height2_finalized(
        fixture,
        prev_hash=finalized_h1.proposal.block_hash,
        block_hash=_alt_hash("3"),
        reuse_tx_id=dup_tx_id,
    )
    with pytest.raises(StorageConflictError) as exc_info:
        storage.apply_committed_block(finalized_h2_dup, base_h1, exec_h2_dup)
    assert exc_info.value.code == "ALREADY_COMMITTED"

    # Full rollback verified: height stays 1, block 2 absent, balances unchanged.
    after_rollback = storage.load_snapshot()
    assert after_rollback == base_h1
    assert storage.get_block_record(2) is None

    # Verify DB-level CHECK(balance >= 0) and CHECK(nonce >= 0) enforce invariants directly.
    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO accounts (chain_id, address, balance, nonce, updated_at_height)
                VALUES (?, ?, -1, 0, 1)
                """,
                (genesis_record.genesis.chain_id, _alt_hash("1")),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO accounts (chain_id, address, balance, nonce, updated_at_height)
                VALUES (?, ?, 10, -1, 1)
                """,
                (genesis_record.genesis.chain_id, _alt_hash("2")),
            )
    finally:
        conn.close()


def test_storage_busy_error_when_database_write_lock_held(tmp_path: Path) -> None:
    fixture = _load_wire_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal

    db_path = tmp_path / "node1" / "ledger.sqlite"
    storage = NodeStorage(
        db_path,
        chain_id=genesis_record.genesis.chain_id,
        busy_timeout_ms=50,
    )
    base = storage.initialize_genesis(genesis_record)

    # Acquire an exclusive write lock on a separate SQLite connection.
    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(StorageBusyError) as exc_info:
            storage.persist_leader_proposal(proposal, base)
        assert exc_info.value.code == "STORAGE_BUSY"
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    # Once contention clears, retrying the write succeeds cleanly.
    saved = storage.persist_leader_proposal(proposal, base)
    assert saved == proposal
