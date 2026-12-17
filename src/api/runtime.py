"""Production validator NodeRuntime assembling TV1 Core, TV2 Consensus, and TV3 Storage/Network.

Implements Issue #11 ([TV3][W3]):
- Loads and verifies public genesis.json (+ optional genesis.sha256) and per-node Ed25519 key.
- Owns per-node isolated NodeStorage (WAL + synchronous=FULL), HttpPeerTransport, Mempool,
  and ConsensusNodeService with clean FastAPI lifespan startup/shutdown.
- Coordinates POST /transactions admission (signature-first validation, O(1) committed lookup,
  active-proposal dedup, single-pending/sender mempool), follower async forwarding to node1,
  and leader automatic proposal scheduling without holding locks across HTTP awaits.
- Updates TxCounters and reconciles Mempool strictly after SQLite atomic commit (APPLIED).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Container, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.api.schemas import (
    ConsensusView,
    FinalizedBlock,
    GenesisRecord,
    HealthResponse,
    Metrics,
    NodeId,
    NodeStatus,
    Proposal,
    RoundStatus,
    Transaction,
    TxCounters,
    TxLookup,
    TxSubmission,
    Vote,
    VotePhase,
)
from src.consensus.errors import ConsensusError
from src.consensus.observation import SystemClock
from src.consensus.service import ConsensusNodeService
from src.consensus.types import ClockPort, ConsensusState
from src.consensus.verification import verify_certificate, verify_proposal, verify_vote
from src.core.canonical import canonical_bytes, parse_strict_json
from src.core.execution import (
    ChainContext as CoreChainContext,
)
from src.core.execution import (
    LedgerSnapshot as CoreLedgerSnapshot,
)
from src.core.execution import (
    verify_transaction,
)
from src.core.genesis import validate_genesis_record
from src.core.keys import public_key_hex
from src.core.mempool import MAX_MEMPOOL_SIZE, Mempool
from src.core.primitives import ValidationError as CoreValidationError
from src.core.primitives import api_error_code, check_hash32
from src.core.recovery import verify_snapshot_integrity
from src.network.config import ClusterConfig, NodeConfig, load_cluster_config
from src.network.faults import FaultInjector, load_fault_injector_from_env
from src.network.peer_ingress import PeerIngressError, PeerIngressHandler, PeerIngressResponse
from src.network.sync import BlockSyncManager, SyncResult
from src.network.transport import HttpPeerTransport
from src.storage.errors import StorageBusyError, StorageError
from src.storage.repository import NodeStorage, compute_accounts_state_hash
from src.storage.types import ApplyResult

logger = logging.getLogger(__name__)

_KEY_PLACEHOLDER_PREFIX = "# Dev key placeholder"
_MAX_GENESIS_FILE_BYTES = 2 * 1024 * 1024
_PROPOSER_IDLE_POLL_S = 0.5
_PROPOSER_BUSY_POLL_S = 0.15

_CONFLICT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "CONTEXT_MISMATCH",
        "NONCE_CONFLICT",
        "INSUFFICIENT_FUNDS",
        "PENDING_CONFLICT",
    }
)


class ApiRuntimeError(Exception):
    """Structured HTTP API error raised by NodeRuntime and translated to ErrorResponse."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


def _map_core_validation_error(exc: CoreValidationError) -> ApiRuntimeError:
    code = api_error_code(exc.code)
    message = str(getattr(exc, "detail", None) or exc)
    if code == "MEMPOOL_FULL":
        return ApiRuntimeError(429, code, message, retry_after_s=2)
    if code in _CONFLICT_ERROR_CODES:
        return ApiRuntimeError(409, code, message)
    return ApiRuntimeError(422, code, message)


@dataclass
class _MutableTxCounters:
    submitted: int = 0
    admitted: int = 0
    rejected: int = 0
    committed: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def record_submitted(self) -> None:
        with self._lock:
            self.submitted += 1

    def record_admitted(self) -> None:
        with self._lock:
            self.admitted += 1

    def record_rejected(self) -> None:
        with self._lock:
            self.rejected += 1

    def record_committed(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self.committed += count

    def snapshot(self) -> TxCounters:
        with self._lock:
            return TxCounters(
                submitted=self.submitted,
                admitted=self.admitted,
                rejected=self.rejected,
                committed=self.committed,
            )


class _StorageCommittedLookup(Container[str]):
    """O(1) SQLite primary-key lookup adapter for Mempool.admit_transaction()."""

    def __init__(self, storage: NodeStorage) -> None:
        self._storage = storage

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str):
            return False
        return self._storage.get_committed_transaction(item) is not None


def _core_snapshot_from_storage(storage: NodeStorage) -> CoreLedgerSnapshot:
    snap = storage.load_snapshot()
    accounts = [
        {"address": acc.address, "balance": acc.balance, "nonce": acc.nonce}
        for acc in sorted(snap.accounts.values(), key=lambda item: item.address)
    ]
    return CoreLedgerSnapshot.from_accounts(snap.committed_height, snap.tip_hash, accounts)


