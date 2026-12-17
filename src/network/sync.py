"""Sequential single-flight Block & CommitCertificate sync engine (Issue #15).

Implements docs/module-interfaces.md §4–§5:
- Single active sync run per node (serialized by asyncio.Lock) with bounded request
  budget and deadline so sync cannot loop indefinitely.
- Discovers ahead peers via configured cluster registry only (never unknown hosts).
- Never enters SYNCING or alters local tip based solely on unsigned status hints
  (docs/module-interfaces.md §5.3).
- Fetches strictly one FinalizedBlock per HTTP request (GET /blocks/{height}) for
  sequential height = local_committed_height + 1.
- Independently verifies Proposal signature, CommitCertificate (3/4 distinct genesis
  validators), and full block execution on parent snapshot before atomic commit.
- Rejects forged/invalid certificates or tampered blocks even if a peer advertises a
  longer chain (T25), immediately trying other configured peers.
- Enters ConsensusState.SYNCING while importing verified blocks so new proposal/vote
  creation is paused, and never overrides ConsensusState.SAFETY_HALT.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from src.api.schemas import NodeId
from src.consensus.errors import ConsensusError
from src.consensus.types import ClockPort, ConsensusState
from src.consensus.verification import verify_certificate, verify_proposal
from src.network.config import ClusterConfig
from src.network.transport import HttpPeerTransport
from src.storage.errors import StorageBusyError
from src.storage.repository import NodeStorage

if TYPE_CHECKING:
    from src.consensus.service import ConsensusNodeService

logger = logging.getLogger(__name__)

SyncOutcomeStatus = Literal[
    "SYNCED",
    "UP_TO_DATE",
    "NO_AHEAD_PEER",
    "FAILED",
    "HALTED",
]

DEFAULT_MAX_SYNC_REQUESTS = 64
DEFAULT_SYNC_RUN_DEADLINE_S = 30.0


@dataclass(frozen=True)
class SyncResult:
    """Structured outcome of a sequential block/certificate sync attempt."""

    status: SyncOutcomeStatus
    start_height: int
    committed_height: int
    synced_blocks: int
    target_hint_height: int | None = None
    rejected_peers: tuple[NodeId, ...] = ()
    requests_made: int = 0
    error_code: str | None = None
    error_message: str | None = None


class BlockSyncManager:
    """Single-flight sequential block/certificate synchronizer for one validator node."""

    def __init__(
        self,
        *,
        node_id: NodeId,
        cluster_config: ClusterConfig,
        transport: HttpPeerTransport,
        consensus: ConsensusNodeService,
        storage: NodeStorage,
        clock: ClockPort,
        on_sync_completed: Callable[[SyncResult], None] | None = None,
        max_requests_per_run: int = DEFAULT_MAX_SYNC_REQUESTS,
        run_deadline_s: float = DEFAULT_SYNC_RUN_DEADLINE_S,
    ) -> None:
        if max_requests_per_run < 1:
            raise ValueError("max_requests_per_run must be >= 1")
        if run_deadline_s <= 0:
            raise ValueError("run_deadline_s must be > 0")
        self.node_id: NodeId = node_id
        self.cluster_config = cluster_config
        self.transport = transport
        self.consensus = consensus
        self.storage = storage
        self.clock = clock
        self._on_sync_completed = on_sync_completed
        self.max_requests_per_run = max_requests_per_run
        self.run_deadline_s = run_deadline_s

        self._peer_ids: tuple[NodeId, ...] = tuple(
            peer.id  # type: ignore[misc]
            for peer in cluster_config.get_peers(node_id)
        )
        self._sync_lock = asyncio.Lock()
        self._state_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._pending_trigger = False
        self._pending_hint_height: int | None = None
        self._closed = False
        self._last_result: SyncResult | None = None

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._state_lock:
            self._loop = loop
            self._closed = False

    @property
    def last_result(self) -> SyncResult | None:
        with self._state_lock:
            return self._last_result

    def _peek_pending_hint(self) -> int:
        with self._state_lock:
            return self._pending_hint_height or 0

    def _consume_pending_trigger(self) -> tuple[bool, int | None]:
        with self._state_lock:
            if not self._pending_trigger:
                return False, None
            hint = self._pending_hint_height
            self._pending_trigger = False
            self._pending_hint_height = None
            return True, hint

    def schedule_sync(
        self,
        hint_height: int | None = None,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Schedule at most one background sync runner; thread-safe across FastAPI threads."""
        with self._state_lock:
            if self._closed:
                return
            self._pending_trigger = True
            if hint_height is not None:
                if self._pending_hint_height is None or hint_height > self._pending_hint_height:
                    self._pending_hint_height = hint_height
            target_loop = loop or self._loop

        if target_loop is None or target_loop.is_closed():
            return

        def _ensure_runner() -> None:
            with self._state_lock:
                if self._closed or target_loop.is_closed():
                    return
                if self._active_task is not None and not self._active_task.done():
                    return
                task = target_loop.create_task(
                    self._run_scheduled_syncs(),
                    name=f"minivoting-sync-{self.node_id}",
                )
                self._active_task = task

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is target_loop:
            _ensure_runner()
        else:
            target_loop.call_soon_threadsafe(_ensure_runner)

    async def _run_scheduled_syncs(self) -> None:
        try:
            while not self._closed:
                has_work, hint_height = self._consume_pending_trigger()
                if not has_work:
                    break
                result = await self.sync_to_height(hint_height=hint_height)
                if result.status == "HALTED":
                    break
                # Stop looping if nothing synced and no newer higher hint arrived.
                if result.synced_blocks == 0:
                    with self._state_lock:
                        if not self._pending_trigger:
                            break
                        if (
                            self._pending_hint_height is None
                            or self._pending_hint_height <= result.committed_height
                        ):
                            self._pending_trigger = False
                            self._pending_hint_height = None
                            break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in background sync runner node=%s", self.node_id)
        finally:
            current = asyncio.current_task()
            with self._state_lock:
                if self._active_task is current:
                    self._active_task = None

    async def _probe_peer_height(
        self, peer_id: NodeId, probe_height: int
    ) -> tuple[NodeId, int | None]:
        round_status = await self.transport.fetch_peer_status(peer_id, probe_height)
        if round_status is not None:
            return peer_id, round_status.committed_height
        node_status = await self.transport.fetch_node_status(peer_id)
        if node_status is not None:
            return peer_id, node_status.committed_height
        return peer_id, None

    async def _discover_peer_heights(self, local_height: int) -> tuple[dict[NodeId, int], int]:
        probe_height = local_height + 1
        results = await asyncio.gather(
            *(self._probe_peer_height(pid, probe_height) for pid in self._peer_ids),
            return_exceptions=True,
        )
        heights: dict[NodeId, int] = {}
        probes_attempted = len(self._peer_ids)
        for item in results:
            if isinstance(item, tuple):
                pid, claimed_height = item
                if claimed_height is not None:
                    heights[pid] = claimed_height
        return heights, probes_attempted

    async def sync_to_height(self, hint_height: int | None = None) -> SyncResult:
        """Sequentially fetch, independently verify, and atomically commit missing blocks."""
        async with self._sync_lock:
            result = await self._sync_to_height_locked(hint_height=hint_height)
            with self._state_lock:
                self._last_result = result
            if self._on_sync_completed is not None:
                try:
                    self._on_sync_completed(result)
                except Exception:
                    logger.exception("on_sync_completed callback failed node=%s", self.node_id)
            return result

    async def _sync_to_height_locked(self, hint_height: int | None) -> SyncResult:
        with self.consensus.lock:
            if self.consensus.engine.state == ConsensusState.SAFETY_HALT:
                current_h = self.consensus.engine.committed_height
                return SyncResult(
                    status="HALTED",
                    start_height=current_h,
                    committed_height=current_h,
                    synced_blocks=0,
                    target_hint_height=hint_height,
                    error_code="NODE_HALTED",
                    error_message="Node is halted for safety investigation.",
                )

        start_height = self.storage.load_snapshot().committed_height
        if hint_height is not None and hint_height <= start_height:
            return SyncResult(
                status="UP_TO_DATE",
                start_height=start_height,
                committed_height=start_height,
                synced_blocks=0,
                target_hint_height=hint_height,
            )

        peer_heights, probes_made = await self._discover_peer_heights(start_height)
        max_peer_height = max(peer_heights.values(), default=0)
        goal_height = max(max_peer_height, hint_height or 0)

        if goal_height <= start_height:
            status: SyncOutcomeStatus = "UP_TO_DATE" if peer_heights else "NO_AHEAD_PEER"
            return SyncResult(
                status=status,
                start_height=start_height,
                committed_height=start_height,
                synced_blocks=0,
                target_hint_height=hint_height,
                requests_made=probes_made,
            )

        ahead_peers = [pid for pid, h in peer_heights.items() if h > start_height]
        ahead_peers.sort(key=lambda pid: (-peer_heights[pid], pid))
        if hint_height is not None and hint_height > start_height:
            fallback_peers = sorted(pid for pid in self._peer_ids if pid not in ahead_peers)
            candidate_peers = ahead_peers + fallback_peers
        else:
            candidate_peers = ahead_peers

        local_height = start_height
        synced_blocks = 0
        requests_made = probes_made
        rejected_peers: set[NodeId] = set()
        entered_syncing = False
        prior_state: ConsensusState | None = None
        last_err_code: str | None = None
        last_err_msg: str | None = None
        halted_in_finally = False
        finally_halt_message: str | None = None
        deadline = self.clock.monotonic_s() + self.run_deadline_s

        try:
            while (
                local_height < goal_height
                and requests_made < self.max_requests_per_run
                and self.clock.monotonic_s() < deadline
                and not self._closed
            ):
                # Refresh committed height from storage in case normal consensus advanced it.
                try:
                    local_height = self.storage.load_snapshot().committed_height
                except StorageBusyError as exc:
                    last_err_code = exc.code
                    last_err_msg = exc.message
                    logger.warning(
                        "Storage busy refreshing snapshot during sync node=%s err=%s",
                        self.node_id,
                        exc.message,
                    )
                    break
                goal_height = max(goal_height, self._peek_pending_hint())
                if local_height >= goal_height:
                    break

                next_height = local_height + 1
                active_candidates = [pid for pid in candidate_peers if pid not in rejected_peers]
                if not active_candidates:
                    break

                committed_step = False
                for peer_id in active_candidates:
                    if (
                        requests_made >= self.max_requests_per_run
                        or self.clock.monotonic_s() >= deadline
                        or self._closed
                    ):
                        break

                    requests_made += 1
                    finalized = await self.transport.fetch_finalized(peer_id, next_height)
                    if finalized is None:
                        if peer_heights.get(peer_id, 0) >= next_height:
                            logger.warning(
                                "Peer advertised committed_height=%d but served missing or "
                                "schema-invalid FinalizedBlock at height=%d node=%s peer=%s",
                                peer_heights[peer_id],
                                next_height,
                                self.node_id,
                                peer_id,
                            )
                            rejected_peers.add(peer_id)
                            last_err_code = "INVALID_CERTIFICATE"
                            last_err_msg = (
                                f"Peer {peer_id} failed to serve valid FinalizedBlock "
                                f"for advertised height {next_height}."
                            )
                        continue

                    finalized_dict = finalized.model_dump()
                    try:
                        checked_prop = verify_proposal(
                            finalized_dict["proposal"],
                            self.consensus.context,
                        )
                        if checked_prop["height"] != next_height:
                            raise ConsensusError(
                                "INVALID_BLOCK",
                                f"Peer {peer_id} returned height {checked_prop['height']} "
                                f"instead of requested height {next_height}.",
                            )
                        verify_certificate(
                            finalized_dict["certificate"],
                            self.consensus.context,
                            height=next_height,
                            phase="COMMIT",
                            block_hash=checked_prop["block_hash"],
                        )
                    except (ConsensusError, ValueError) as exc:
                        err_code = getattr(exc, "code", "INVALID_CERTIFICATE")
                        logger.warning(
                            "Sync rejected unverified FinalizedBlock node=%s peer=%s "
                            "height=%d code=%s err=%s",
                            self.node_id,
                            peer_id,
                            next_height,
                            err_code,
                            exc,
                        )
                        rejected_peers.add(peer_id)
                        last_err_code = str(err_code)
                        last_err_msg = str(exc)
                        continue

                    # Independent cryptographic proof verified (leader sig + 3/4 COMMIT quorum).
                    # Now acquire consensus lock, enter SYNCING, and validate+commit atomically.
                    with self.consensus.lock:
                        engine = self.consensus.engine
                        if engine.state == ConsensusState.SAFETY_HALT:
                            return SyncResult(
                                status="HALTED",
                                start_height=start_height,
                                committed_height=engine.committed_height,
                                synced_blocks=synced_blocks,
                                target_hint_height=goal_height,
                                rejected_peers=tuple(sorted(rejected_peers)),
                                requests_made=requests_made,
                                error_code="NODE_HALTED",
                                error_message="Node entered SAFETY_HALT during sync.",
                            )

                        if not entered_syncing:
                            prior_state = engine.state
                            engine.state = ConsensusState.SYNCING
                            entered_syncing = True

                        try:
                            ingress_res = engine.on_finalized(finalized_dict, peer_id=peer_id)
                        except ConsensusError as exc:
                            if (
                                exc.code == "NODE_HALTED"
                                or engine.state == ConsensusState.SAFETY_HALT
                            ):
                                logger.error(
                                    "Safety halt triggered during sync node=%s peer=%s "
                                    "height=%d err=%s",
                                    self.node_id,
                                    peer_id,
                                    next_height,
                                    exc,
                                )
                                return SyncResult(
                                    status="HALTED",
                                    start_height=start_height,
                                    committed_height=engine.committed_height,
                                    synced_blocks=synced_blocks,
                                    target_hint_height=goal_height,
                                    rejected_peers=tuple(sorted(rejected_peers)),
                                    requests_made=requests_made,
                                    error_code="NODE_HALTED",
                                    error_message=exc.message,
                                )
                            logger.warning(
                                "Sync rejected block failing execution validation node=%s "
                                "peer=%s height=%d code=%s err=%s",
                                self.node_id,
                                peer_id,
                                next_height,
                                exc.code,
                                exc.message,
                            )
                            rejected_peers.add(peer_id)
                            last_err_code = exc.code
                            last_err_msg = exc.message
                            if synced_blocks == 0 and prior_state is not None:
                                engine.state = prior_state
                                entered_syncing = False
                            continue

                        if ingress_res.outcome == "applied":
                            synced_blocks += 1
                            local_height = engine.committed_height
                            goal_height = max(goal_height, self._peek_pending_hint())
                            if local_height < goal_height:
                                engine.state = ConsensusState.SYNCING
                            logger.info(
                                "Synced committed block node=%s peer=%s height=%d block_hash=%s",
                                self.node_id,
                                peer_id,
                                next_height,
                                checked_prop["block_hash"],
                            )
                            committed_step = True
                            break
                        if ingress_res.outcome == "duplicate":
                            local_height = engine.committed_height
                            goal_height = max(goal_height, self._peek_pending_hint())
                            if local_height < goal_height:
                                engine.state = ConsensusState.SYNCING
                            committed_step = True
                            break

                if not committed_step:
                    break
        finally:
            with self.consensus.lock:
                engine = self.consensus.engine
                if engine.state == ConsensusState.SAFETY_HALT:
                    halted_in_finally = True
                elif entered_syncing and engine.state == ConsensusState.SYNCING:
                    if synced_blocks > 0:
                        try:
                            engine.start()
                        except ConsensusError as exc:
                            if (
                                exc.code == "NODE_HALTED"
                                or engine.state == ConsensusState.SAFETY_HALT
                            ):
                                halted_in_finally = True
                                finally_halt_message = exc.message
                                logger.error(
                                    "Safety halt triggered exiting SYNCING node=%s err=%s",
                                    self.node_id,
                                    exc,
                                )
                            else:
                                # Never leave engine stuck in SYNCING on transient STORAGE_BUSY;
                                # fall back to WAIT_PROPOSAL so sync monitor and peer ingress
                                # remain recoverable on the next cycle.
                                engine.state = ConsensusState.WAIT_PROPOSAL
                                last_err_code = exc.code
                                last_err_msg = exc.message
                                logger.warning(
                                    "Transient error exiting SYNCING; returning to WAIT_PROPOSAL "
                                    "node=%s code=%s err=%s",
                                    self.node_id,
                                    exc.code,
                                    exc.message,
                                )
                    elif prior_state is not None:
                        engine.state = prior_state

        if halted_in_finally:
            with self.consensus.lock:
                halted_height = self.consensus.engine.committed_height
            return SyncResult(
                status="HALTED",
                start_height=start_height,
                committed_height=halted_height,
                synced_blocks=synced_blocks,
                target_hint_height=goal_height,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=requests_made,
                error_code="NODE_HALTED",
                error_message=(
                    finally_halt_message or "Node entered SAFETY_HALT while finalizing sync."
                ),
            )

        try:
            final_height = self.storage.load_snapshot().committed_height
        except StorageBusyError as exc:
            with self.consensus.lock:
                final_height = self.consensus.engine.committed_height
            last_err_code = last_err_code or exc.code
            last_err_msg = last_err_msg or exc.message
        if synced_blocks > 0:
            return SyncResult(
                status="SYNCED",
                start_height=start_height,
                committed_height=final_height,
                synced_blocks=synced_blocks,
                target_hint_height=goal_height,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=requests_made,
                error_code=last_err_code,
                error_message=last_err_msg,
            )

        if final_height >= goal_height:
            return SyncResult(
                status="UP_TO_DATE",
                start_height=start_height,
                committed_height=final_height,
                synced_blocks=0,
                target_hint_height=goal_height,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=requests_made,
            )

        return SyncResult(
            status="FAILED",
            start_height=start_height,
            committed_height=final_height,
            synced_blocks=0,
            target_hint_height=goal_height,
            rejected_peers=tuple(sorted(rejected_peers)),
            requests_made=requests_made,
            error_code=last_err_code or "SYNC_UNAVAILABLE",
            error_message=last_err_msg or "No valid finalized block could be fetched from peers.",
        )

    async def aclose(self) -> None:
        """Stop any scheduled background sync runner cleanly."""
        with self._state_lock:
            self._closed = True
            self._pending_trigger = False
            self._pending_hint_height = None
            task = self._active_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with self._state_lock:
            if self._active_task is task:
                self._active_task = None
