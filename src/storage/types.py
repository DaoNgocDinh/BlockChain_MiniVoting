"""Storage DTOs aligned with docs/module-interfaces.md §1–§3."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from src.api.schemas import AccountState, PreparedCertificate, Proposal, Vote, VotePhase

ApplyStatus = Literal["APPLIED", "DUPLICATE", "STALE_SNAPSHOT", "CONFLICTING_FINALIZED"]


@dataclass(frozen=True)
class LedgerSnapshot:
    """Consistent read-only snapshot of committed ledger metadata and accounts."""

    chain_id: str
    genesis_hash: str
    committed_height: int
    tip_hash: str
    state_hash: str
    accounts: dict[str, AccountState]

    @property
    def target_height(self) -> int:
        return self.committed_height + 1


@dataclass(frozen=True)
class ExecutionResult:
    """Result of executing a block against a LedgerSnapshot (interface with TV1)."""

    state_hash: str
    updated_accounts: dict[str, AccountState]
    tx_ids: tuple[str, ...]


@dataclass(frozen=True)
class ApplyResult:
    """Outcome of atomic apply_committed_block()."""

    status: ApplyStatus
    committed_height: int
    tip_hash: str
    block_hash: str


@dataclass(frozen=True)
class RecoveryState:
    """Consistent recovery snapshot loaded at node startup for target_height."""

    snapshot: LedgerSnapshot
    target_height: int
    pending_proposal: Proposal | None
    locked_block_hash: str | None
    own_prepare_vote: Vote | None
    prepared_certificate: PreparedCertificate | None
    own_commit_vote: Vote | None
    equivocation_count: int


@dataclass(frozen=True)
class TxIndexRecord:
    """Committed transaction index lookup entry."""

    tx_id: str
    height: int
    block_hash: str
    tx_index: int


@dataclass(frozen=True)
class EquivocationRecord:
    """Persisted Byzantine double-signing evidence pair."""

    chain_id: str
    height: int
    view: int
    phase: VotePhase
    sender_id: str
    vote_a: Vote
    vote_b: Vote
    detected_at_ms: int


@dataclass(frozen=True)
class StoredBlockRow:
    """Raw persisted row from the blocks table for startup integrity verification."""

    height: int
    block_hash: str
    prev_hash: str
    state_hash: str
    transaction_count: int
    proposal_json: str | None
    block_json: str
    certificate_json: str | None
    timestamp_ms: int | None = None
    proposer_id: str | None = None
    tx_list_hash: str | None = None


@dataclass(frozen=True)
class StoredCommittedTxRow:
    """Raw persisted row from committed_transactions including tx_json for startup checks."""

    tx_id: str
    height: int
    block_hash: str
    tx_index: int
    tx_json: str


@dataclass(frozen=True)
class LedgerIntegrityBundle:
    """Consistent read snapshot of ledger state, blocks, and tx index for replay (T26)."""

    snapshot: LedgerSnapshot
    genesis_row: StoredBlockRow | None
    block_rows: tuple[StoredBlockRow, ...]
    committed_tx_records: tuple[TxIndexRecord, ...]
    committed_tx_rows: tuple[StoredCommittedTxRow, ...] = ()