def load_and_verify_genesis(
    genesis_path: Path,
    *,
    expected_chain_id: str,
) -> tuple[dict[str, Any], GenesisRecord]:
    """Load, strictly parse, and verify genesis.json (and optional sibling genesis.sha256)."""
    resolved = Path(genesis_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(
            f"Genesis file not found at {resolved}. Run scripts/generate-genesis.py first."
        )
    with resolved.open("rb") as fh:
        raw_bytes = fh.read(_MAX_GENESIS_FILE_BYTES + 1)
    if len(raw_bytes) > _MAX_GENESIS_FILE_BYTES:
        raise ValueError(f"Genesis file {resolved} exceeds {_MAX_GENESIS_FILE_BYTES} bytes.")

    parsed = parse_strict_json(raw_bytes)
    validated = validate_genesis_record(parsed)

    sha_path = resolved.with_suffix(".sha256")
    if sha_path.is_file():
        pinned_hash = sha_path.read_text(encoding="utf-8").strip()
        if pinned_hash != validated["genesis_hash"]:
            raise ValueError(
                f"Genesis hash mismatch between {resolved} ({validated['genesis_hash']}) "
                f"and {sha_path} ({pinned_hash})."
            )

    genesis_chain_id = validated["genesis"]["chain_id"]
    if genesis_chain_id != expected_chain_id:
        raise ValueError(
            f"Genesis chain_id {genesis_chain_id!r} does not match cluster config "
            f"{expected_chain_id!r}."
        )

    return validated, GenesisRecord.model_validate(validated)


def _validator_public_key(genesis_model: GenesisRecord, node_id: NodeId) -> str:
    for spec in genesis_model.genesis.validators:
        if spec.node_id == node_id:
            return spec.public_key
    raise ValueError(f"Unknown validator {node_id!r} in genesis registry.")


def load_validator_private_key(
    key_path: Path,
    *,
    node_id: NodeId,
    expected_public_key_hex: str,
) -> str:
    """Load validator Ed25519 private seed hex and verify it matches genesis registry."""
    resolved = Path(key_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(
            f"Validator key file for {node_id} not found at {resolved}. "
            "Run scripts/generate-genesis.py first."
        )
    raw = resolved.read_text(encoding="utf-8").strip()
    if not raw or raw.startswith(_KEY_PLACEHOLDER_PREFIX):
        raise ValueError(
            f"Validator key file {resolved} still contains a placeholder. "
            "Run scripts/generate-genesis.py to generate real Ed25519 dev keys."
        )
    private_hex = check_hash32(raw, f"{node_id}.private_key")
    derived_pub = public_key_hex(private_hex)
    if derived_pub != expected_public_key_hex:
        raise ValueError(
            f"Private key at {resolved} for {node_id} does not match genesis validator public key."
        )
    return private_hex


class _SyncAwarePeerIngress(PeerIngressHandler):
    """Wraps ConsensusPeerIngress to pause voting during SYNCING and trigger sync on 202 hints."""

    def __init__(self, runtime: NodeRuntime) -> None:
        self._runtime = runtime
        self._inner = runtime.consensus.ingress

    def _require_not_syncing_locked(self) -> None:
        """Reject proposal/vote while SYNCING; caller MUST hold self._runtime.consensus.lock."""
        if self._runtime.consensus.engine.state == ConsensusState.SYNCING:
            raise PeerIngressError(
                503,
                "NODE_SYNCING",
                "Node is syncing committed blocks from peers.",
            )

    def handle_propose(self, proposal: Proposal) -> PeerIngressResponse:
        with self._runtime.consensus.lock:
            self._require_not_syncing_locked()
            return self._inner.handle_propose(proposal)

    def handle_vote(self, vote: Vote, *, expected_phase: VotePhase) -> PeerIngressResponse:
        with self._runtime.consensus.lock:
            self._require_not_syncing_locked()
            return self._inner.handle_vote(vote, expected_phase=expected_phase)

    def handle_finalized(self, finalized: FinalizedBlock) -> PeerIngressResponse:
        with self._runtime.consensus.lock:
            engine = self._runtime.consensus.engine
            if engine.state == ConsensusState.SYNCING:
                if finalized.proposal.height > engine.target_height:
                    resp = self._inner.handle_finalized(finalized)
                else:
                    raise PeerIngressError(
                        503,
                        "NODE_SYNCING",
                        "Node is syncing committed blocks from peers.",
                    )
            else:
                resp = self._inner.handle_finalized(finalized)

        if resp.receipt.outcome == "sync-required":
            self._runtime.sync_manager.record_verified_target_height(finalized.proposal.height)
            self._runtime.sync_manager.schedule_sync(
                hint_height=finalized.proposal.height,
            )
        return resp


class NodeRuntime:
    """Full live validator runtime coordinating Storage, Network, Mempool, and Consensus."""

    def __init__(
        self,
        *,
        node_id: NodeId,
        cluster_config: ClusterConfig,
        genesis_record: GenesisRecord,
        core_context: CoreChainContext,
        storage: NodeStorage,
        transport: HttpPeerTransport,
        mempool: Mempool,
        consensus: ConsensusNodeService,
        clock: ClockPort,
    ) -> None:
        self.node_id: NodeId = node_id
        self.cluster_config = cluster_config
        self.node_config: NodeConfig = cluster_config.get_node(node_id)
        self.genesis_record = genesis_record
        self.core_context = core_context
        self.storage = storage
        self.transport = transport
        self.mempool = mempool
        self.consensus = consensus
        self.clock = clock
        self.process_started_at_ms = clock.now_ms()
        self.tx_counters = _MutableTxCounters()

        self._tx_coord_lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._propose_event: asyncio.Event | None = None
        self._proposer_task: asyncio.Task[None] | None = None
        self._sync_monitor_task: asyncio.Task[None] | None = None
        self._forward_tasks: dict[str, asyncio.Task[None]] = {}
        self._started = False
        self._closed = False
        self._storage_corrupted = False
        self.halt_reason: str | None = None

        self.sync_manager = BlockSyncManager(
            node_id=node_id,
            cluster_config=cluster_config,
            transport=transport,
            consensus=consensus,
            storage=storage,
            clock=clock,
            on_sync_completed=self._on_sync_completed,
            on_safety_halt=self._on_sync_safety_halt,
        )
        self.peer_ingress: PeerIngressHandler = _SyncAwarePeerIngress(self)
        self.consensus.transport_adapter.set_callbacks(
            on_timer_fire=self._handle_consensus_timer,
            on_proposal_fetched=self._handle_fetched_proposal,
        )

        self.storage.register_commit_listener(self._on_block_committed)

    def _on_sync_safety_halt(self, reason: str) -> None:
        self._enter_safety_halt(reason, storage_corrupted=False)

    def _handle_consensus_timer(self, token: Any) -> None:
        with self.consensus.lock:
            if self.consensus.engine.state in (
                ConsensusState.SYNCING,
                ConsensusState.SAFETY_HALT,
            ):
                return
            self.consensus.ingress.handle_timer(token)

    def _handle_fetched_proposal(self, proposal: Mapping[str, Any], peer_id: str) -> None:
        with self.consensus.lock:
            if self.consensus.engine.state in (
                ConsensusState.SYNCING,
                ConsensusState.SAFETY_HALT,
            ):
                logger.info(
                    "Ignoring fetched proposal while state=%s node=%s peer=%s",
                    self.consensus.engine.state.value,
                    self.node_id,
                    peer_id,
                )
                return
            self.consensus.ingress.handle_fetched_proposal(proposal, peer_id)

    @property
    def is_leader(self) -> bool:
        return self.cluster_config.is_leader(self.node_id)

    @classmethod
    def create(
        cls,
        *,
        node_id: NodeId,
        private_key_hex: str,
        genesis_record: Mapping[str, Any] | GenesisRecord,
        cluster_config: ClusterConfig,
        storage: NodeStorage | None = None,
        http_transport: HttpPeerTransport | None = None,
        fault_injector: FaultInjector | None = None,
        mempool: Mempool | None = None,
        clock: ClockPort | None = None,
        busy_timeout_ms: int = 2000,
    ) -> NodeRuntime:
        """Assemble a live validator NodeRuntime from validated objects."""
        raw_genesis = (
            genesis_record.model_dump()
            if isinstance(genesis_record, GenesisRecord)
            else dict(genesis_record)
        )
        validated_genesis = validate_genesis_record(raw_genesis)
        genesis_model = GenesisRecord.model_validate(validated_genesis)
        if genesis_model.genesis.chain_id != cluster_config.chain_id:
            raise ValueError(
                f"Genesis chain_id {genesis_model.genesis.chain_id!r} != "
                f"cluster_config.chain_id {cluster_config.chain_id!r}"
            )

        expected_pub = _validator_public_key(genesis_model, node_id)
        derived_pub = public_key_hex(check_hash32(private_key_hex, f"{node_id}.private_key"))
        if derived_pub != expected_pub:
            raise ValueError(
                f"Private key for {node_id} does not match genesis validator public key."
            )

        node_cfg = cluster_config.get_node(node_id)
        effective_storage = storage or NodeStorage(
            node_cfg.db_path,
            chain_id=cluster_config.chain_id,
            busy_timeout_ms=busy_timeout_ms,
        )
        effective_transport = http_transport or HttpPeerTransport(
            node_id,
            cluster_config,
            fault_injector=fault_injector,
        )
        effective_mempool = mempool or Mempool()
        effective_clock = clock or SystemClock()
        core_ctx = CoreChainContext.from_genesis_record(validated_genesis)

        consensus = ConsensusNodeService.create(
            node_id=node_id,
            private_key_hex=private_key_hex,
            genesis_record=genesis_model,
            cluster_config=cluster_config,
            storage=effective_storage,
            http_transport=effective_transport,
            clock=effective_clock,
        )

        return cls(
            node_id=node_id,
            cluster_config=cluster_config,
            genesis_record=genesis_model,
            core_context=core_ctx,
            storage=effective_storage,
            transport=effective_transport,
            mempool=effective_mempool,
            consensus=consensus,
            clock=effective_clock,
        )

    @classmethod
    def from_files(
        cls,
        *,
        node_id: NodeId,
        config_path: Path | str | None = None,
        genesis_path: Path | str | None = None,
        key_path: Path | str | None = None,
        fault_injector: FaultInjector | None = None,
        busy_timeout_ms: int = 2000,
    ) -> NodeRuntime:
        """Assemble a live validator NodeRuntime directly from disk config, genesis, and key."""
        cluster = load_cluster_config(config_path)
        node_cfg = cluster.get_node(node_id)

        if genesis_path is not None:
            resolved_genesis = Path(genesis_path).resolve()
        else:
            root = cluster.project_root or Path.cwd()
            resolved_genesis = (root / "config" / "genesis.json").resolve()

        _validated_dict, genesis_model = load_and_verify_genesis(
            resolved_genesis,
            expected_chain_id=cluster.chain_id,
        )
        expected_pub = _validator_public_key(genesis_model, node_id)
        resolved_key = Path(key_path).resolve() if key_path is not None else node_cfg.key_path
        private_key_hex = load_validator_private_key(
            resolved_key,
            node_id=node_id,
            expected_public_key_hex=expected_pub,
        )
        effective_fault_injector = (
            fault_injector if fault_injector is not None else load_fault_injector_from_env()
        )

        return cls.create(
            node_id=node_id,
            private_key_hex=private_key_hex,
            genesis_record=genesis_model,
            cluster_config=cluster,
            fault_injector=effective_fault_injector,
            busy_timeout_ms=busy_timeout_ms,
        )

    # -------------------------------------------------------------------------
    # Startup Ledger Integrity Verification (Issue #15 / T26)
    # -------------------------------------------------------------------------

    def _enter_safety_halt(self, reason: str, *, storage_corrupted: bool = False) -> str:
        self.halt_reason = reason
        if storage_corrupted:
            self._storage_corrupted = True
        with self.consensus.lock:
            self.consensus.engine.state = ConsensusState.SAFETY_HALT
        logger.error("Validator entered SAFETY_HALT node=%s reason=%s", self.node_id, reason)
        return reason

    def verify_startup_integrity(self) -> str | None:
        """Replay committed SQLite ledger from genesis and verify proofs before signing (T26).

        Returns None when local state is verified healthy, or the halt reason string
        after transitioning the validator into ConsensusState.SAFETY_HALT.
        """
        try:
            self.storage.verify_durability_pragmas()
            bundle = self.storage.load_integrity_bundle()
            snap = bundle.snapshot

            if snap.chain_id != self.core_context.chain_id:
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    f"stored chain_id {snap.chain_id!r} != {self.core_context.chain_id!r}",
                )
            if snap.genesis_hash != self.genesis_record.genesis_hash:
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    "stored genesis_hash does not match verified genesis file",
                )

            if bundle.genesis_row is None:
                raise CoreValidationError("CORRUPTED_LEDGER", "missing genesis row at height 0")
            genesis_stored = parse_strict_json(bundle.genesis_row.block_json.encode("utf-8"))
            expected_genesis_state_hash = compute_accounts_state_hash(
                self.genesis_record.genesis.accounts
            )
            if (
                bundle.genesis_row.block_hash != self.genesis_record.genesis_hash
                or bundle.genesis_row.prev_hash != self.genesis_record.genesis.prev_hash
                or bundle.genesis_row.state_hash != expected_genesis_state_hash
                or bundle.genesis_row.proposer_id is not None
                or bundle.genesis_row.timestamp_ms is not None
                or bundle.genesis_row.tx_list_hash is not None
                or bundle.genesis_row.transaction_count != 0
                or bundle.genesis_row.proposal_json is not None
                or bundle.genesis_row.certificate_json is not None
                or genesis_stored != self.genesis_record.model_dump()
            ):
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    "stored height-0 genesis block row does not match verified genesis",
                )

            if len(bundle.block_rows) != snap.committed_height:
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    f"block row count {len(bundle.block_rows)} != committed_height "
                    f"{snap.committed_height}",
                )

            raw_blocks: list[dict[str, Any]] = []
            expected_tx_tuples: list[tuple[str, int, str, int]] = []
            expected_tx_by_pos: dict[tuple[int, int], tuple[str, dict[str, Any]]] = {}

            for expected_height, row in enumerate(bundle.block_rows, start=1):
                if row.height != expected_height:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"expected committed block at height {expected_height}, got {row.height}",
                    )
                if row.proposal_json is None or row.certificate_json is None:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"committed block at height {expected_height} missing proposal/certificate",
                    )

                block_dict = parse_strict_json(row.block_json.encode("utf-8"))
                proposal_dict = parse_strict_json(row.proposal_json.encode("utf-8"))
                cert_dict = parse_strict_json(row.certificate_json.encode("utf-8"))

                if not isinstance(block_dict, dict) or not isinstance(proposal_dict, dict):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"non-object JSON stored in block/proposal at height {expected_height}",
                    )
                if proposal_dict.get("block") != block_dict:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"stored block_json differs from proposal_json.block at height "
                        f"{expected_height}",
                    )

                header = block_dict.get("header")
                txs = block_dict.get("transactions")
                if not isinstance(header, dict) or not isinstance(txs, list):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"malformed block structure at height {expected_height}",
                    )
                if (
                    row.block_hash != block_dict.get("block_hash")
                    or row.prev_hash != header.get("prev_hash")
                    or row.proposer_id != header.get("proposer_id")
                    or row.timestamp_ms != header.get("timestamp_ms")
                    or row.tx_list_hash != header.get("tx_list_hash")
                    or row.state_hash != header.get("state_hash")
                    or row.transaction_count != len(txs)
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"blocks table metadata columns mismatch block_json at height "
                        f"{expected_height}",
                    )

                checked_prop = verify_proposal(proposal_dict, self.consensus.context)
                if checked_prop["height"] != expected_height:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"proposal height mismatch at height {expected_height}",
                    )
                verify_certificate(
                    cert_dict,
                    self.consensus.context,
                    height=expected_height,
                    phase="COMMIT",
                    block_hash=checked_prop["block_hash"],
                )

                raw_blocks.append(block_dict)
                for tx_idx, tx in enumerate(txs):
                    expected_tx_tuples.append(
                        (str(tx["tx_id"]), expected_height, checked_prop["block_hash"], tx_idx)
                    )
                    expected_tx_by_pos[(expected_height, tx_idx)] = (
                        checked_prop["block_hash"],
                        tx,
                    )

            # Preserve exact stored state_hash from SQLite node_metadata (DO NOT recompute
            # via from_accounts) so tampering either accounts OR node_metadata.state_hash is caught.
            stored_accounts = tuple(
                {"address": acc.address, "balance": acc.balance, "nonce": acc.nonce}
                for acc in sorted(snap.accounts.values(), key=lambda item: item.address)
            )
            stored_core_snapshot = CoreLedgerSnapshot(
                committed_height=snap.committed_height,
                tip_hash=snap.tip_hash,
                state_hash=snap.state_hash,
                accounts=stored_accounts,
            )
            report = verify_snapshot_integrity(stored_core_snapshot, raw_blocks, self.core_context)

            actual_tx_tuples = [
                (rec.tx_id, rec.height, rec.block_hash, rec.tx_index)
                for rec in bundle.committed_tx_records
            ]
            actual_tx_ids = frozenset(rec.tx_id for rec in bundle.committed_tx_records)
            if actual_tx_tuples != expected_tx_tuples or actual_tx_ids != report.applied_tx_ids:
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    "committed_transactions index does not match replayed committed blocks",
                )

            if len(bundle.committed_tx_rows) != len(expected_tx_tuples):
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    "committed_transactions row count does not match replayed committed blocks",
                )
            for tx_row in bundle.committed_tx_rows:
                expected_entry = expected_tx_by_pos.get((tx_row.height, tx_row.tx_index))
                if expected_entry is None:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"unexpected committed_transactions entry at "
                        f"({tx_row.height}, {tx_row.tx_index})",
                    )
                expected_block_hash, expected_tx = expected_entry
                if tx_row.block_hash != expected_block_hash or tx_row.tx_id != str(
                    expected_tx["tx_id"]
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"committed_transactions key mismatch at "
                        f"({tx_row.height}, {tx_row.tx_index})",
                    )
                stored_tx = parse_strict_json(tx_row.tx_json.encode("utf-8"))
                if not isinstance(stored_tx, dict) or canonical_bytes(stored_tx) != canonical_bytes(
                    expected_tx
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        f"committed_transactions.tx_json mismatch at height {tx_row.height} "
                        f"tx_index {tx_row.tx_index}",
                    )

            # Verify durable recovery state for target_height before rebroadcasting any vote.
            recovery = self.storage.load_recovery_state()
            target_h = snap.target_height
            has_round_artifacts = any(
                item is not None
                for item in (
                    recovery.locked_block_hash,
                    recovery.own_prepare_vote,
                    recovery.prepared_certificate,
                    recovery.own_commit_vote,
                )
            )
            if has_round_artifacts and recovery.pending_proposal is None:
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    "durable round lock/vote/certificate exists without pending_proposal",
                )
            if recovery.pending_proposal is not None:
                checked_pending = verify_proposal(
                    recovery.pending_proposal.model_dump(),
                    self.consensus.context,
                )
                if (
                    checked_pending["height"] != target_h
                    or checked_pending["block"]["header"]["prev_hash"] != snap.tip_hash
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "pending_proposal does not match committed tip/target_height",
                    )
                if (
                    recovery.locked_block_hash is not None
                    and recovery.locked_block_hash != checked_pending["block_hash"]
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "height_locks block_hash conflicts with pending_proposal",
                    )
                if has_round_artifacts and recovery.locked_block_hash is None:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "durable round votes/certificate exist without matching height_locks",
                    )
                if not self.is_leader and recovery.own_prepare_vote is None:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "follower pending_proposal exists without own PREPARE vote",
                    )

            if recovery.locked_block_hash is not None and recovery.own_prepare_vote is None:
                raise CoreValidationError(
                    "CORRUPTED_LEDGER",
                    "durable height_locks exists without own PREPARE vote",
                )

            if recovery.own_prepare_vote is not None:
                checked_prep = verify_vote(
                    recovery.own_prepare_vote.model_dump(),
                    self.consensus.context,
                    expected_phase="PREPARE",
                )
                if checked_prep["sender_id"] != self.node_id or checked_prep["height"] != target_h:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "stored own PREPARE vote sender/height mismatch",
                    )
                if (
                    recovery.locked_block_hash is not None
                    and checked_prep["block_hash"] != recovery.locked_block_hash
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "stored own PREPARE vote conflicts with height_locks",
                    )

            if recovery.prepared_certificate is not None:
                if recovery.own_prepare_vote is None:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "stored PreparedCertificate exists without own PREPARE vote",
                    )
                verify_certificate(
                    recovery.prepared_certificate.model_dump(),
                    self.consensus.context,
                    height=target_h,
                    phase="PREPARE",
                    block_hash=recovery.own_prepare_vote.block_hash,
                )

            if recovery.own_commit_vote is not None:
                if recovery.own_prepare_vote is None or recovery.prepared_certificate is None:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "stored own COMMIT vote exists without own PREPARE and PreparedCertificate",
                    )
                checked_com = verify_vote(
                    recovery.own_commit_vote.model_dump(),
                    self.consensus.context,
                    expected_phase="COMMIT",
                )
                if checked_com["sender_id"] != self.node_id or checked_com["height"] != target_h:
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "stored own COMMIT vote sender/height mismatch",
                    )
                if (
                    recovery.locked_block_hash is not None
                    and checked_com["block_hash"] != recovery.locked_block_hash
                ):
                    raise CoreValidationError(
                        "CORRUPTED_LEDGER",
                        "stored own COMMIT vote conflicts with height_locks",
                    )
        except StorageBusyError:
            raise
        except ConsensusError as exc:
            if exc.code == "STORAGE_BUSY":
                raise
            return self._enter_safety_halt(
                f"CORRUPTED_LEDGER: {exc.message}",
                storage_corrupted=True,
            )
        except (
            CoreValidationError,
            StorageError,
            ValueError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ) as exc:
            detail = getattr(exc, "detail", None) or getattr(exc, "message", None) or str(exc)
            return self._enter_safety_halt(
                f"CORRUPTED_LEDGER: {detail}",
                storage_corrupted=True,
            )

        return None

    def ensure_ledger_readable(self) -> None:
        """Raise 503 NODE_HALTED if local storage failed startup integrity verification."""
        if self._storage_corrupted:
            raise ApiRuntimeError(
                503,
                "NODE_HALTED",
                "Node is halted due to local ledger integrity failure.",
            )

    # -------------------------------------------------------------------------
    # Lifecycle Management (FastAPI lifespan)
    # -------------------------------------------------------------------------

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Verify local integrity, attach loop, start consensus recovery/timers and sync monitor."""
        if self._started:
            return
        active_loop = loop
        if active_loop is None:
            active_loop = asyncio.get_running_loop()
        self._loop = active_loop
        self._closed = False
        self._propose_event = asyncio.Event()
        self.sync_manager.attach_loop(active_loop)

        # Verify persisted ledger & proofs BEFORE allowing any signing or voting (T26).
        halt_reason = self.verify_startup_integrity()
        if halt_reason is not None:
            self._started = True
            return

        try:
            self.consensus.start(active_loop)
        except ConsensusError as exc:
            if exc.code == "NODE_HALTED":
                self._enter_safety_halt(exc.message, storage_corrupted=True)
                self._started = True
                return
            raise
        self._started = True
        self._sync_monitor_task = active_loop.create_task(
            self._sync_monitor_loop(),
            name=f"minivoting-sync-monitor-{self.node_id}",
        )
        if self.is_leader:
            self._proposer_task = active_loop.create_task(
                self._leader_proposer_loop(),
                name=f"minivoting-proposer-{self.node_id}",
            )
            if len(self.mempool) > 0:
                self._notify_proposer()

    async def aclose(self) -> None:
        """Stop background sync/proposer/forwarding tasks, consensus timers, and HTTPX client."""
        self._closed = True
        self._started = False

        if self._propose_event is not None:
            self._propose_event.set()

        tasks_to_cancel: list[asyncio.Task[Any]] = []
        if self._proposer_task is not None and not self._proposer_task.done():
            self._proposer_task.cancel()
            tasks_to_cancel.append(self._proposer_task)
        if self._sync_monitor_task is not None and not self._sync_monitor_task.done():
            self._sync_monitor_task.cancel()
            tasks_to_cancel.append(self._sync_monitor_task)
        for task in list(self._forward_tasks.values()):
            if not task.done():
                task.cancel()
                tasks_to_cancel.append(task)
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self._proposer_task = None
        self._sync_monitor_task = None
        self._forward_tasks.clear()

        await self.sync_manager.aclose()
        await self.consensus.aclose()
        await self.transport.aclose()

    def _on_sync_completed(self, result: SyncResult) -> None:
        if result.status == "SYNCED" and result.synced_blocks > 0:
            if self.is_leader and len(self.mempool) > 0:
                self._notify_proposer()

    async def sync_from_peers(self, hint_height: int | None = None) -> SyncResult:
        """Trigger a single-flight sequential sync from configured peers."""
        return await self.sync_manager.sync_to_height(hint_height=hint_height)

    async def _sync_monitor_loop(self) -> None:
        """Background catch-up monitor for startup rejoin (T24) and partition heal (T21)."""
        poll_interval_s = max(
            0.25,
            min(
                self.cluster_config.runtime.stalled_probe_interval_s,
                self.cluster_config.runtime.proposal_timeout_s,
            ),
        )
        # Immediate catch-up probe on startup so restarted lagging followers sync quickly.
        try:
            if not self._closed:
                await self.sync_manager.sync_to_height()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Startup sync probe failed node=%s", self.node_id)

        while not self._closed:
            try:
                await asyncio.sleep(poll_interval_s)
            except asyncio.CancelledError:
                break
            if self._closed:
                break
            with self.consensus.lock:
                engine = self.consensus.engine
                state = engine.state
                retry_count = engine.retry_count
                committed_height = engine.committed_height
            if state == ConsensusState.SAFETY_HALT:
                break
            should_probe = (
                self.sync_manager.has_verified_gap(committed_height)
                or state
                in (
                    ConsensusState.WAIT_PROPOSAL,
                    ConsensusState.LEADER_UNAVAILABLE,
                    ConsensusState.STALLED,
                )
                or (
                    state in (ConsensusState.PREPARING, ConsensusState.COMMITTING)
                    and retry_count >= 1
                )
            )
            if not should_probe:
                continue
            try:
                await self.sync_manager.sync_to_height()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Periodic sync probe failed node=%s", self.node_id)

    # -------------------------------------------------------------------------
    # Post-Commit Hook (strictly outside SQLite transaction)
    # -------------------------------------------------------------------------

    def _on_block_committed(self, finalized: FinalizedBlock, apply_result: ApplyResult) -> None:
        if apply_result.status != "APPLIED":
            return
        tx_ids = [tx.tx_id for tx in finalized.proposal.block.transactions]
        self.tx_counters.record_committed(len(tx_ids))

        with self._tx_coord_lock:
            new_core_snap = _core_snapshot_from_storage(self.storage)
            self.mempool.reconcile_committed(
                new_core_snap,
                self.core_context,
                tx_ids,
                now_s=self.clock.monotonic_s(),
            )

        if tx_ids and self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._cancel_committed_forwards, tx_ids)

        if self.is_leader and len(self.mempool) > 0:
            self._notify_proposer()

    def _cancel_committed_forwards(self, tx_ids: list[str]) -> None:
        for tx_id in tx_ids:
            task = self._forward_tasks.pop(tx_id, None)
            if task is not None and not task.done():
                task.cancel()

    # -------------------------------------------------------------------------
    # Leader Proposal Loop & Follower Forwarding
    # -------------------------------------------------------------------------

    def _notify_proposer(self) -> None:
        if self._closed or not self.is_leader:
            return
        loop = self._loop
        event = self._propose_event
        if loop is None or event is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            event.set()
        else:
            loop.call_soon_threadsafe(event.set)

    def _try_propose_once(self) -> bool:
        """Attempt to build and propose one block if leader is idle at WAIT_PROPOSAL."""
        if self._closed or not self.is_leader:
            return False
        with self.consensus.lock:
            engine = self.consensus.engine
            if (
                engine.state
                not in (ConsensusState.WAIT_PROPOSAL, ConsensusState.LEADER_UNAVAILABLE)
                or engine.active_proposal is not None
            ):
                return False
            try:
                # Persist-before-send safety: if a proposal is already saved for target_height
                # (e.g. persist_prepare hit STORAGE_BUSY before lock/own PREPARE persisted),
                # retry proposing that exact saved block instead of building a conflicting one.
                existing = self.consensus.storage_adapter.get_proposal(engine.target_height)
                if existing is not None:
                    proposal = self.consensus.propose_block(existing["block"])
                    tx_count = len(proposal["block"]["transactions"])
                else:
                    core_snap = _core_snapshot_from_storage(self.storage)
                    proposal_ts = self.clock.now_ms()
                    batch = self.mempool.select_for_proposal(
                        core_snap,
                        self.core_context,
                        timestamp_ms=proposal_ts,
                        now_s=self.clock.monotonic_s(),
                    )
                    if not batch:
                        return False
                    proposal = self.consensus.propose_transactions(batch, timestamp_ms=proposal_ts)
                    tx_count = len(batch)
                logger.info(
                    "Leader proposed block node=%s height=%s block_hash=%s tx_count=%d",
                    self.node_id,
                    proposal["height"],
                    proposal["block_hash"],
                    tx_count,
                )
                return True
            except (ConsensusError, CoreValidationError, StorageBusyError) as exc:
                logger.warning(
                    "Leader proposal attempt skipped node=%s target_height=%d err=%s",
                    self.node_id,
                    engine.target_height,
                    exc,
                )
                return False

    async def _leader_proposer_loop(self) -> None:
        assert self._propose_event is not None
        while not self._closed:
            poll_s = _PROPOSER_BUSY_POLL_S if len(self.mempool) > 0 else _PROPOSER_IDLE_POLL_S
            try:
                await asyncio.wait_for(self._propose_event.wait(), timeout=poll_s)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                break
            self._propose_event.clear()
            if self._closed:
                break
            try:
                self._try_propose_once()
            except Exception:
                logger.exception("Unexpected error in leader proposer loop node=%s", self.node_id)

    def _schedule_forward(self, payload: Transaction) -> None:
        if self._closed or self.is_leader:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        tx_id = payload.tx_id

        def _spawn() -> None:
            if self._closed or loop.is_closed():
                return
            existing = self._forward_tasks.get(tx_id)
            if existing is not None and not existing.done():
                return
            if len(self._forward_tasks) >= MAX_MEMPOOL_SIZE:
                logger.warning(
                    "Forward queue full node=%s tx_id=%s size=%d",
                    self.node_id,
                    tx_id,
                    len(self._forward_tasks),
                )
                return

            async def _run() -> None:
                try:
                    res = await self.transport.forward_transaction(payload)
                    if not res.ok:
                        logger.warning(
                            "Follower tx forward ended without acceptance node=%s tx_id=%s "
                            "status=%s code=%s attempts=%d",
                            self.node_id,
                            tx_id,
                            res.status_code,
                            res.error_code,
                            res.attempts,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Unexpected error forwarding tx node=%s tx_id=%s",
                        self.node_id,
                        tx_id,
                    )
                finally:
                    current = asyncio.current_task()
                    if self._forward_tasks.get(tx_id) is current:
                        self._forward_tasks.pop(tx_id, None)

            task = loop.create_task(_run(), name=f"minivoting-forward-{self.node_id}-{tx_id[:8]}")
            self._forward_tasks[tx_id] = task

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _spawn()
        else:
            loop.call_soon_threadsafe(_spawn)

    # -------------------------------------------------------------------------
    # Public API Operations (called from src/api/app.py)
    # -------------------------------------------------------------------------

    def is_consensus_ready(self) -> bool:
        if not self._started or self._closed:
            return False
        with self.consensus.lock:
            return self.consensus.engine.state not in (
                ConsensusState.INITIALIZING,
                ConsensusState.SYNCING,
                ConsensusState.SAFETY_HALT,
            )

    def get_health(self) -> HealthResponse:
        return HealthResponse(
            status="ok",
            node_id=self.node_id,
            consensus_ready=self.is_consensus_ready(),
        )

    def get_status(self) -> NodeStatus:
        status = self.consensus.get_node_status()
        if status.sync_state == "SYNCED" and self.sync_manager.has_verified_gap(
            status.committed_height
        ):
            return status.model_copy(update={"sync_state": "SYNCING"})
        return status

    def get_round_status(self, height: int) -> RoundStatus | None:
        return self.consensus.get_round_status(height)

    def get_consensus_view(self, height: int) -> ConsensusView | None:
        return self.consensus.get_consensus_view(height)

    def get_metrics(self) -> Metrics:
        return Metrics(
            node_id=self.node_id,
            process_started_at_ms=self.process_started_at_ms,
            observed_at_ms=self.clock.now_ms(),
            transactions=self.tx_counters.snapshot(),
            peer=self.transport.snapshot_peer_counters(),
        )

    def _find_tx_in_active_proposal(self, tx_id: str) -> tuple[int, str] | None:
        with self.consensus.lock:
            prop = self.consensus.engine.active_proposal
            if prop is None:
                return None
            block = prop.get("block")
            if not isinstance(block, Mapping):
                return None
            for tx in block.get("transactions", ()):
                if isinstance(tx, Mapping) and tx.get("tx_id") == tx_id:
                    return int(prop["height"]), str(prop["block_hash"])
            return None

    def submit_transaction(self, payload: Transaction) -> tuple[int, TxSubmission]:
        """Validate, admit, and schedule a signed transaction (POST /transactions)."""
        self.tx_counters.record_submitted()

        with self.consensus.lock:
            state = self.consensus.engine.state
        if state == ConsensusState.SAFETY_HALT:
            self.tx_counters.record_rejected()
            raise ApiRuntimeError(503, "NODE_HALTED", "Node is halted for safety investigation.")
        if state == ConsensusState.SYNCING:
            self.tx_counters.record_rejected()
            raise ApiRuntimeError(503, "NODE_SYNCING", "Node is syncing blocks from peers.")
        if state == ConsensusState.INITIALIZING or not self._started:
            self.tx_counters.record_rejected()
            raise ApiRuntimeError(
                503, "CONSENSUS_NOT_READY", "Node consensus runtime is not ready yet."
            )

        tx_dict = payload.model_dump()
        # Always verify static fields, tx_id, and Ed25519 signature before duplicate checks.
        try:
            checked = verify_transaction(tx_dict, self.core_context)
        except CoreValidationError as exc:
            self.tx_counters.record_rejected()
            raise _map_core_validation_error(exc) from exc

        tx_id = checked["tx_id"]
        now_s = self.clock.monotonic_s()
        committed_lookup = _StorageCommittedLookup(self.storage)

        # Short-circuit already-committed retries without re-running Ed25519 verification
        # or loading a full account snapshot.
        if tx_id in committed_lookup:
            return (
                200,
                TxSubmission(
                    tx_id=tx_id,
                    admission="already-known",
                    status="committed",
                    observed_node_id=self.node_id,
                ),
            )

        # Check consensus active proposal BEFORE acquiring _tx_coord_lock to preserve
        # strict lock ordering (consensus.lock -> _tx_coord_lock -> mempool._lock).
        if self._find_tx_in_active_proposal(tx_id) is not None:
            return (
                202,
                TxSubmission(
                    tx_id=tx_id,
                    admission="already-known",
                    status="proposed",
                    observed_node_id=self.node_id,
                ),
            )

        with self._tx_coord_lock:
            if tx_id in committed_lookup:
                return (
                    200,
                    TxSubmission(
                        tx_id=tx_id,
                        admission="already-known",
                        status="committed",
                        observed_node_id=self.node_id,
                    ),
                )

            core_snap = _core_snapshot_from_storage(self.storage)
            try:
                admit = self.mempool.admit_transaction(
                    checked,
                    core_snap,
                    self.core_context,
                    committed_tx_ids=committed_lookup,
                    now_s=now_s,
                )
            except CoreValidationError as exc:
                self.tx_counters.record_rejected()
                raise _map_core_validation_error(exc) from exc

        if admit.status == "committed":
            return (
                200,
                TxSubmission(
                    tx_id=tx_id,
                    admission="already-known",
                    status="committed",
                    observed_node_id=self.node_id,
                ),
            )

        if admit.admission == "accepted":
            self.tx_counters.record_admitted()

        if self.is_leader:
            self._notify_proposer()
        else:
            self._schedule_forward(payload)

        return (
            202,
            TxSubmission(
                tx_id=tx_id,
                admission=admit.admission,
                status="pending",
                observed_node_id=self.node_id,
            ),
        )

    def lookup_transaction(self, tx_id: str) -> TxLookup:
        """Query local tx status in contract priority order (GET /transactions/{tx_id})."""
        committed = self.storage.get_committed_transaction(tx_id)
        if committed is not None:
            return TxLookup(
                tx_id=tx_id,
                status="committed",
                observed_node_id=self.node_id,
                height=committed.height,
                block_hash=committed.block_hash,
                reason=None,
            )

        proposed = self._find_tx_in_active_proposal(tx_id)
        if proposed is not None:
            prop_height, prop_hash = proposed
            return TxLookup(
                tx_id=tx_id,
                status="proposed",
                observed_node_id=self.node_id,
                height=prop_height,
                block_hash=prop_hash,
                reason=None,
            )

        mem_status, reason = self.mempool.lookup(tx_id, now_s=self.clock.monotonic_s())
        return TxLookup(
            tx_id=tx_id,
            status=mem_status,
            observed_node_id=self.node_id,
            height=None,
            block_hash=None,
            reason=reason,
        )
