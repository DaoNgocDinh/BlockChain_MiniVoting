"""Durable per-node SQLite repository for MiniVoting v1.

Key design guarantees (docs/module-interfaces.md §3):
- Every write connection enforces and verifies PRAGMA journal_mode=WAL and
  PRAGMA synchronous=FULL before permitting consensus or ledger writes.
- Short-lived transactions only: connections open, transact, commit/rollback,
  and close inside each synchronous method — never held across HTTP awaits.
- SQLITE_BUSY / database locked errors after busy_timeout_ms map cleanly to
  StorageBusyError (HTTP 503 STORAGE_BUSY + Retry-After).
- Persist-Before-Send: persist_leader_proposal, persist_prepare (atomic lock +
  own PREPARE + proposal), and persist_commit (atomic prepared cert + own
  COMMIT) commit durably before any network broadcast.
- Atomic block commit: apply_committed_block writes block, certificate,
  committed tx index, account balances/nonces, metadata tip/state_hash, and
  cleans round lock/pending proposal in a single BEGIN IMMEDIATE transaction.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from src.api.schemas import (
    VIEW_FIXED,
    AccountState,
    AccountView,
    BlockPage,
    BlockRecord,
    BlockSummary,
    CommitCertificate,
    FinalizedBlock,
    GenesisRecord,
    PreparedCertificate,
    Proposal,
    Vote,
    VotePhase,
)
from src.storage.errors import (
    StorageBusyError,
    StorageConflictError,
    StorageNotFoundError,
    StorageUnavailableError,
)
from src.storage.schema import SCHEMA_STATEMENTS, SCHEMA_VERSION
from src.storage.types import (
    ApplyResult,
    EquivocationRecord,
    ExecutionResult,
    LedgerIntegrityBundle,
    LedgerSnapshot,
    RecoveryState,
    StoredBlockRow,
    StoredCommittedTxRow,
    TxIndexRecord,
)

_logger = logging.getLogger(__name__)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_accounts_state_hash(accounts: Sequence[AccountState]) -> str:
    """Compute v1 state_hash over accounts sorted strictly ascending by address."""
    ordered = [
        {"address": acc.address, "balance": acc.balance, "nonce": acc.nonce}
        for acc in sorted(accounts, key=lambda item: item.address)
    ]
    return hashlib.sha256(_canonical_json(ordered).encode("utf-8")).hexdigest()


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class NodeStorage:
    """Per-validator durable SQLite storage implementing module-interfaces.md §3."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        chain_id: str,
        busy_timeout_ms: int = 2000,
    ) -> None:
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be >= 0")
        self.db_path = Path(db_path).resolve()
        self.chain_id = chain_id
        self.busy_timeout_ms = busy_timeout_ms
        self._commit_listeners: list[Callable[[FinalizedBlock, ApplyResult], None]] = []
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def register_commit_listener(
        self,
        listener: Callable[[FinalizedBlock, ApplyResult], None],
    ) -> None:
        """Register a callback invoked strictly after a new block commits to SQLite."""
        self._commit_listeners.append(listener)

    def _open_connection(self, *, write: bool) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=max(self.busy_timeout_ms / 1000.0, 0.001),
                isolation_level=None,  # Explicit BEGIN / COMMIT / ROLLBACK control
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if write:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = FULL")
                # Read back and verify BOTH durability PRAGMAs on every write connection.
                actual_journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                actual_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
                if actual_journal != "wal":
                    conn.close()
                    conn = None
                    raise StorageUnavailableError(
                        f"Expected SQLite journal_mode='wal', got {actual_journal!r}"
                    )
                if actual_sync != 2:  # 2 == FULL
                    conn.close()
                    conn = None
                    raise StorageUnavailableError(
                        f"Expected SQLite synchronous=FULL (2), got {actual_sync!r}"
                    )
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
            if _is_busy_error(exc):
                raise StorageBusyError(str(exc)) from exc
            raise StorageUnavailableError(f"Failed to open SQLite database: {exc}") from exc
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            raise StorageUnavailableError(f"SQLite error while opening database: {exc}") from exc

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_connection(write=False)
        try:
            conn.execute("BEGIN DEFERRED")
            yield conn
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            self._safe_rollback(conn)
            if _is_busy_error(exc):
                raise StorageBusyError(str(exc)) from exc
            raise StorageUnavailableError(f"SQLite read error: {exc}") from exc
        except sqlite3.Error as exc:
            self._safe_rollback(conn)
            raise StorageUnavailableError(f"SQLite read error: {exc}") from exc
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_connection(write=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            self._safe_rollback(conn)
            if _is_busy_error(exc):
                raise StorageBusyError(str(exc)) from exc
            raise StorageUnavailableError(f"SQLite write error: {exc}") from exc
        except sqlite3.Error as exc:
            self._safe_rollback(conn)
            raise StorageUnavailableError(f"SQLite write error: {exc}") from exc
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()

    @staticmethod
    def _safe_rollback(conn: sqlite3.Connection) -> None:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _init_schema(self) -> None:
        with self._write_tx() as conn:
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)

    def verify_durability_pragmas(self) -> tuple[str, int]:
        """Open a write connection and return verified (journal_mode, synchronous)."""
        conn = self._open_connection(write=True)
        try:
            journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            return journal, sync
        finally:
            conn.close()

    # -------------------------------------------------------------------------
    # Genesis Initialization & Metadata Helpers
    # -------------------------------------------------------------------------

    def _read_metadata(self, conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT key, value FROM node_metadata").fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def _require_initialized_metadata(self, conn: sqlite3.Connection) -> dict[str, str]:
        meta = self._read_metadata(conn)
        if "genesis_hash" not in meta:
            raise StorageNotFoundError("CONSENSUS_NOT_READY", "Genesis has not been initialized.")
        if meta.get("chain_id") != self.chain_id:
            raise StorageConflictError(
                "CONTEXT_MISMATCH",
                f"Stored chain_id {meta.get('chain_id')!r} != configured {self.chain_id!r}.",
            )
        return meta

    def initialize_genesis(
        self,
        genesis_record: GenesisRecord,
        *,
        initial_state_hash: str | None = None,
    ) -> LedgerSnapshot:
        """Initialize genesis at height 0, or verify idempotent match on restart."""
        if genesis_record.genesis.chain_id != self.chain_id:
            raise StorageConflictError(
                "CONTEXT_MISMATCH",
                f"Genesis chain_id {genesis_record.genesis.chain_id!r} != {self.chain_id!r}.",
            )

        state_hash = (
            initial_state_hash
            if initial_state_hash is not None
            else compute_accounts_state_hash(genesis_record.genesis.accounts)
        )
        now_ms = _now_ms()

        with self._write_tx() as conn:
            meta = self._read_metadata(conn)
            if "genesis_hash" in meta:
                if (
                    meta.get("genesis_hash") != genesis_record.genesis_hash
                    or meta.get("chain_id") != self.chain_id
                ):
                    raise StorageConflictError(
                        "CONTEXT_MISMATCH",
                        "Existing database genesis_hash/chain_id does not match provided genesis.",
                    )
                return self._build_snapshot(conn, meta)

            record_json = _canonical_json(genesis_record.model_dump())
            metadata_rows = [
                ("schema_version", SCHEMA_VERSION),
                ("chain_id", self.chain_id),
                ("genesis_hash", genesis_record.genesis_hash),
                ("genesis_record_json", record_json),
                ("committed_height", "0"),
                ("tip_hash", genesis_record.genesis_hash),
                ("state_hash", state_hash),
            ]
            conn.executemany(
                "INSERT INTO node_metadata (key, value) VALUES (?, ?)",
                metadata_rows,
            )
            conn.execute(
                """
                INSERT INTO blocks (
                    chain_id, height, block_hash, prev_hash, proposer_id,
                    timestamp_ms, tx_list_hash, state_hash, transaction_count,
                    proposal_json, block_json, certificate_json, created_at_ms
                ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, ?, 0, NULL, ?, NULL, ?)
                """,
                (
                    self.chain_id,
                    0,
                    genesis_record.genesis_hash,
                    genesis_record.genesis.prev_hash,
                    state_hash,
                    record_json,
                    now_ms,
                ),
            )
            for account in genesis_record.genesis.accounts:
                conn.execute(
                    """
                    INSERT INTO accounts (chain_id, address, balance, nonce, updated_at_height)
                    VALUES (?, ?, ?, ?, 0)
                    """,
                    (self.chain_id, account.address, account.balance, account.nonce),
                )
            new_meta = self._read_metadata(conn)
            return self._build_snapshot(conn, new_meta)

    def _build_snapshot(self, conn: sqlite3.Connection, meta: dict[str, str]) -> LedgerSnapshot:
        rows = conn.execute(
            """
            SELECT address, balance, nonce
            FROM accounts
            WHERE chain_id = ?
            ORDER BY address ASC
            """,
            (self.chain_id,),
        ).fetchall()
        accounts = {
            str(row["address"]): AccountState(
                address=str(row["address"]),
                balance=int(row["balance"]),
                nonce=int(row["nonce"]),
            )
            for row in rows
        }
        return LedgerSnapshot(
            chain_id=self.chain_id,
            genesis_hash=meta["genesis_hash"],
            committed_height=int(meta["committed_height"]),
            tip_hash=meta["tip_hash"],
            state_hash=meta["state_hash"],
            accounts=accounts,
        )

    # -------------------------------------------------------------------------
    # Read Operations (module-interfaces.md §3)
    # -------------------------------------------------------------------------

    def load_snapshot(self) -> LedgerSnapshot:
        """Read committed metadata and account states in a single consistent snapshot."""
        with self._read_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            return self._build_snapshot(conn, meta)

    def load_recovery_state(self) -> RecoveryState:
        """Load committed snapshot plus durable round state for target_height."""
        with self._read_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            snapshot = self._build_snapshot(conn, meta)
            target_height = snapshot.target_height

            prop_row = conn.execute(
                """
                SELECT proposal_json FROM pending_proposals
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, target_height, VIEW_FIXED),
            ).fetchone()
            pending_proposal = (
                Proposal.model_validate_json(prop_row["proposal_json"])
                if prop_row is not None
                else None
            )

            lock_row = conn.execute(
                """
                SELECT block_hash FROM height_locks
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, target_height, VIEW_FIXED),
            ).fetchone()
            locked_block_hash = str(lock_row["block_hash"]) if lock_row is not None else None

            vote_rows = conn.execute(
                """
                SELECT phase, vote_json FROM own_votes
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, target_height, VIEW_FIXED),
            ).fetchall()
            own_prepare: Vote | None = None
            own_commit: Vote | None = None
            for row in vote_rows:
                if row["phase"] == "PREPARE":
                    own_prepare = Vote.model_validate_json(row["vote_json"])
                elif row["phase"] == "COMMIT":
                    own_commit = Vote.model_validate_json(row["vote_json"])

            cert_row = conn.execute(
                """
                SELECT certificate_json FROM certificates
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = 'PREPARE'
                """,
                (self.chain_id, target_height, VIEW_FIXED),
            ).fetchone()
            prepared_cert = (
                PreparedCertificate.model_validate_json(cert_row["certificate_json"])
                if cert_row is not None
                else None
            )

            eq_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM consensus_equivocations WHERE chain_id = ?",
                    (self.chain_id,),
                ).fetchone()[0]
            )

            return RecoveryState(
                snapshot=snapshot,
                target_height=target_height,
                pending_proposal=pending_proposal,
                locked_block_hash=locked_block_hash,
                own_prepare_vote=own_prepare,
                prepared_certificate=prepared_cert,
                own_commit_vote=own_commit,
                equivocation_count=eq_count,
            )

    def get_proposal(self, height: int) -> Proposal | None:
        """Fetch stored verified proposal from pending_proposals or committed blocks."""
        if height < 1:
            return None
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT proposal_json FROM pending_proposals
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, height, VIEW_FIXED),
            ).fetchone()
            if row is not None:
                return Proposal.model_validate_json(row["proposal_json"])

            block_row = conn.execute(
                """
                SELECT proposal_json FROM blocks
                WHERE chain_id = ? AND height = ? AND proposal_json IS NOT NULL
                """,
                (self.chain_id, height),
            ).fetchone()
            if block_row is not None:
                return Proposal.model_validate_json(block_row["proposal_json"])
            return None

    def get_own_signed_vote(self, height: int, phase: VotePhase) -> Vote | None:
        """Fetch verbatim persisted own vote for replay on retry/STALLED/restart."""
        if height < 1:
            return None
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT vote_json FROM own_votes
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = ?
                """,
                (self.chain_id, height, VIEW_FIXED, phase),
            ).fetchone()
            return Vote.model_validate_json(row["vote_json"]) if row is not None else None

    def get_finalized(self, height: int) -> FinalizedBlock | None:
        """Fetch committed FinalizedBlock (Proposal + CommitCertificate) for height >= 1."""
        if height < 1:
            return None
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT proposal_json, certificate_json FROM blocks
                WHERE chain_id = ? AND height = ?
                  AND proposal_json IS NOT NULL
                  AND certificate_json IS NOT NULL
                """,
                (self.chain_id, height),
            ).fetchone()
            if row is None:
                return None
            return FinalizedBlock(
                proposal=Proposal.model_validate_json(row["proposal_json"]),
                certificate=CommitCertificate.model_validate_json(row["certificate_json"]),
            )

    def get_block_record(self, height: int) -> BlockRecord | None:
        """Fetch GenesisRecord at height 0 or FinalizedBlock at positive height."""
        if height < 0:
            return None
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT proposal_json, block_json, certificate_json FROM blocks
                WHERE chain_id = ? AND height = ?
                """,
                (self.chain_id, height),
            ).fetchone()
            if row is None:
                return None
            if height == 0:
                return GenesisRecord.model_validate_json(row["block_json"])
            return FinalizedBlock(
                proposal=Proposal.model_validate_json(row["proposal_json"]),
                certificate=CommitCertificate.model_validate_json(row["certificate_json"]),
            )

    def list_block_summaries(self, from_height: int, limit: int) -> BlockPage:
        """Return paginated ascending committed block summaries in one snapshot."""
        with self._read_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            committed_height = int(meta["committed_height"])
            rows = conn.execute(
                """
                SELECT height, block_hash, timestamp_ms, transaction_count
                FROM blocks
                WHERE chain_id = ? AND height >= ?
                ORDER BY height ASC
                LIMIT ?
                """,
                (self.chain_id, from_height, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            items = [
                BlockSummary(
                    height=int(row["height"]),
                    block_hash=str(row["block_hash"]),
                    timestamp_ms=(
                        int(row["timestamp_ms"]) if row["timestamp_ms"] is not None else None
                    ),
                    transaction_count=int(row["transaction_count"]),
                )
                for row in page_rows
            ]
            next_from = (items[-1].height + 1) if (has_more and items) else None
            return BlockPage(
                items=items,
                next_from_height=next_from,
                committed_height=committed_height,
            )

    def get_account_view(self, address: str) -> AccountView:
        """Return committed account state (balance=0, nonce=0 if unseen) in one snapshot."""
        with self._read_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT balance, nonce FROM accounts
                WHERE chain_id = ? AND address = ?
                """,
                (self.chain_id, address),
            ).fetchone()
            if row is None:
                account = AccountState(address=address, balance=0, nonce=0)
            else:
                account = AccountState(
                    address=address,
                    balance=int(row["balance"]),
                    nonce=int(row["nonce"]),
                )
            return AccountView(
                account=account,
                committed_height=int(meta["committed_height"]),
                tip_hash=meta["tip_hash"],
            )

    def get_committed_transaction(self, tx_id: str) -> TxIndexRecord | None:
        """Lookup committed tx_id index."""
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT tx_id, height, block_hash, tx_index
                FROM committed_transactions
                WHERE chain_id = ? AND tx_id = ?
                """,
                (self.chain_id, tx_id),
            ).fetchone()
            if row is None:
                return None
            return TxIndexRecord(
                tx_id=str(row["tx_id"]),
                height=int(row["height"]),
                block_hash=str(row["block_hash"]),
                tx_index=int(row["tx_index"]),
            )

    def load_committed_finalized_blocks(self) -> list[FinalizedBlock]:
        """Load all committed FinalizedBlocks (height >= 1) in ascending height order."""
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            rows = conn.execute(
                """
                SELECT proposal_json, certificate_json
                FROM blocks
                WHERE chain_id = ? AND height >= 1
                ORDER BY height ASC
                """,
                (self.chain_id,),
            ).fetchall()
            blocks: list[FinalizedBlock] = []
            for row in rows:
                if row["proposal_json"] is None or row["certificate_json"] is None:
                    raise StorageConflictError(
                        "CORRUPTED_LEDGER",
                        "Committed block row is missing proposal_json or certificate_json.",
                    )
                blocks.append(
                    FinalizedBlock(
                        proposal=Proposal.model_validate_json(row["proposal_json"]),
                        certificate=CommitCertificate.model_validate_json(row["certificate_json"]),
                    )
                )
            return blocks

    def load_committed_tx_ids(self) -> frozenset[str]:
        """Load all tx_id values indexed in committed_transactions in one snapshot."""
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            rows = conn.execute(
                """
                SELECT tx_id FROM committed_transactions
                WHERE chain_id = ?
                """,
                (self.chain_id,),
            ).fetchall()
            return frozenset(str(row["tx_id"]) for row in rows)

    def load_integrity_bundle(self) -> LedgerIntegrityBundle:
        """Load metadata, accounts, blocks, and committed tx index atomically for startup replay."""
        with self._read_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            snapshot = self._build_snapshot(conn, meta)

            rows = conn.execute(
                """
                SELECT height, block_hash, prev_hash, proposer_id, timestamp_ms,
                       tx_list_hash, state_hash, transaction_count,
                       proposal_json, block_json, certificate_json
                FROM blocks
                WHERE chain_id = ?
                ORDER BY height ASC
                """,
                (self.chain_id,),
            ).fetchall()

            genesis_row: StoredBlockRow | None = None
            block_rows: list[StoredBlockRow] = []
            for row in rows:
                entry = StoredBlockRow(
                    height=int(row["height"]),
                    block_hash=str(row["block_hash"]),
                    prev_hash=str(row["prev_hash"]),
                    state_hash=str(row["state_hash"]),
                    transaction_count=int(row["transaction_count"]),
                    proposal_json=(
                        str(row["proposal_json"]) if row["proposal_json"] is not None else None
                    ),
                    block_json=str(row["block_json"]),
                    certificate_json=(
                        str(row["certificate_json"])
                        if row["certificate_json"] is not None
                        else None
                    ),
                    timestamp_ms=(
                        int(row["timestamp_ms"]) if row["timestamp_ms"] is not None else None
                    ),
                    proposer_id=(
                        str(row["proposer_id"]) if row["proposer_id"] is not None else None
                    ),
                    tx_list_hash=(
                        str(row["tx_list_hash"]) if row["tx_list_hash"] is not None else None
                    ),
                )
                if entry.height == 0:
                    genesis_row = entry
                else:
                    block_rows.append(entry)

            tx_rows = conn.execute(
                """
                SELECT tx_id, height, block_hash, tx_index, tx_json
                FROM committed_transactions
                WHERE chain_id = ?
                ORDER BY height ASC, tx_index ASC
                """,
                (self.chain_id,),
            ).fetchall()
            committed_tx_records = tuple(
                TxIndexRecord(
                    tx_id=str(row["tx_id"]),
                    height=int(row["height"]),
                    block_hash=str(row["block_hash"]),
                    tx_index=int(row["tx_index"]),
                )
                for row in tx_rows
            )
            committed_tx_rows = tuple(
                StoredCommittedTxRow(
                    tx_id=str(row["tx_id"]),
                    height=int(row["height"]),
                    block_hash=str(row["block_hash"]),
                    tx_index=int(row["tx_index"]),
                    tx_json=str(row["tx_json"]) if row["tx_json"] is not None else "",
                )
                for row in tx_rows
            )

            return LedgerIntegrityBundle(
                snapshot=snapshot,
                genesis_row=genesis_row,
                block_rows=tuple(block_rows),
                committed_tx_records=committed_tx_records,
                committed_tx_rows=committed_tx_rows,
            )

    def list_equivocations(self, height: int | None = None) -> list[EquivocationRecord]:
        """Return persisted Byzantine equivocation pairs for audit/reporting."""
        with self._read_tx() as conn:
            self._require_initialized_metadata(conn)
            if height is None:
                rows = conn.execute(
                    """
                    SELECT chain_id, height, view, phase, sender_id,
                           vote_a_json, vote_b_json, detected_at_ms
                    FROM consensus_equivocations
                    WHERE chain_id = ?
                    ORDER BY height ASC, phase ASC, sender_id ASC
                    """,
                    (self.chain_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT chain_id, height, view, phase, sender_id,
                           vote_a_json, vote_b_json, detected_at_ms
                    FROM consensus_equivocations
                    WHERE chain_id = ? AND height = ?
                    ORDER BY phase ASC, sender_id ASC
                    """,
                    (self.chain_id, height),
                ).fetchall()
            return [
                EquivocationRecord(
                    chain_id=str(row["chain_id"]),
                    height=int(row["height"]),
                    view=int(row["view"]),
                    phase=row["phase"],
                    sender_id=str(row["sender_id"]),
                    vote_a=Vote.model_validate_json(row["vote_a_json"]),
                    vote_b=Vote.model_validate_json(row["vote_b_json"]),
                    detected_at_ms=int(row["detected_at_ms"]),
                )
                for row in rows
            ]

    # -------------------------------------------------------------------------
    # Durable Persist-Before-Send Operations (module-interfaces.md §3)
    # -------------------------------------------------------------------------

    def _verify_base_matches(
        self, meta: dict[str, str], base: LedgerSnapshot, target_height: int
    ) -> None:
        current_height = int(meta["committed_height"])
        current_tip = meta["tip_hash"]
        current_state = meta["state_hash"]
        if target_height <= current_height:
            raise StorageConflictError(
                "CONTEXT_MISMATCH",
                f"Cannot sign or persist for already-committed height {target_height} "
                f"(committed_height={current_height}).",
            )
        if (
            current_height != base.committed_height
            or current_tip != base.tip_hash
            or current_state != base.state_hash
            or target_height != current_height + 1
        ):
            raise StorageConflictError(
                "CONTEXT_MISMATCH",
                f"Base snapshot stale or height mismatch: target={target_height}, "
                f"committed={current_height}, base={base.committed_height}.",
            )

    def persist_leader_proposal(self, proposal: Proposal, base: LedgerSnapshot) -> Proposal:
        """Persist leader's proposal durably before broadcasting PROPOSE."""
        if (
            proposal.chain_id != self.chain_id
            or proposal.block.header.chain_id != self.chain_id
            or proposal.height != proposal.block.header.height
            or proposal.block_hash != proposal.block.block_hash
        ):
            raise StorageConflictError(
                "CONTEXT_MISMATCH",
                "Proposal envelope and attached block context fields do not match.",
            )
        if proposal.block.header.prev_hash != base.tip_hash:
            raise StorageConflictError("CONTEXT_MISMATCH", "Proposal prev_hash != base tip_hash.")

        now_ms = _now_ms()
        with self._write_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            self._verify_base_matches(meta, base, proposal.height)

            existing = conn.execute(
                """
                SELECT block_hash, proposal_json FROM pending_proposals
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, proposal.height, proposal.view),
            ).fetchone()
            if existing is not None:
                if str(existing["block_hash"]) == proposal.block_hash:
                    return Proposal.model_validate_json(existing["proposal_json"])
                raise StorageConflictError(
                    "PROPOSAL_CONFLICT",
                    f"Conflicting proposal already saved at height {proposal.height}: "
                    f"existing={existing['block_hash']}, new={proposal.block_hash}.",
                )

            conn.execute(
                """
                INSERT INTO pending_proposals (
                    chain_id, height, view, block_hash, proposal_json, saved_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    self.chain_id,
                    proposal.height,
                    proposal.view,
                    proposal.block_hash,
                    _canonical_json(proposal.model_dump()),
                    now_ms,
                ),
            )
            return proposal

    def persist_prepare(
        self,
        proposal: Proposal,
        own_vote: Vote,
        base: LedgerSnapshot,
    ) -> Vote:
        """Atomically persist proposal + durable height lock + own PREPARE before sending."""
        if (
            proposal.chain_id != self.chain_id
            or proposal.block.header.chain_id != self.chain_id
            or own_vote.chain_id != self.chain_id
        ):
            raise StorageConflictError("CONTEXT_MISMATCH", "chain_id mismatch on persist_prepare.")
        if own_vote.phase != "PREPARE":
            raise StorageConflictError("CONTEXT_MISMATCH", "own_vote phase must be PREPARE.")
        if (
            proposal.height != proposal.block.header.height
            or proposal.block_hash != proposal.block.block_hash
            or proposal.height != own_vote.height
            or proposal.block_hash != own_vote.block_hash
        ):
            raise StorageConflictError(
                "CONTEXT_MISMATCH", "Proposal and own PREPARE vote height/block_hash do not match."
            )
        if proposal.block.header.prev_hash != base.tip_hash:
            raise StorageConflictError("CONTEXT_MISMATCH", "Proposal prev_hash != base tip_hash.")

        now_ms = _now_ms()
        with self._write_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            self._verify_base_matches(meta, base, own_vote.height)

            # 1. Enforce durable height lock uniqueness
            lock_row = conn.execute(
                """
                SELECT block_hash FROM height_locks
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, own_vote.height, own_vote.view),
            ).fetchone()
            if lock_row is not None and str(lock_row["block_hash"]) != own_vote.block_hash:
                raise StorageConflictError(
                    "PROPOSAL_CONFLICT",
                    f"Height {own_vote.height} already locked to {lock_row['block_hash']}.",
                )

            # 2. Enforce own PREPARE vote uniqueness (idempotent replay if same hash)
            vote_row = conn.execute(
                """
                SELECT block_hash, vote_json FROM own_votes
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = 'PREPARE'
                """,
                (self.chain_id, own_vote.height, own_vote.view),
            ).fetchone()
            if vote_row is not None:
                if str(vote_row["block_hash"]) == own_vote.block_hash:
                    return Vote.model_validate_json(vote_row["vote_json"])
                raise StorageConflictError(
                    "VOTE_CONFLICT",
                    f"Own PREPARE already signed for {vote_row['block_hash']} "
                    f"at height {own_vote.height}.",
                )

            # 3. Check pending_proposals consistency
            prop_row = conn.execute(
                """
                SELECT block_hash FROM pending_proposals
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, proposal.height, proposal.view),
            ).fetchone()
            if prop_row is not None and str(prop_row["block_hash"]) != proposal.block_hash:
                raise StorageConflictError(
                    "PROPOSAL_CONFLICT",
                    f"Pending proposal at height {proposal.height} conflicts with "
                    f"{prop_row['block_hash']}.",
                )

            if prop_row is None:
                conn.execute(
                    """
                    INSERT INTO pending_proposals (
                        chain_id, height, view, block_hash, proposal_json, saved_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.chain_id,
                        proposal.height,
                        proposal.view,
                        proposal.block_hash,
                        _canonical_json(proposal.model_dump()),
                        now_ms,
                    ),
                )

            if lock_row is None:
                conn.execute(
                    """
                    INSERT INTO height_locks (chain_id, height, view, block_hash, locked_at_ms)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (self.chain_id, own_vote.height, own_vote.view, own_vote.block_hash, now_ms),
                )

            conn.execute(
                """
                INSERT INTO own_votes (
                    chain_id, height, view, phase, block_hash, vote_json, created_at_ms
                ) VALUES (?, ?, ?, 'PREPARE', ?, ?, ?)
                """,
                (
                    self.chain_id,
                    own_vote.height,
                    own_vote.view,
                    own_vote.block_hash,
                    _canonical_json(own_vote.model_dump()),
                    now_ms,
                ),
            )
            return own_vote

    def persist_commit(
        self,
        prepared: PreparedCertificate,
        own_vote: Vote,
        base: LedgerSnapshot,
    ) -> Vote:
        """Atomically persist PreparedCertificate + own COMMIT before sending."""
        if prepared.chain_id != self.chain_id or own_vote.chain_id != self.chain_id:
            raise StorageConflictError("CONTEXT_MISMATCH", "chain_id mismatch on persist_commit.")
        if own_vote.phase != "COMMIT":
            raise StorageConflictError("CONTEXT_MISMATCH", "own_vote phase must be COMMIT.")
        if prepared.height != own_vote.height or prepared.block_hash != own_vote.block_hash:
            raise StorageConflictError(
                "CONTEXT_MISMATCH", "PreparedCertificate and own COMMIT height/block_hash mismatch."
            )

        now_ms = _now_ms()
        with self._write_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            self._verify_base_matches(meta, base, own_vote.height)

            # Require matching durable lock AND own PREPARE vote for same hash
            lock_row = conn.execute(
                """
                SELECT block_hash FROM height_locks
                WHERE chain_id = ? AND height = ? AND view = ?
                """,
                (self.chain_id, own_vote.height, own_vote.view),
            ).fetchone()
            if lock_row is None or str(lock_row["block_hash"]) != own_vote.block_hash:
                raise StorageConflictError(
                    "VOTE_CONFLICT",
                    f"Cannot persist COMMIT at height {own_vote.height} without matching lock.",
                )

            prep_vote_row = conn.execute(
                """
                SELECT block_hash FROM own_votes
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = 'PREPARE'
                """,
                (self.chain_id, own_vote.height, own_vote.view),
            ).fetchone()
            if prep_vote_row is None or str(prep_vote_row["block_hash"]) != own_vote.block_hash:
                raise StorageConflictError(
                    "VOTE_CONFLICT",
                    f"Cannot persist COMMIT at height {own_vote.height} without own PREPARE.",
                )

            # Check existing own COMMIT (idempotent if same hash)
            commit_row = conn.execute(
                """
                SELECT block_hash, vote_json FROM own_votes
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = 'COMMIT'
                """,
                (self.chain_id, own_vote.height, own_vote.view),
            ).fetchone()
            if commit_row is not None:
                if str(commit_row["block_hash"]) == own_vote.block_hash:
                    return Vote.model_validate_json(commit_row["vote_json"])
                raise StorageConflictError(
                    "VOTE_CONFLICT",
                    f"Own COMMIT already signed for {commit_row['block_hash']} "
                    f"at height {own_vote.height}.",
                )

            cert_row = conn.execute(
                """
                SELECT block_hash FROM certificates
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = 'PREPARE'
                """,
                (self.chain_id, prepared.height, prepared.view),
            ).fetchone()
            if cert_row is not None and str(cert_row["block_hash"]) != prepared.block_hash:
                raise StorageConflictError(
                    "VOTE_CONFLICT",
                    f"Conflicting PreparedCertificate stored at height {prepared.height}.",
                )
            if cert_row is None:
                conn.execute(
                    """
                    INSERT INTO certificates (
                        chain_id, height, view, phase, block_hash, certificate_json, created_at_ms
                    ) VALUES (?, ?, ?, 'PREPARE', ?, ?, ?)
                    """,
                    (
                        self.chain_id,
                        prepared.height,
                        prepared.view,
                        prepared.block_hash,
                        _canonical_json(prepared.model_dump()),
                        now_ms,
                    ),
                )

            conn.execute(
                """
                INSERT INTO own_votes (
                    chain_id, height, view, phase, block_hash, vote_json, created_at_ms
                ) VALUES (?, ?, ?, 'COMMIT', ?, ?, ?)
                """,
                (
                    self.chain_id,
                    own_vote.height,
                    own_vote.view,
                    own_vote.block_hash,
                    _canonical_json(own_vote.model_dump()),
                    now_ms,
                ),
            )
            return own_vote

    def save_received_vote(self, vote: Vote) -> tuple[bool, Vote | None]:
        """Persist first verified received vote per (context, sender).

        Returns:
            (is_new_or_duplicate_ok, conflicting_existing_vote)
            - (True, None): newly recorded vote
            - (False, None): exact duplicate (same block_hash)
            - (False, existing_vote): Byzantine equivocation detected!
        """
        if vote.chain_id != self.chain_id:
            raise StorageConflictError("CONTEXT_MISMATCH", "Vote chain_id mismatch.")
        now_ms = _now_ms()
        with self._write_tx() as conn:
            self._require_initialized_metadata(conn)
            row = conn.execute(
                """
                SELECT block_hash, vote_json FROM received_votes
                WHERE chain_id = ? AND height = ? AND view = ? AND phase = ? AND sender_id = ?
                """,
                (self.chain_id, vote.height, vote.view, vote.phase, vote.sender_id),
            ).fetchone()
            if row is not None:
                existing = Vote.model_validate_json(row["vote_json"])
                if existing.block_hash == vote.block_hash:
                    return False, None
                return False, existing

            conn.execute(
                """
                INSERT INTO received_votes (
                    chain_id, height, view, phase, sender_id, block_hash, vote_json, received_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.chain_id,
                    vote.height,
                    vote.view,
                    vote.phase,
                    vote.sender_id,
                    vote.block_hash,
                    _canonical_json(vote.model_dump()),
                    now_ms,
                ),
            )
            return True, None

    def save_equivocation_evidence(self, vote_a: Vote, vote_b: Vote) -> None:
        """Persist at most one deterministic double-signing evidence pair per (context, sender)."""
        if (
            vote_a.chain_id != self.chain_id
            or vote_b.chain_id != self.chain_id
            or vote_a.height != vote_b.height
            or vote_a.view != vote_b.view
            or vote_a.phase != vote_b.phase
            or vote_a.sender_id != vote_b.sender_id
        ):
            raise ValueError("Equivocation votes must share chain_id, height, view, phase, sender.")
        if vote_a.block_hash == vote_b.block_hash:
            raise ValueError("Equivocation votes must sign two different block_hash values.")

        # Order canonically so (A, B) and (B, A) persist identically (T17 order-independence).
        first, second = sorted(
            (vote_a, vote_b),
            key=lambda v: (v.block_hash, v.signature),
        )
        now_ms = _now_ms()

        with self._write_tx() as conn:
            self._require_initialized_metadata(conn)
            conn.execute(
                """
                INSERT OR IGNORE INTO consensus_equivocations (
                    chain_id, height, view, phase, sender_id,
                    vote_a_json, vote_b_json, detected_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.chain_id,
                    first.height,
                    first.view,
                    first.phase,
                    first.sender_id,
                    _canonical_json(first.model_dump()),
                    _canonical_json(second.model_dump()),
                    now_ms,
                ),
            )

    # -------------------------------------------------------------------------
    # Atomic Block Commit (module-interfaces.md §3)
    # -------------------------------------------------------------------------

    def apply_committed_block(
        self,
        finalized: FinalizedBlock,
        base: LedgerSnapshot,
        result: ExecutionResult,
    ) -> ApplyResult:
        """Atomically commit block, certificate, tx index, accounts, and metadata."""
        proposal = finalized.proposal
        certificate = finalized.certificate
        block = proposal.block
        header = block.header

        if (
            proposal.chain_id != self.chain_id
            or certificate.chain_id != self.chain_id
            or header.chain_id != self.chain_id
        ):
            raise StorageConflictError("CONTEXT_MISMATCH", "FinalizedBlock chain_id mismatch.")
        if (
            proposal.height != header.height
            or certificate.height != header.height
            or proposal.block_hash != block.block_hash
            or certificate.block_hash != block.block_hash
        ):
            raise StorageConflictError(
                "CONTEXT_MISMATCH", "FinalizedBlock proposal/block/certificate fields do not match."
            )
        if result.state_hash != header.state_hash:
            raise StorageConflictError(
                "INVALID_BLOCK",
                f"ExecutionResult state_hash {result.state_hash} != header {header.state_hash}.",
            )
        if len(result.tx_ids) != len(block.transactions):
            raise StorageConflictError(
                "INVALID_BLOCK", "ExecutionResult tx_ids length does not match block transactions."
            )

        now_ms = _now_ms()
        with self._write_tx() as conn:
            meta = self._require_initialized_metadata(conn)
            current_height = int(meta["committed_height"])
            current_tip = meta["tip_hash"]
            current_state = meta["state_hash"]

            # 1. Check if this height is already committed (idempotent DUPLICATE vs CONFLICT)
            existing_block = conn.execute(
                """
                SELECT block_hash FROM blocks
                WHERE chain_id = ? AND height = ?
                """,
                (self.chain_id, header.height),
            ).fetchone()
            if existing_block is not None:
                stored_hash = str(existing_block["block_hash"])
                if stored_hash == block.block_hash:
                    return ApplyResult(
                        status="DUPLICATE",
                        committed_height=current_height,
                        tip_hash=current_tip,
                        block_hash=stored_hash,
                    )
                return ApplyResult(
                    status="CONFLICTING_FINALIZED",
                    committed_height=current_height,
                    tip_hash=current_tip,
                    block_hash=stored_hash,
                )

            # 2. Verify base snapshot freshness and sequential height/prev_hash linkage
            if (
                current_height != base.committed_height
                or current_tip != base.tip_hash
                or current_state != base.state_hash
                or header.height != current_height + 1
                or header.prev_hash != current_tip
            ):
                return ApplyResult(
                    status="STALE_SNAPSHOT",
                    committed_height=current_height,
                    tip_hash=current_tip,
                    block_hash=current_tip,
                )

            # 3. Single atomic transaction writing block + cert + tx index + accounts + tip
            try:
                conn.execute(
                    """
                    INSERT INTO blocks (
                        chain_id, height, block_hash, prev_hash, proposer_id,
                        timestamp_ms, tx_list_hash, state_hash, transaction_count,
                        proposal_json, block_json, certificate_json, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.chain_id,
                        header.height,
                        block.block_hash,
                        header.prev_hash,
                        header.proposer_id,
                        header.timestamp_ms,
                        header.tx_list_hash,
                        header.state_hash,
                        len(block.transactions),
                        _canonical_json(proposal.model_dump()),
                        _canonical_json(block.model_dump()),
                        _canonical_json(certificate.model_dump()),
                        now_ms,
                    ),
                )

                conn.execute(
                    """
                    INSERT INTO certificates (
                        chain_id, height, view, phase, block_hash, certificate_json, created_at_ms
                    ) VALUES (?, ?, ?, 'COMMIT', ?, ?, ?)
                    """,
                    (
                        self.chain_id,
                        certificate.height,
                        certificate.view,
                        certificate.block_hash,
                        _canonical_json(certificate.model_dump()),
                        now_ms,
                    ),
                )

                for idx, (tx, tx_id) in enumerate(
                    zip(block.transactions, result.tx_ids, strict=True)
                ):
                    if tx.tx_id != tx_id:
                        raise StorageConflictError(
                            "INVALID_BLOCK",
                            f"Transaction index {idx} tx_id mismatch: {tx.tx_id} != {tx_id}.",
                        )
                    conn.execute(
                        """
                        INSERT INTO committed_transactions (
                            chain_id, tx_id, height, block_hash, tx_index, tx_json
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            self.chain_id,
                            tx_id,
                            header.height,
                            block.block_hash,
                            idx,
                            _canonical_json(tx.model_dump()),
                        ),
                    )

                for address, account in result.updated_accounts.items():
                    if account.address != address:
                        raise StorageConflictError(
                            "INVALID_BLOCK",
                            f"Account map key {address} != AccountState.address {account.address}.",
                        )
                    conn.execute(
                        """
                        INSERT INTO accounts (chain_id, address, balance, nonce, updated_at_height)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(chain_id, address) DO UPDATE SET
                            balance = excluded.balance,
                            nonce = excluded.nonce,
                            updated_at_height = excluded.updated_at_height
                        """,
                        (
                            self.chain_id,
                            account.address,
                            account.balance,
                            account.nonce,
                            header.height,
                        ),
                    )

                conn.executemany(
                    "UPDATE node_metadata SET value = ? WHERE key = ?",
                    [
                        (str(header.height), "committed_height"),
                        (block.block_hash, "tip_hash"),
                        (result.state_hash, "state_hash"),
                    ],
                )

                # Clear active round lock & pending proposal while keeping own_votes/equivocations.
                conn.execute(
                    """
                    DELETE FROM height_locks
                    WHERE chain_id = ? AND height = ? AND view = ?
                    """,
                    (self.chain_id, header.height, VIEW_FIXED),
                )
                conn.execute(
                    """
                    DELETE FROM pending_proposals
                    WHERE chain_id = ? AND height = ? AND view = ?
                    """,
                    (self.chain_id, header.height, VIEW_FIXED),
                )
            except sqlite3.IntegrityError as exc:
                err_msg = str(exc)
                code = (
                    "INVALID_BLOCK"
                    if "check constraint failed" in err_msg.lower()
                    else "ALREADY_COMMITTED"
                )
                raise StorageConflictError(
                    code,
                    f"Database integrity constraint violated while committing block "
                    f"{header.height}: {err_msg}",
                ) from exc

            applied_result = ApplyResult(
                status="APPLIED",
                committed_height=header.height,
                tip_hash=block.block_hash,
                block_hash=block.block_hash,
            )

        # Fire post-commit listeners strictly outside the SQLite write transaction.
        for listener in list(self._commit_listeners):
            try:
                listener(finalized, applied_result)
            except Exception:
                _logger.exception(
                    "Post-commit listener failed for height=%d block_hash=%s",
                    applied_result.committed_height,
                    applied_result.block_hash,
                )

        return applied_result
