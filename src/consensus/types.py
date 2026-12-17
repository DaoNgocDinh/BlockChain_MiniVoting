"""Consensus state machine types, contexts, timers, and module ports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, Protocol

from src.consensus._wire import (
    NODE_IDS,
    PROTOCOL_VERSION,
    QUORUM_FIXED,
    canonical_bytes,
    is_hex64,
    is_valid_chain_id,
    is_valid_uint,
    sha256_hex,
)
from src.consensus.errors import ConsensusError

Phase = Literal["PROPOSE", "PREPARE", "COMMIT"]
VotePhase = Literal["PREPARE", "COMMIT"]
TraceKind = Literal["PROPOSE", "PREPARE", "COMMIT", "FINALIZED", "REQ_PROPOSAL", "STATE"]
TraceDirection = Literal["OUT", "IN", "INTERNAL"]
TimerKind = Literal["PROPOSAL", "PREPARE", "COMMIT", "STALLED_PROBE"]
IngressOutcome = Literal[
    "accepted",
    "duplicate",
    "buffered",
    "ignored-stale",
    "applied",
    "sync-required",
    "rejected",
]
VoteEventOutcome = Literal["valid", "invalid", "duplicate", "buffered", "equivocation"]


class ConsensusState(StrEnum):
    """Consensus state machine runtime states aligned with docs/api-contract.md."""

    INITIALIZING = "INITIALIZING"
    WAIT_PROPOSAL = "WAIT_PROPOSAL"
    VALIDATING_PROPOSAL = "VALIDATING_PROPOSAL"
    PREPARING = "PREPARING"
    PREPARED = "PREPARED"
    COMMITTING = "COMMITTING"
    DECIDED = "DECIDED"
    LEADER_UNAVAILABLE = "LEADER_UNAVAILABLE"
    STALLED = "STALLED"
    SYNCING = "SYNCING"
    SAFETY_HALT = "SAFETY_HALT"


@dataclass(frozen=True)
class ConsensusChainContext:
    """Immutable chain identity and validator registry derived from genesis."""

    genesis: Mapping[str, Any]
    genesis_hash: str
    chain_id: str
    leader_id: str
    validators: Mapping[str, str]
    quorum: int = QUORUM_FIXED
    protocol_version: int = PROTOCOL_VERSION
    max_block_bytes: int = 262144
    max_transactions_per_block: int = 128

    @classmethod
    def from_genesis_record(
        cls, record: Mapping[str, Any], trusted_hash: str | None = None
    ) -> ConsensusChainContext:
        if (
            not isinstance(record, Mapping)
            or "genesis" not in record
            or "genesis_hash" not in record
        ):
            raise ConsensusError(
                "INVALID_REQUEST", "GenesisRecord requires genesis and genesis_hash"
            )
        genesis = record["genesis"]
        genesis_hash = record["genesis_hash"]
        if not isinstance(genesis, Mapping) or not is_hex64(genesis_hash):
            raise ConsensusError("INVALID_REQUEST", "Malformed genesis or genesis_hash")
        computed = sha256_hex(canonical_bytes(dict(genesis)))
        if computed != genesis_hash:
            raise ConsensusError("INVALID_REQUEST", "genesis_hash does not match canonical genesis")
        if trusted_hash is not None and trusted_hash != genesis_hash:
            raise ConsensusError("CONTEXT_MISMATCH", "genesis_hash does not match trusted hash")
        if genesis.get("protocol_version") != PROTOCOL_VERSION:
            raise ConsensusError("CONTEXT_MISMATCH", "Unsupported genesis protocol_version")
        chain_id = genesis.get("chain_id")
        if not is_valid_chain_id(chain_id):
            raise ConsensusError("INVALID_REQUEST", "Invalid genesis chain_id")
        leader_id = genesis.get("leader_id")
        if leader_id != "node1":
            raise ConsensusError("INVALID_REQUEST", "Fixed leader_id must be node1")
        quorum = genesis.get("quorum")
        if type(quorum) is not int or quorum != QUORUM_FIXED:
            raise ConsensusError("INVALID_REQUEST", "Quorum must be 3")

        raw_validators = genesis.get("validators")
        if not isinstance(raw_validators, Sequence) or len(raw_validators) != len(NODE_IDS):
            raise ConsensusError("INVALID_REQUEST", "Genesis must define exactly 4 validators")
        validators: dict[str, str] = {}
        for expected_id, entry in zip(NODE_IDS, raw_validators, strict=True):
            if not isinstance(entry, Mapping):
                raise ConsensusError("INVALID_REQUEST", "Invalid validator entry")
            if entry.get("node_id") != expected_id or not is_hex64(entry.get("public_key")):
                raise ConsensusError("INVALID_REQUEST", "Invalid validator node_id or public_key")
            validators[expected_id] = entry["public_key"]
        if len(set(validators.values())) != len(NODE_IDS):
            raise ConsensusError("INVALID_REQUEST", "Validator public keys must be distinct")

        max_block_bytes = genesis.get("max_block_bytes", 262144)
        max_tx = genesis.get("max_transactions_per_block", 128)
        if not is_valid_uint(max_block_bytes, minimum=1) or not is_valid_uint(max_tx, minimum=1):
            raise ConsensusError("INVALID_REQUEST", "Invalid genesis block limits")

        return cls(
            genesis=MappingProxyType(dict(genesis)),
            genesis_hash=genesis_hash,
            chain_id=chain_id,
            leader_id=leader_id,
            validators=MappingProxyType(validators),
            quorum=quorum,
            protocol_version=PROTOCOL_VERSION,
            max_block_bytes=max_block_bytes,
            max_transactions_per_block=max_tx,
        )


@dataclass(frozen=True)
class LedgerSnapshotView:
    """Minimal committed ledger view required by the consensus engine."""

    committed_height: int
    tip_hash: str
    state_hash: str
    accounts: tuple[Mapping[str, Any], ...] = ()

    @property
    def target_height(self) -> int:
        return self.committed_height + 1


@dataclass(frozen=True)
class ConsensusRuntimeConfig:
    """Operational timeouts, retry bounds, and buffer capacities."""

    proposal_timeout_s: float = 5.0
    prepare_timeout_s: float = 2.0
    commit_timeout_s: float = 2.0
    stalled_probe_interval_s: float = 10.0
    stalled_probe_jitter_s: float = 2.0
    max_fast_retries: int = 5
    max_early_votes: int = 50
    max_events: int = 100


@dataclass(frozen=True)
class TimerToken:
    """Monotonic timer token bound to a specific consensus height, view, and kind."""

    height: int
    view: int
    kind: TimerKind
    phase: Phase | None = None
    attempt: int = 0
    generation: int = 0


@dataclass(frozen=True)
class IngressResult:
    """Result of handling a proposal, vote, or finalized block at the consensus boundary."""

    outcome: IngressOutcome
    height: int
    status_code: int
    code: str | None = None
    reason: str | None = None
    prepared_certificate: dict[str, Any] | None = None
    commit_certificate: dict[str, Any] | None = None


@dataclass(frozen=True)
class VoteEventRecord:
    """In-memory timeline event for observability (capped at max_events)."""

    seq: int
    observed_at_ms: int
    peer_id: str | None
    sender_id: str | None
    phase: VotePhase
    block_hash: str | None
    outcome: VoteEventOutcome
    reason: str | None = None


@dataclass(frozen=True)
class ConsensusTraceEvent:
    """Structured raw log record across heights for message-count & timeline reconciliation."""

    seq: int
    monotonic_s: float
    observed_at_ms: int
    node_id: str
    height: int
    kind: TraceKind
    direction: TraceDirection
    peer_id: str | None = None
    sender_id: str | None = None
    block_hash: str | None = None
    is_retry: bool = False
    outcome: str | None = None
    state: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "monotonic_s": self.monotonic_s,
            "observed_at_ms": self.observed_at_ms,
            "node_id": self.node_id,
            "height": self.height,
            "kind": self.kind,
            "direction": self.direction,
            "peer_id": self.peer_id,
            "sender_id": self.sender_id,
            "block_hash": self.block_hash,
            "is_retry": self.is_retry,
            "outcome": self.outcome,
            "state": self.state,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EquivocationEvidence:
    """Deterministic pair of conflicting signed votes from the same validator/context."""

    height: int
    view: int
    phase: VotePhase
    sender_id: str
    vote_a: dict[str, Any]
    vote_b: dict[str, Any]


@dataclass(frozen=True)
class ProposalEquivocationEvidence:
    """Deterministic pair of conflicting signed leader proposals at the same (height, view)."""

    height: int
    view: int
    leader_id: str
    proposal_a: dict[str, Any]
    proposal_b: dict[str, Any]


@dataclass(frozen=True)
class ConsensusRecoveryState:
    """Durable state read at startup/recovery for target_height."""

    snapshot: LedgerSnapshotView
    pending_proposal: dict[str, Any] | None = None
    locked_block_hash: str | None = None
    own_prepare_vote: dict[str, Any] | None = None
    prepared_certificate: dict[str, Any] | None = None
    own_commit_vote: dict[str, Any] | None = None


class ClockPort(Protocol):
    """Clock abstraction allowing deterministic simulated time in tests."""

    def monotonic_s(self) -> float: ...

    def now_ms(self) -> int: ...


class BlockValidatorPort(Protocol):
    """Pure block validation callback compatible with TV1's `validate_block`."""

    def __call__(self, block: Mapping[str, Any], snapshot: Any, context: Any) -> Any: ...


