"""Real SQLite crash recovery (T23) and local DB corruption (T26) fault tests (Issue #13).

Exercises TV1 (`src.core.recovery.verify_snapshot_integrity`) against TV3's real
SQLite `NodeStorage` (WAL + synchronous=FULL) to verify:
- T23: Crash before, mid-transaction (atomic rollback), or after `apply_committed_block`
  never leaves debited balances without a committed block and never double-applies.
- T26: Direct SQLite tampering of `accounts`, `blocks`, or missing historical rows is
  caught on startup as `CORRUPTED_LEDGER` before a validator can vote blindly.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from src.api.schemas import AccountState, FinalizedBlock, GenesisRecord
from src.consensus import ConsensusChainContext, verify_certificate, verify_proposal
from src.core.execution import ChainContext, LedgerSnapshot, build_block, validate_block
from src.core.genesis import build_genesis
from src.core.keys import generate_private_key_hex, public_key_hex
from src.core.models import address_from_public_key
from src.core.primitives import NODE_IDS, PROTOCOL_VERSION, VIEW, ValidationError
from src.core.recovery import verify_snapshot_integrity
from src.core.signing import build_signed_transaction, context_signing_bytes, sign_message
from src.storage import ExecutionResult as StorageExecutionResult
from src.storage import NodeStorage, StorageConflictError, StorageUnavailableError

TS_BASE = 1_763_784_000_000


def _core_snapshot(storage: NodeStorage) -> LedgerSnapshot:
    snap = storage.load_snapshot()
    accounts = [
        {"address": acc.address, "balance": acc.balance, "nonce": acc.nonce}
        for acc in sorted(snap.accounts.values(), key=lambda item: item.address)
    ]
    # Preserve state_hash read from node_metadata so metadata-only tampering is caught.
    return replace(
        LedgerSnapshot.from_accounts(snap.committed_height, snap.tip_hash, accounts),
        state_hash=snap.state_hash,
    )


def _load_blocks_from_sqlite(db_path: Path, chain_id: str) -> list[dict[str, Any]]:
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT block_json FROM blocks WHERE chain_id = ? AND height >= 1 ORDER BY height ASC",
            (chain_id,),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _make_finalized(
    block: dict[str, Any],
    validator_priv: dict[str, str],
    consensus_ctx: ConsensusChainContext,
) -> FinalizedBlock:
    header = block["header"]
    prop_ctx = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": header["chain_id"],
        "height": header["height"],
        "view": VIEW,
        "phase": "PROPOSE",
        "block_hash": block["block_hash"],
        "sender_id": "node1",
    }
    proposal: dict[str, Any] = {
        **prop_ctx,
        "signature": sign_message(validator_priv["node1"], context_signing_bytes(prop_ctx)),
        "block": block,
    }
    verify_proposal(proposal, consensus_ctx)

    signatures = {}
    for nid in ("node1", "node2", "node3"):
        vote_ctx = {**prop_ctx, "phase": "COMMIT", "sender_id": nid}
        signatures[nid] = sign_message(validator_priv[nid], context_signing_bytes(vote_ctx))

    cert = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": header["chain_id"],
        "height": header["height"],
        "view": VIEW,
        "block_hash": block["block_hash"],
        "signatures": signatures,
    }
    verify_certificate(
        cert, consensus_ctx, height=header["height"], phase="COMMIT", block_hash=block["block_hash"]
    )
    return FinalizedBlock.model_validate({"proposal": proposal, "certificate": cert})


def _apply_validated(
    storage: NodeStorage, finalized: FinalizedBlock, core_ctx: ChainContext
) -> str:
    base_storage = storage.load_snapshot()
    base_core = _core_snapshot(storage)
    exec_res = validate_block(finalized.proposal.block.model_dump(), base_core, core_ctx)
    storage_res = StorageExecutionResult(
        state_hash=exec_res.state_hash,
        updated_accounts={
            acc["address"]: AccountState(
                address=acc["address"], balance=acc["balance"], nonce=acc["nonce"]
            )
            for acc in exec_res.changed_accounts
        },
        tx_ids=exec_res.tx_ids,
    )
    return storage.apply_committed_block(finalized, base_storage, storage_res).status


def _setup_sqlite_env(tmp_path: Path) -> dict[str, Any]:
    validator_priv = {nid: generate_private_key_hex() for nid in NODE_IDS}
    validator_pub = {nid: public_key_hex(priv) for nid, priv in validator_priv.items()}
    alice_priv = generate_private_key_hex()
    bob_priv = generate_private_key_hex()
    alice_addr = address_from_public_key(public_key_hex(alice_priv))
    bob_addr = address_from_public_key(public_key_hex(bob_priv))

    record = build_genesis("minivoting-w4-fault", validator_pub, {alice_addr: 100, bob_addr: 50})
    core_ctx = ChainContext.from_genesis_record(record)
    consensus_ctx = ConsensusChainContext.from_genesis_record(record)
    db_path = tmp_path / "node1.sqlite"
    storage = NodeStorage(db_path, chain_id=core_ctx.chain_id)
    storage.initialize_genesis(GenesisRecord.model_validate(record))
    return {
        "db_path": db_path,
        "storage": storage,
        "core_ctx": core_ctx,
        "consensus_ctx": consensus_ctx,
        "validator_priv": validator_priv,
        "alice": (alice_priv, alice_addr),
        "bob": (bob_priv, bob_addr),
    }


def test_t23_crash_before_mid_and_after_sqlite_atomic_commit(tmp_path: Path) -> None:
    env = _setup_sqlite_env(tmp_path)
    db_path: Path = env["db_path"]
    storage: NodeStorage = env["storage"]
    core_ctx: ChainContext = env["core_ctx"]
    consensus_ctx: ConsensusChainContext = env["consensus_ctx"]
    alice_priv, alice_addr = env["alice"]
    _, bob_addr = env["bob"]

    tx1 = build_signed_transaction(
        alice_priv, chain_id=core_ctx.chain_id, recipient=bob_addr, amount=30, nonce=1
    )
    block1 = build_block(_core_snapshot(storage), [tx1], core_ctx, timestamp_ms=TS_BASE)
    finalized1 = _make_finalized(block1, env["validator_priv"], consensus_ctx)

    # 1. Crash BEFORE commit: DB stays at genesis and passes integrity check.
    reopened_before = NodeStorage(db_path, chain_id=core_ctx.chain_id)
    assert reopened_before.load_snapshot().committed_height == 0
    verify_snapshot_integrity(
        _core_snapshot(reopened_before),
        _load_blocks_from_sqlite(db_path, core_ctx.chain_id),
        core_ctx,
    )

    # 2. Crash MID-TRANSACTION: fail on accounts write after blocks/tx inserts.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TRIGGER fail_mid_commit BEFORE UPDATE ON accounts
            BEGIN
                SELECT RAISE(ABORT, 'simulated_mid_tx_crash');
            END;
            """
        )
    with pytest.raises((StorageConflictError, StorageUnavailableError, sqlite3.Error)):
        _apply_validated(reopened_before, finalized1, core_ctx)

    # Atomic rollback: no partial block row and no debited balance on disk.
    reopened_mid = NodeStorage(db_path, chain_id=core_ctx.chain_id)
    mid_snap = reopened_mid.load_snapshot()
    assert mid_snap.committed_height == 0
    assert mid_snap.accounts[alice_addr].balance == 100
    assert mid_snap.accounts[bob_addr].balance == 50
    assert _load_blocks_from_sqlite(db_path, core_ctx.chain_id) == []
    verify_snapshot_integrity(_core_snapshot(reopened_mid), [], core_ctx)

    # Remove injected fault -> commit succeeds cleanly.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_mid_commit")
    assert _apply_validated(reopened_mid, finalized1, core_ctx) == "APPLIED"

    # 3. Crash AFTER commit + restart redelivery -> DUPLICATE, no double-apply.
    reopened_after = NodeStorage(db_path, chain_id=core_ctx.chain_id)
    dup_res = reopened_after.apply_committed_block(
        finalized1,
        reopened_after.load_snapshot(),
        StorageExecutionResult(
            state_hash=block1["header"]["state_hash"],
            updated_accounts={},
            tx_ids=(tx1["tx_id"],),
        ),
    )
    assert dup_res.status == "DUPLICATE"
    final_snap = reopened_after.load_snapshot()
    assert final_snap.committed_height == 1
    assert final_snap.accounts[alice_addr].balance == 70
    assert final_snap.accounts[bob_addr].balance == 80
    verify_snapshot_integrity(
        _core_snapshot(reopened_after),
        _load_blocks_from_sqlite(db_path, core_ctx.chain_id),
        core_ctx,
    )


