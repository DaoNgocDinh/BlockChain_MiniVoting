"""T23 abrupt child-process crash tests against real SQLite WAL storage (Issue #13).

Spawns a real child Python process that calls `os._exit(...)` without running
Python cleanup/rollback at three points around `NodeStorage.apply_committed_block`:
1. `before_apply` (exit 91): before opening the commit transaction.
2. `mid_tx` (exit 92): via SQLite trace callback on the first `UPDATE node_metadata`
   (after blocks/certificates/committed_transactions/accounts writes, before COMMIT).
3. `after_apply` (exit 93): immediately after `apply_committed_block` returns APPLIED.

The parent process reopens the DB, verifies all tables (`blocks`, `certificates`,
`committed_transactions`, `accounts`, `node_metadata`), runs `verify_snapshot_integrity`,
and checks idempotent `DUPLICATE` redelivery after commit.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from src.api.schemas import AccountState, FinalizedBlock, GenesisRecord
from src.core.execution import ChainContext, LedgerSnapshot, build_block, validate_block
from src.core.primitives import ValidationError
from src.core.recovery import verify_snapshot_integrity
from src.core.signing import build_signed_transaction
from src.storage import ExecutionResult as StorageExecutionResult
from src.storage import NodeStorage
from tests.fault.test_core_sqlite_crash_and_corruption import (
    TS_BASE,
    _core_snapshot,
    _load_blocks_from_sqlite,
    _make_finalized,
    _setup_sqlite_env,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXIT_CODES = {"before_apply": 91, "mid_tx": 92, "after_apply": 93}


def _table_counts(db_path: Path, chain_id: str) -> tuple[int, int, int]:
    with closing(sqlite3.connect(db_path)) as conn:
        blocks = conn.execute(
            "SELECT COUNT(*) FROM blocks WHERE chain_id = ? AND height >= 1", (chain_id,)
        ).fetchone()[0]
        certs = conn.execute(
            "SELECT COUNT(*) FROM certificates WHERE chain_id = ?", (chain_id,)
        ).fetchone()[0]
        txs = conn.execute(
            "SELECT COUNT(*) FROM committed_transactions WHERE chain_id = ?", (chain_id,)
        ).fetchone()[0]
    return int(blocks), int(certs), int(txs)


def _run_crash_worker(payload_file: Path, mode: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(payload_file), mode],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _worker_main(payload_path: Path, mode: str) -> None:
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    db_path = Path(payload["db_path"])
    chain_id = str(payload["chain_id"])
    finalized = FinalizedBlock.model_validate(payload["finalized"])
    core_ctx = ChainContext.from_genesis_record(payload["genesis_record"])

    class TracingStorage(NodeStorage):
        def _open_connection(self, *, write: bool) -> sqlite3.Connection:
            conn = super()._open_connection(write=write)
            if write and mode == "mid_tx":

                def _trace(sql: str) -> None:
                    # Fires after blocks/certificates/committed_transactions/accounts inserts,
                    # right before node_metadata update and COMMIT.
                    if "UPDATE node_metadata" in sql:
                        os._exit(EXIT_CODES["mid_tx"])

                conn.set_trace_callback(_trace)
            return conn

    storage = TracingStorage(db_path, chain_id=chain_id)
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

    if mode == "before_apply":
        os._exit(EXIT_CODES["before_apply"])

    apply_res = storage.apply_committed_block(finalized, base_storage, storage_res)
    if mode == "after_apply" and apply_res.status == "APPLIED":
        os._exit(EXIT_CODES["after_apply"])
    os._exit(1)


@pytest.mark.parametrize("mode", ["before_apply", "mid_tx", "after_apply"])
def test_t23_abrupt_process_termination_recovers_atomically(tmp_path: Path, mode: str) -> None:
    env = _setup_sqlite_env(tmp_path)
    db_path: Path = env["db_path"]
    storage: NodeStorage = env["storage"]
    core_ctx: ChainContext = env["core_ctx"]
    consensus_ctx = env["consensus_ctx"]
    alice_priv, alice_addr = env["alice"]
    _, bob_addr = env["bob"]

    genesis_snap = storage.load_snapshot()
    tx1 = build_signed_transaction(
        alice_priv, chain_id=core_ctx.chain_id, recipient=bob_addr, amount=30, nonce=1
    )
    block1 = build_block(_core_snapshot(storage), [tx1], core_ctx, timestamp_ms=TS_BASE)
    finalized1 = _make_finalized(block1, env["validator_priv"], consensus_ctx)

    payload_file = tmp_path / f"worker_{mode}.json"
    genesis_record = GenesisRecord(
        genesis=dict(core_ctx.genesis), genesis_hash=core_ctx.genesis_hash
    ).model_dump()
    payload_file.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "chain_id": core_ctx.chain_id,
                "genesis_record": genesis_record,
                "finalized": finalized1.model_dump(),
            }
        ),
        encoding="utf-8",
    )

    proc = _run_crash_worker(payload_file, mode)
    assert proc.returncode == EXIT_CODES[mode], (
        f"worker {mode} exited with {proc.returncode}, stderr={proc.stderr!r}"
    )

    reopened = NodeStorage(db_path, chain_id=core_ctx.chain_id)
    snap = reopened.load_snapshot()
    blocks = _load_blocks_from_sqlite(db_path, core_ctx.chain_id)
    counts = _table_counts(db_path, core_ctx.chain_id)

    if mode in ("before_apply", "mid_tx"):
        assert snap.committed_height == 0
        assert snap.tip_hash == genesis_snap.tip_hash
        assert snap.state_hash == genesis_snap.state_hash
        assert (snap.accounts[alice_addr].balance, snap.accounts[alice_addr].nonce) == (100, 0)
        assert (snap.accounts[bob_addr].balance, snap.accounts[bob_addr].nonce) == (50, 0)
        assert counts == (0, 0, 0)
        assert blocks == []
        verify_snapshot_integrity(_core_snapshot(reopened), blocks, core_ctx)
    else:
        assert snap.committed_height == 1
        assert snap.tip_hash == block1["block_hash"]
        assert snap.state_hash == block1["header"]["state_hash"]
        assert (snap.accounts[alice_addr].balance, snap.accounts[alice_addr].nonce) == (70, 1)
        assert (snap.accounts[bob_addr].balance, snap.accounts[bob_addr].nonce) == (80, 0)
        assert counts == (1, 1, 1)
        tx_rec = reopened.get_committed_transaction(tx1["tx_id"])
        assert tx_rec is not None and tx_rec.height == 1
        verify_snapshot_integrity(_core_snapshot(reopened), blocks, core_ctx)

        # Redelivering the committed block after restart must return DUPLICATE with no mutation.
        dup = reopened.apply_committed_block(
            finalized1,
            reopened.load_snapshot(),
            StorageExecutionResult(
                state_hash=block1["header"]["state_hash"],
                updated_accounts={},
                tx_ids=(tx1["tx_id"],),
            ),
        )
        assert dup.status == "DUPLICATE"
        assert reopened.load_snapshot() == snap


def test_t26_verify_snapshot_integrity_normalizes_malformed_accounts_to_corrupted_ledger(
    tmp_path: Path,
) -> None:
    env = _setup_sqlite_env(tmp_path)
    core_ctx: ChainContext = env["core_ctx"]
    _, alice_addr = env["alice"]
    malformed = LedgerSnapshot(
        committed_height=0,
        tip_hash=core_ctx.genesis_hash,
        state_hash=core_ctx.genesis_hash,
        accounts=({"address": alice_addr, "balance": -1, "nonce": 0},),
    )
    with pytest.raises(ValidationError) as exc:
        verify_snapshot_integrity(malformed, [], core_ctx)
    assert exc.value.code == "CORRUPTED_LEDGER"


if __name__ == "__main__":
    _worker_main(Path(sys.argv[1]), sys.argv[2])