class ConsensusStoragePort(Protocol):
    """Durable storage boundary invoked by ConsensusEngine (in-memory in W2, SQLite in W3)."""

    def load_snapshot(self) -> LedgerSnapshotView: ...

    def load_recovery_state(self) -> ConsensusRecoveryState: ...

    def get_proposal(self, height: int) -> dict[str, Any] | None: ...

    def get_own_signed_vote(self, height: int, phase: VotePhase) -> dict[str, Any] | None: ...

    def get_finalized(self, height: int) -> dict[str, Any] | None: ...

    def persist_leader_proposal(
        self, proposal: dict[str, Any], base: LedgerSnapshotView
    ) -> dict[str, Any]: ...

    def persist_prepare(
        self, proposal: dict[str, Any], own_vote: dict[str, Any], base: LedgerSnapshotView
    ) -> dict[str, Any]: ...

    def persist_commit(
        self,
        prepared: dict[str, Any],
        own_vote: dict[str, Any],
        base: LedgerSnapshotView,
    ) -> dict[str, Any]: ...

    def save_equivocation_evidence(
        self, vote_a: dict[str, Any], vote_b: dict[str, Any]
    ) -> None: ...

    def apply_committed_block(
        self, finalized: dict[str, Any], base: LedgerSnapshotView, execution_result: Any = None
    ) -> Any: ...


class ConsensusTransportPort(Protocol):
    """Network transport boundary (simulation in W2, HTTPX in W3)."""

    def broadcast_proposal(self, proposal: dict[str, Any], *, is_retry: bool = False) -> None: ...

    def broadcast_vote(self, vote: dict[str, Any], *, is_retry: bool = False) -> None: ...

    def broadcast_finalized(self, finalized: dict[str, Any]) -> None: ...

    def request_proposal(self, height: int) -> None: ...

    def schedule_timer(self, delay_s: float, token: TimerToken) -> None: ...