def test_t26_direct_sqlite_tampering_is_caught_on_startup(tmp_path: Path) -> None:
    env = _setup_sqlite_env(tmp_path)
    db_path: Path = env["db_path"]
    storage: NodeStorage = env["storage"]
    core_ctx: ChainContext = env["core_ctx"]
    consensus_ctx: ConsensusChainContext = env["consensus_ctx"]
    alice_priv, alice_addr = env["alice"]
    bob_priv, bob_addr = env["bob"]

    tx1 = build_signed_transaction(
        alice_priv, chain_id=core_ctx.chain_id, recipient=bob_addr, amount=20, nonce=1
    )
    b1 = build_block(_core_snapshot(storage), [tx1], core_ctx, timestamp_ms=TS_BASE)
    assert (
        _apply_validated(
            storage, _make_finalized(b1, env["validator_priv"], consensus_ctx), core_ctx
        )
        == "APPLIED"
    )

    tx2 = build_signed_transaction(
        bob_priv, chain_id=core_ctx.chain_id, recipient=alice_addr, amount=10, nonce=1
    )
    b2 = build_block(_core_snapshot(storage), [tx2], core_ctx, timestamp_ms=TS_BASE + 1000)
    assert (
        _apply_validated(
            storage, _make_finalized(b2, env["validator_priv"], consensus_ctx), core_ctx
        )
        == "APPLIED"
    )

    # Baseline: clean DB passes startup integrity verification.
    good_state_hash = storage.load_snapshot().state_hash
    verify_snapshot_integrity(
        _core_snapshot(storage), _load_blocks_from_sqlite(db_path, core_ctx.chain_id), core_ctx
    )

    def _assert_corrupted() -> None:
        reopened = NodeStorage(db_path, chain_id=core_ctx.chain_id)
        with pytest.raises(ValidationError) as exc:
            verify_snapshot_integrity(
                _core_snapshot(reopened),
                _load_blocks_from_sqlite(db_path, core_ctx.chain_id),
                core_ctx,
            )
        assert exc.value.code == "CORRUPTED_LEDGER"

    # Tamper A (metadata-only): alter only node_metadata.state_hash; accounts & blocks untouched.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE node_metadata SET value = ? WHERE key = 'state_hash'", ("f" * 64,))
    _assert_corrupted()

    # Restore metadata, then Tamper B: silently inflate Alice's balance in accounts table.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE node_metadata SET value = ? WHERE key = 'state_hash'", (good_state_hash,)
        )
        conn.execute(
            "UPDATE accounts SET balance = 999 WHERE chain_id = ? AND address = ?",
            (core_ctx.chain_id, alice_addr),
        )
    _assert_corrupted()

    # Restore balance, then Tamper C: alter historical block_json at height 1.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE accounts SET balance = 90 WHERE chain_id = ? AND address = ?",
            (core_ctx.chain_id, alice_addr),
        )
        tampered_b1 = json.loads(json.dumps(b1))
        tampered_b1["transactions"][0]["amount"] = 21
        conn.execute(
            "UPDATE blocks SET block_json = ? WHERE chain_id = ? AND height = 1",
            (json.dumps(tampered_b1), core_ctx.chain_id),
        )
    _assert_corrupted()

    # Tamper D: delete height-1 block row while metadata still claims height 2.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM blocks WHERE chain_id = ? AND height = 1", (core_ctx.chain_id,))
    _assert_corrupted()
