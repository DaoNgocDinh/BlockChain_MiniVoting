"""In-memory transaction mempool for MiniVoting v1 (Issue #9).

Enforces single-pending-tx-per-sender (MVP), bounded capacity (1024), TTL
expiration (300s), deterministic proposal selection, and idempotent retries for
already-pending or already-committed transactions. Time is passed explicitly so
all behavior stays deterministic and testable without reading the system clock.
"""

from collections import OrderedDict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from threading import RLock
from typing import Any, Literal

from src.core.canonical import canonical_bytes
from src.core.execution import ChainContext, LedgerSnapshot, execute_block, verify_transaction
from src.core.primitives import ValidationError

MAX_MEMPOOL_SIZE = 1024
DEFAULT_TTL_S = 300.0
MAX_REJECTED_HISTORY = 1024
# Fixed conservative overhead for BlockHeader + block_hash + JSON wrapper bytes.
_BLOCK_ENVELOPE_OVERHEAD_BYTES = 512


@dataclass(frozen=True)
class AdmissionResult:
    tx_id: str
    admission: Literal["accepted", "already-known"]
    status: Literal["pending", "committed"]


@dataclass
class _PendingEntry:
    tx: dict[str, Any]
    admitted_at_s: float


@dataclass(frozen=True)
class _RejectedTrace:
    reason: str
    rejected_at_s: float


class Mempool:
    """Thread-safe mempool coordinated with a read-only committed LedgerSnapshot."""

    def __init__(
        self,
        *,
        max_size: int = MAX_MEMPOOL_SIZE,
        ttl_s: float = DEFAULT_TTL_S,
        max_rejected_history: int = MAX_REJECTED_HISTORY,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self._max_size = max_size
        self._ttl_s = ttl_s
        self._max_rejected_history = max_rejected_history
        self._lock = RLock()
        self._by_id: dict[str, _PendingEntry] = {}
        self._by_sender: dict[str, str] = {}
        self._rejected: OrderedDict[str, _RejectedTrace] = OrderedDict()

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_id)

    def _record_rejected(self, tx_id: str, reason: str, now_s: float) -> None:
        self._rejected.pop(tx_id, None)
        self._rejected[tx_id] = _RejectedTrace(reason=reason, rejected_at_s=now_s)
        while len(self._rejected) > self._max_rejected_history:
            self._rejected.popitem(last=False)

    def _prune_expired(self, now_s: float) -> None:
        expired_ids = [
            tx_id
            for tx_id, entry in self._by_id.items()
            if now_s - entry.admitted_at_s >= self._ttl_s
        ]
        for tx_id in expired_ids:
            entry = self._by_id.pop(tx_id)
            if self._by_sender.get(entry.tx["sender"]) == tx_id:
                del self._by_sender[entry.tx["sender"]]
            self._record_rejected(tx_id, "MEMPOOL_EXPIRED", now_s)

        stale_rejected = [
            tx_id
            for tx_id, trace in self._rejected.items()
            if now_s - trace.rejected_at_s >= self._ttl_s
        ]
        for tx_id in stale_rejected:
            del self._rejected[tx_id]

    def admit_transaction(
        self,
        tx: Mapping[str, Any],
        snapshot: LedgerSnapshot,
        context: ChainContext,
        *,
        committed_tx_ids: Collection[str] = (),
        now_s: float = 0.0,
    ) -> AdmissionResult:
        """Validate and admit a signed transaction without mutating committed state."""
        # Always verify static schema, tx_id and Ed25519 signature before duplicate checks.
        checked = verify_transaction(tx, context)
        tx_id = checked["tx_id"]
        sender = checked["sender"]

        with self._lock:
            self._prune_expired(now_s)

            if tx_id in committed_tx_ids:
                self._rejected.pop(tx_id, None)
                return AdmissionResult(tx_id=tx_id, admission="already-known", status="committed")

            existing = self._by_id.get(tx_id)
            if existing is not None:
                existing.admitted_at_s = now_s
                return AdmissionResult(tx_id=tx_id, admission="already-known", status="pending")

            other_id = self._by_sender.get(sender)
            if other_id is not None and other_id != tx_id:
                raise ValidationError(
                    "PENDING_CONFLICT",
                    f"sender {sender} already has pending tx {other_id}",
                )

            if len(self._by_id) >= self._max_size:
                raise ValidationError("MEMPOOL_FULL", "mempool reached capacity limit")

            # Validate nonce and balance against the committed snapshot (pure copy).
            execute_block(snapshot, [checked], context)

            self._by_id[tx_id] = _PendingEntry(tx=checked, admitted_at_s=now_s)
            self._by_sender[sender] = tx_id
            self._rejected.pop(tx_id, None)
            return AdmissionResult(tx_id=tx_id, admission="accepted", status="pending")

    def select_for_proposal(
        self,
        snapshot: LedgerSnapshot,
        context: ChainContext,
        *,
        max_count: int | None = None,
        now_s: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Select a deterministic, executable batch of pending transactions for a proposal."""
        limit = context.max_transactions_per_block
        if max_count is not None:
            limit = min(limit, max_count)
        if limit <= 0:
            return []

        byte_budget = max(0, context.max_block_bytes - _BLOCK_ENVELOPE_OVERHEAD_BYTES)
        with self._lock:
            self._prune_expired(now_s)
            candidates = sorted(
                (entry.tx for entry in self._by_id.values()),
                key=lambda item: (item["sender"], item["nonce"], item["tx_id"]),
            )

        selected: list[dict[str, Any]] = []
        used_bytes = 0
        for tx in candidates:
            if len(selected) >= limit:
                break
            tx_size = len(canonical_bytes(tx)) + 1
            if used_bytes + tx_size > byte_budget:
                continue
            trial = [*selected, tx]
            try:
                execute_block(snapshot, trial, context)
            except ValidationError:
                continue
            selected.append(dict(tx))
            used_bytes += tx_size
        return selected

    def reconcile_committed(
        self,
        new_snapshot: LedgerSnapshot,
        context: ChainContext,
        committed_tx_ids: Collection[str],
        *,
        now_s: float = 0.0,
    ) -> list[str]:
        """Remove committed txs and evict any pending tx invalidated by the new snapshot."""
        committed_set = set(committed_tx_ids)
        removed: list[str] = []
        with self._lock:
            self._prune_expired(now_s)
            for tx_id in committed_set:
                self._rejected.pop(tx_id, None)
                entry = self._by_id.pop(tx_id, None)
                if entry is not None:
                    if self._by_sender.get(entry.tx["sender"]) == tx_id:
                        del self._by_sender[entry.tx["sender"]]
                    removed.append(tx_id)

            for tx_id in list(self._by_id):
                entry = self._by_id[tx_id]
                try:
                    execute_block(new_snapshot, [entry.tx], context)
                except ValidationError as exc:
                    del self._by_id[tx_id]
                    if self._by_sender.get(entry.tx["sender"]) == tx_id:
                        del self._by_sender[entry.tx["sender"]]
                    self._record_rejected(tx_id, exc.code, now_s)
                    removed.append(tx_id)
        return removed

    def lookup(
        self, tx_id: str, *, now_s: float = 0.0
    ) -> tuple[Literal["pending", "rejected", "local-unknown"], str | None]:
        """Return local mempool/rejected status (caller checks committed & proposed first)."""
        with self._lock:
            self._prune_expired(now_s)
            if tx_id in self._by_id:
                return "pending", None
            trace = self._rejected.get(tx_id)
            if trace is not None:
                return "rejected", trace.reason
            return "local-unknown", None
