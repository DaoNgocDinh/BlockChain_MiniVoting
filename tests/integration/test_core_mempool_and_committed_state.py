"""Integration tests for Mempool, Core execution, Consensus certs and SQLite storage (Issue #9).

Verifies T05/T11 acceptance criteria across TV1 (`src.core`), TV2 (`src.consensus`)
and TV3 (`src.storage`):
- Pending transactions in Mempool never mutate committed SQLite balances/nonces.
- Deterministic proposal selection -> build_block -> 3/4 COMMIT certificate ->
  validate_block -> atomic NodeStorage.apply_committed_block -> Mempool reconcile.
- Retrying a committed transaction or FinalizedBlock is idempotent (at-most-once).
- Replaying the committed chain from genesis yields identical state_hash/balances/nonces.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.api.schemas import AccountState, FinalizedBlock, GenesisRecord
from src.consensus import ConsensusChainContext, verify_certificate, verify_proposal
from src.core.execution import (
    ChainContext,
    LedgerSnapshot,
    build_block,
    validate_block,
)
from src.core.genesis import build_genesis
from src.core.keys import generate_private_key_hex, public_key_hex
from src.core.mempool import AdmissionResult, Mempool
from src.core.models import address_from_public_key
from src.core.primitives import NODE_IDS, PROTOCOL_VERSION, VIEW
from src.core.signing import build_signed_transaction, context_signing_bytes, sign_message
from src.storage import ExecutionResult as StorageExecutionResult
from src.storage import NodeStorage

TS_BASE = 1_763_784_000_000


def _core_snapshot_from_storage(storage: NodeStorage) -> LedgerSnapshot:
    snap = storage.load_snapshot()
    accounts = [
        {"address": acc.address, "balance": acc.balance, "nonce": acc.nonce}
        for acc in sorted(snap.accounts.values(), key=lambda item: item.address)
    ]
    return LedgerSnapshot.from_accounts(snap.committed_height, snap.tip_hash, accounts)


def _sign_finalized_block(
    block: dict[str, Any],
    validator_keys: dict[str, str],
    consensus_ctx: ConsensusChainContext,
) -> FinalizedBlock:
    header = block["header"]
    proposal_ctx = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": header["chain_id"],
        "height": header["height"],
        "view": VIEW,
        "phase": "PROPOSE",
        "block_hash": block["block_hash"],
        "sender_id": "node1",
    }
    proposal: dict[str, Any] = {
        **proposal_ctx,
        "signature": sign_message(validator_keys["node1"], context_signing_bytes(proposal_ctx)),
        "block": block,
    }
    verify_proposal(proposal, consensus_ctx)

    # 3/4 quorum COMMIT signatures from distinct validators (node1, node2, node3).
    signatures: dict[str, str] = {}
    for node_id in ("node1", "node2", "node3"):
        vote_ctx = {
            "protocol_version": PROTOCOL_VERSION,
            "chain_id": header["chain_id"],
            "height": header["height"],
            "view": VIEW,
            "phase": "COMMIT",
            "block_hash": block["block_hash"],
            "sender_id": node_id,
        }
        signatures[node_id] = sign_message(validator_keys[node_id], context_signing_bytes(vote_ctx))

    certificate: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": header["chain_id"],
        "height": header["height"],
        "view": VIEW,
        "block_hash": block["block_hash"],
        "signatures": signatures,
    }
    verify_certificate(
        certificate,
        consensus_ctx,
        height=header["height"],
        phase="COMMIT",
        block_hash=block["block_hash"],
    )
    return FinalizedBlock.model_validate({"proposal": proposal, "certificate": certificate})


def _setup_cluster_env(tmp_path: Path, db_name: str = "node1.sqlite") -> dict[str, Any]:
    validator_priv = {node_id: generate_private_key_hex() for node_id in NODE_IDS}
    validator_pub = {nid: public_key_hex(priv) for nid, priv in validator_priv.items()}

    alice_priv = generate_private_key_hex()
    bob_priv = generate_private_key_hex()
    carol_priv = generate_private_key_hex()
    alice_addr = address_from_public_key(public_key_hex(alice_priv))
    bob_addr = address_from_public_key(public_key_hex(bob_priv))
    carol_addr = address_from_public_key(public_key_hex(carol_priv))

    record = build_genesis(
        "minivoting-w3-int",
        validator_pub,
        {alice_addr: 100, bob_addr: 50},
    )
    core_ctx = ChainContext.from_genesis_record(record)
    consensus_ctx = ConsensusChainContext.from_genesis_record(record)
    storage = NodeStorage(tmp_path / db_name, chain_id=core_ctx.chain_id)
    storage.initialize_genesis(GenesisRecord.model_validate(record))
    return {
        "record": record,
        "validator_priv": validator_priv,
        "core_ctx": core_ctx,
        "consensus_ctx": consensus_ctx,
        "storage": storage,
        "alice": (alice_priv, alice_addr),
        "bob": (bob_priv, bob_addr),
        "carol": (carol_priv, carol_addr),
    }


def _commit_block_to_storage(
    storage: NodeStorage,
    finalized: FinalizedBlock,
    core_ctx: ChainContext,
) -> tuple[str, LedgerSnapshot]:
    base_storage = storage.load_snapshot()
    base_core = _core_snapshot_from_storage(storage)
    block_dict = finalized.proposal.block.model_dump()
    core_result = validate_block(block_dict, base_core, core_ctx)

    storage_result = StorageExecutionResult(
        state_hash=core_result.state_hash,
        updated_accounts={
            acc["address"]: AccountState(
                address=acc["address"], balance=acc["balance"], nonce=acc["nonce"]
            )
            for acc in core_result.changed_accounts
        },
        tx_ids=core_result.tx_ids,
    )
    apply_res = storage.apply_committed_block(finalized, base_storage, storage_result)
    return apply_res.status, _core_snapshot_from_storage(storage)


def test_mempool_pending_does_not_mutate_committed_sqlite_snapshot(tmp_path: Path) -> None:
    env = _setup_cluster_env(tmp_path)
    storage: NodeStorage = env["storage"]
    core_ctx: ChainContext = env["core_ctx"]
    alice_priv, alice_addr = env["alice"]
    _, bob_addr = env["bob"]

    pool = Mempool()
    tx = build_signed_transaction(
        alice_priv, chain_id=core_ctx.chain_id, recipient=bob_addr, amount=30, nonce=1
    )
    before_snap = _core_snapshot_from_storage(storage)
    res = pool.admit_transaction(tx, before_snap, core_ctx, now_s=1.0)
    assert res == AdmissionResult(tx_id=tx["tx_id"], admission="accepted", status="pending")

    # SQLite committed snapshot must remain completely unchanged before COMMIT.
    after_snap = storage.load_snapshot()
    assert after_snap.committed_height == 0
    assert after_snap.accounts[alice_addr].balance == 100
    assert after_snap.accounts[alice_addr].nonce == 0
    assert after_snap.accounts[bob_addr].balance == 50


def test_t05_t11_mempool_proposer_consensus_cert_and_atomic_sqlite_commit(tmp_path: Path) -> None:
    env = _setup_cluster_env(tmp_path)
    storage: NodeStorage = env["storage"]
    core_ctx: ChainContext = env["core_ctx"]
    consensus_ctx: ConsensusChainContext = env["consensus_ctx"]
    alice_priv, alice_addr = env["alice"]
    bob_priv, bob_addr = env["bob"]
    carol_priv, carol_addr = env["carol"]

    pool = Mempool()
    tx1 = build_signed_transaction(
        alice_priv, chain_id=core_ctx.chain_id, recipient=carol_addr, amount=40, nonce=1
    )
    tx2 = build_signed_transaction(
        bob_priv, chain_id=core_ctx.chain_id, recipient=alice_addr, amount=10, nonce=1
    )

    snap0 = _core_snapshot_from_storage(storage)
    pool.admit_transaction(tx1, snap0, core_ctx, now_s=1.0)
    pool.admit_transaction(tx2, snap0, core_ctx, now_s=2.0)

    # Height 1: deterministic selection -> build_block -> 3/4 COMMIT -> atomic SQLite apply.
    batch1 = pool.select_for_proposal(snap0, core_ctx, timestamp_ms=TS_BASE, now_s=3.0)
    assert len(batch1) == 2
    block1 = build_block(snap0, batch1, core_ctx, timestamp_ms=TS_BASE)
    finalized1 = _sign_finalized_block(block1, env["validator_priv"], consensus_ctx)

    status1, snap1 = _commit_block_to_storage(storage, finalized1, core_ctx)
    assert status1 == "APPLIED"
    assert snap1.committed_height == 1

    committed_ids = {tx1["tx_id"], tx2["tx_id"]}
    pool.reconcile_committed(snap1, core_ctx, committed_ids, now_s=4.0)
    assert len(pool) == 0

    # T05: retrying already-committed tx returns already-known/committed, never re-applies.
    retry_mempool = pool.admit_transaction(
        tx1, snap1, core_ctx, committed_tx_ids=committed_ids, now_s=5.0
    )
    assert retry_mempool == AdmissionResult(
        tx_id=tx1["tx_id"], admission="already-known", status="committed"
    )
    assert len(pool) == 0

    # T11: re-applying the same FinalizedBlock to SQLite returns DUPLICATE with no double-apply.
    dup_res = storage.apply_committed_block(
        finalized1,
        storage.load_snapshot(),
        StorageExecutionResult(
            state_hash=block1["header"]["state_hash"],
            updated_accounts={},
            tx_ids=(tx1["tx_id"], tx2["tx_id"]),
        ),
    )
    assert dup_res.status == "DUPLICATE"

    # Height 2: carol spends coins received in height 1.
    tx3 = build_signed_transaction(
        carol_priv, chain_id=core_ctx.chain_id, recipient=bob_addr, amount=15, nonce=1
    )
    pool.admit_transaction(tx3, snap1, core_ctx, committed_tx_ids=committed_ids, now_s=6.0)
    batch2 = pool.select_for_proposal(snap1, core_ctx, timestamp_ms=TS_BASE + 1000, now_s=7.0)
    block2 = build_block(snap1, batch2, core_ctx, timestamp_ms=TS_BASE + 1000)
    finalized2 = _sign_finalized_block(block2, env["validator_priv"], consensus_ctx)
    status2, snap2 = _commit_block_to_storage(storage, finalized2, core_ctx)
    assert status2 == "APPLIED"
    assert snap2.committed_height == 2

    # Verify committed SQLite balances/nonces and tx index.
    final_storage_snap = storage.load_snapshot()
    assert final_storage_snap.accounts[alice_addr].balance == 70
    assert final_storage_snap.accounts[alice_addr].nonce == 1
    assert final_storage_snap.accounts[bob_addr].balance == 55
    assert final_storage_snap.accounts[bob_addr].nonce == 1
    assert final_storage_snap.accounts[carol_addr].balance == 25
    assert final_storage_snap.accounts[carol_addr].nonce == 1
    tx1_record = storage.get_committed_transaction(tx1["tx_id"])
    tx3_record = storage.get_committed_transaction(tx3["tx_id"])
    assert tx1_record is not None and tx1_record.height == 1
    assert tx3_record is not None and tx3_record.height == 2

    # Replay same two finalized blocks onto a fresh SQLite DB -> identical state_hash & accounts.
    replica = NodeStorage(tmp_path / "replica.sqlite", chain_id=core_ctx.chain_id)
    replica.initialize_genesis(GenesisRecord.model_validate(env["record"]))
    for finalized in (finalized1, finalized2):
        st, _ = _commit_block_to_storage(replica, finalized, core_ctx)
        assert st == "APPLIED"

    replica_snap = replica.load_snapshot()
    assert replica_snap.committed_height == final_storage_snap.committed_height
    assert replica_snap.tip_hash == final_storage_snap.tip_hash
    assert replica_snap.state_hash == final_storage_snap.state_hash
    assert replica_snap.accounts == final_storage_snap.accounts
