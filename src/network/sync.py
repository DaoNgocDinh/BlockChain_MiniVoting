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
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from src.api.schemas import NodeId
from src.consensus.errors import ConsensusError
from src.consensus.types import ClockPort, ConsensusState
from src.consensus.verification import verify_certificate, verify_proposal
from src.network.config import ClusterConfig
from src.network.transport import HttpPeerTransport
from src.storage.errors import StorageBusyError, StorageUnavailableError
from src.storage.repository import NodeStorage

if TYPE_CHECKING:
    from src.consensus.service import ConsensusNodeService

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

SyncOutcomeStatus = Literal[
    "SYNCED",
    "PARTIAL",
    "UP_TO_DATE",
    "NO_AHEAD_PEER",
    "FAILED",
    "HALTED",
]

DEFAULT_MAX_SYNC_REQUESTS = 64
DEFAULT_SYNC_RUN_DEADLINE_S = 30.0


class _SyncRunBudget:
    """Shared per-run request counter and monotonic deadline across probe, fallback, and fetch."""

    def __init__(self, *, max_requests: int, deadline_s: float, clock: ClockPort) -> None:
        self.max_requests = max_requests
        self.deadline_s = deadline_s
        self._clock = clock
        self.requests_made = 0
        self._expired = False

    @property
    def expired(self) -> bool:
        if not self._expired and self._clock.monotonic_s() >= self.deadline_s:
            self._expired = True
        return self._expired

    def mark_expired(self) -> None:
        self._expired = True

    def remaining_s(self) -> float:
        if self._expired:
            return 0.0
        remaining = self.deadline_s - self._clock.monotonic_s()
        if remaining <= 0.0:
            self._expired = True
            return 0.0
        return remaining

    def budget_reached(self) -> bool:
        return self.requests_made >= self.max_requests

    def exhausted(self) -> bool:
        return self.budget_reached() or self.remaining_s() <= 0.0

    def try_consume(self) -> float | None:
        """Reserve one transport call if both request budget and deadline allow."""
        if self.requests_made >= self.max_requests:
            return None
        remaining = self.remaining_s()
        if remaining <= 0.0:
            return None
        self.requests_made += 1
        return remaining

    async def call(
        self, coro_factory: Callable[[], Coroutine[Any, Any, _T]]
    ) -> tuple[bool, _T | None]:
        """Run one deadline-bounded transport call; returns (was_called, result)."""
        remaining = self.try_consume()
        if remaining is None:
            return False, None
        task = asyncio.create_task(coro_factory())
        try:
            return True, await asyncio.wait_for(task, timeout=remaining)
        except TimeoutError:
            self._expired = True
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            return True, None
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise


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
        on_safety_halt: Callable[[str], None] | None = None,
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
        self._on_safety_halt = on_safety_halt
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
        self._verified_target_height: int = 0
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

    @property
    def verified_target_height(self) -> int:
        """Highest height backed by a cryptographically verified FinalizedBlock proof."""
        with self._state_lock:
            return self._verified_target_height

    def record_verified_target_height(self, height: int) -> None:
        """Record a cryptographically verified higher height (never from unsigned status hints)."""
        if height <= 0:
            return
        with self._state_lock:
            if height > self._verified_target_height:
                self._verified_target_height = height

    def has_verified_gap(self, committed_height: int) -> bool:
        """Return True while local committed_height lags behind a verified FinalizedBlock proof."""
        with self._state_lock:
            return self._verified_target_height > committed_height

    def _halt_engine_locked(self, reason: str) -> None:
        """Set SAFETY_HALT on consensus engine and notify runtime (holds consensus.lock)."""
        self.consensus.engine.enter_safety_halt(reason)
        if self._on_safety_halt is not None:
            try:
                self._on_safety_halt(reason)
            except Exception:
                logger.exception("on_safety_halt callback failed node=%s", self.node_id)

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
        self,
        peer_id: NodeId,
        probe_height: int,
        budget: _SyncRunBudget,
    ) -> tuple[NodeId, int | None]:
        called, round_status = await budget.call(
            lambda: self.transport.fetch_peer_status(peer_id, probe_height)
        )
        if not called:
            return peer_id, None
        if round_status is not None:
            return peer_id, round_status.committed_height
        if budget.exhausted():
            return peer_id, None
        called_fallback, node_status = await budget.call(
            lambda: self.transport.fetch_node_status(peer_id)
        )
        if called_fallback and node_status is not None:
            return peer_id, node_status.committed_height
        return peer_id, None

    async def _discover_peer_heights(
        self,
        local_height: int,
        budget: _SyncRunBudget,
    ) -> dict[NodeId, int]:
        if not self._peer_ids or budget.exhausted():
            return {}
        probe_height = local_height + 1
        tasks = [
            asyncio.create_task(self._probe_peer_height(pid, probe_height, budget))
            for pid in self._peer_ids
        ]
        try:
            remaining = budget.remaining_s()
            if remaining <= 0.0:
                budget.mark_expired()
                return {}
            done, pending = await asyncio.wait(tasks, timeout=remaining)
            if pending:
                budget.mark_expired()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            heights: dict[NodeId, int] = {}
            for task in done:
                if task.cancelled():
                    continue
                if task.exception() is not None:
                    continue
                pid, claimed_height = task.result()
                if claimed_height is not None:
                    heights[pid] = claimed_height
            return heights
        finally:
            unfinished = [t for t in tasks if not t.done()]
            if unfinished:
                for task in unfinished:
                    task.cancel()
                await asyncio.gather(*unfinished, return_exceptions=True)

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
        deadline = self.clock.monotonic_s() + self.run_deadline_s
        budget = _SyncRunBudget(
            max_requests=self.max_requests_per_run,
            deadline_s=deadline,
            clock=self.clock,
        )

        with self.consensus.lock:
            engine_h = self.consensus.engine.committed_height
            if self.consensus.engine.state == ConsensusState.SAFETY_HALT:
                return SyncResult(
                    status="HALTED",
                    start_height=engine_h,
                    committed_height=engine_h,
                    synced_blocks=0,
                    target_hint_height=hint_height,
                    error_code="NODE_HALTED",
                    error_message="Node is halted for safety investigation.",
                )

        try:
            start_height = self.storage.load_snapshot().committed_height
        except StorageBusyError as exc:
            return SyncResult(
                status="FAILED",
                start_height=engine_h,
                committed_height=engine_h,
                synced_blocks=0,
                target_hint_height=hint_height,
                error_code=exc.code,
                error_message=exc.message,
            )
        except StorageUnavailableError as exc:
            with self.consensus.lock:
                self._halt_engine_locked(exc.message)
                halted_h = self.consensus.engine.committed_height
            return SyncResult(
                status="HALTED",
                start_height=halted_h,
                committed_height=halted_h,
                synced_blocks=0,
                target_hint_height=hint_height,
                error_code="NODE_HALTED",
                error_message=exc.message,
            )

        verified_target = self.verified_target_height
        if (
            hint_height is not None
            and hint_height <= start_height
            and verified_target <= start_height
        ):
            return SyncResult(
                status="UP_TO_DATE",
                start_height=start_height,
                committed_height=start_height,
                synced_blocks=0,
                target_hint_height=hint_height,
            )

        peer_heights = await self._discover_peer_heights(start_height, budget)
        max_peer_height = max(peer_heights.values(), default=0)
        verified_target = self.verified_target_height
        goal_height = max(max_peer_height, hint_height or 0, verified_target)

        if goal_height <= start_height:
            if budget.expired:
                return SyncResult(
                    status="FAILED",
                    start_height=start_height,
                    committed_height=start_height,
                    synced_blocks=0,
                    target_hint_height=hint_height,
                    requests_made=budget.requests_made,
                    error_code="SYNC_TIMEOUT",
                    error_message="Sync run exceeded run_deadline_s while probing peers.",
                )
            status: SyncOutcomeStatus = "UP_TO_DATE" if peer_heights else "NO_AHEAD_PEER"
            return SyncResult(
                status=status,
                start_height=start_height,
                committed_height=start_height,
                synced_blocks=0,
                target_hint_height=hint_height,
                requests_made=budget.requests_made,
            )

        ahead_peers = [pid for pid, h in peer_heights.items() if h > start_height]
        ahead_peers.sort(key=lambda pid: (-peer_heights[pid], pid))
        if max(hint_height or 0, verified_target) > start_height:
            fallback_peers = sorted(pid for pid in self._peer_ids if pid not in ahead_peers)
            candidate_peers = ahead_peers + fallback_peers
        else:
            candidate_peers = ahead_peers

        local_height = start_height
        synced_blocks = 0
        rejected_peers: set[NodeId] = set()
        entered_syncing = False
        prior_state: ConsensusState | None = None
        last_err_code: str | None = None
        last_err_msg: str | None = None
        halted_in_finally = False
        finally_halt_message: str | None = None

        try:
            while local_height < goal_height and not budget.exhausted() and not self._closed:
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
                except StorageUnavailableError as exc:
                    with self.consensus.lock:
                        self._halt_engine_locked(exc.message)
                    halted_in_finally = True
                    finally_halt_message = exc.message
                    logger.error(
                        "Storage unavailable refreshing snapshot during sync node=%s err=%s",
                        self.node_id,
                        exc.message,
                    )
                    break

                goal_height = max(
                    goal_height, self._peek_pending_hint(), self.verified_target_height
                )
                if local_height >= goal_height:
                    break

                next_height = local_height + 1
                active_candidates = [pid for pid in candidate_peers if pid not in rejected_peers]
                if not active_candidates:
                    break

                committed_step = False
                storage_busy_abort = False
                for peer_id in active_candidates:
                    if budget.exhausted() or self._closed:
                        break

                    called, finalized = await budget.call(
                        lambda pid=peer_id, h=next_height: self.transport.fetch_finalized(pid, h)
                    )
                    if not called:
                        break
                    if finalized is None:
                        if budget.expired:
                            last_err_code = last_err_code or "SYNC_TIMEOUT"
                            last_err_msg = (
                                last_err_msg
                                or "Sync run exceeded run_deadline_s while fetching block."
                            )
                            break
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
                                requests_made=budget.requests_made,
                                error_code="NODE_HALTED",
                                error_message="Node entered SAFETY_HALT during sync.",
                            )

                        if not entered_syncing:
                            prior_state = engine.enter_syncing(reason="BLOCK_SYNC")
                            entered_syncing = True

                        try:
                            ingress_res = engine.on_finalized(finalized_dict, peer_id=peer_id)
                        except StorageUnavailableError as exc:
                            self._halt_engine_locked(exc.message)
                            logger.error(
                                "Storage unavailable triggered safety halt during sync node=%s "
                                "peer=%s height=%d err=%s",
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
                                requests_made=budget.requests_made,
                                error_code="NODE_HALTED",
                                error_message=exc.message,
                            )
                        except StorageBusyError as exc:
                            last_err_code = exc.code
                            last_err_msg = exc.message
                            storage_busy_abort = True
                            logger.warning(
                                "Transient STORAGE_BUSY applying synced block node=%s "
                                "peer=%s height=%d err=%s",
                                self.node_id,
                                peer_id,
                                next_height,
                                exc.message,
                            )
                            break
                        except ConsensusError as exc:
                            if (
                                exc.code == "NODE_HALTED"
                                or engine.state == ConsensusState.SAFETY_HALT
                            ):
                                self._halt_engine_locked(exc.message)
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
                                    requests_made=budget.requests_made,
                                    error_code="NODE_HALTED",
                                    error_message=exc.message,
                                )
                            if exc.code == "STORAGE_BUSY":
                                last_err_code = exc.code
                                last_err_msg = exc.message
                                storage_busy_abort = True
                                logger.warning(
                                    "Transient STORAGE_BUSY applying synced block node=%s "
                                    "peer=%s height=%d err=%s",
                                    self.node_id,
                                    peer_id,
                                    next_height,
                                    exc.message,
                                )
                                break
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
                                engine.exit_syncing(
                                    prior_state,
                                    reason="SYNC_STEP_REJECTED",
                                    rearm_timer=True,
                                )
                                entered_syncing = False
                            continue

                        if ingress_res.outcome == "applied":
                            synced_blocks += 1
                            local_height = engine.committed_height
                            goal_height = max(
                                goal_height,
                                self._peek_pending_hint(),
                                self.verified_target_height,
                            )
                            if local_height < goal_height:
                                engine.enter_syncing(reason="BLOCK_SYNC")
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
                            goal_height = max(
                                goal_height,
                                self._peek_pending_hint(),
                                self.verified_target_height,
                            )
                            if local_height < goal_height:
                                engine.enter_syncing(reason="BLOCK_SYNC")
                            committed_step = True
                            break

                if storage_busy_abort or not committed_step:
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
                        except StorageUnavailableError as exc:
                            self._halt_engine_locked(exc.message)
                            halted_in_finally = True
                            finally_halt_message = exc.message
                            logger.error(
                                "Storage unavailable exiting SYNCING node=%s err=%s",
                                self.node_id,
                                exc,
                            )
                        except StorageBusyError as exc:
                            engine.exit_syncing(
                                ConsensusState.WAIT_PROPOSAL,
                                reason=exc.code,
                                rearm_timer=True,
                            )
                            last_err_code = exc.code
                            last_err_msg = exc.message
                            logger.warning(
                                "Transient STORAGE_BUSY exiting SYNCING; returning to "
                                "WAIT_PROPOSAL node=%s err=%s",
                                self.node_id,
                                exc.message,
                            )
                        except ConsensusError as exc:
                            if (
                                exc.code == "NODE_HALTED"
                                or engine.state == ConsensusState.SAFETY_HALT
                            ):
                                self._halt_engine_locked(exc.message)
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
                                engine.exit_syncing(
                                    ConsensusState.WAIT_PROPOSAL,
                                    reason=exc.code,
                                    rearm_timer=True,
                                )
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
                        engine.exit_syncing(
                            prior_state,
                            reason=last_err_code or "SYNC_ABORTED",
                            rearm_timer=True,
                        )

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
                requests_made=budget.requests_made,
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
        except StorageUnavailableError as exc:
            with self.consensus.lock:
                self._halt_engine_locked(exc.message)
                halted_height = self.consensus.engine.committed_height
            return SyncResult(
                status="HALTED",
                start_height=start_height,
                committed_height=halted_height,
                synced_blocks=synced_blocks,
                target_hint_height=goal_height,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=budget.requests_made,
                error_code="NODE_HALTED",
                error_message=exc.message,
            )

        verified_target = self.verified_target_height
        effective_goal = max(goal_height, verified_target)
        if final_height < verified_target:
            incomplete_status: SyncOutcomeStatus = "PARTIAL" if synced_blocks > 0 else "FAILED"
            default_code = (
                "SYNC_TIMEOUT"
                if budget.expired
                else ("SYNC_BUDGET_EXHAUSTED" if budget.budget_reached() else "SYNC_INCOMPLETE")
            )
            return SyncResult(
                status=incomplete_status,
                start_height=start_height,
                committed_height=final_height,
                synced_blocks=synced_blocks,
                target_hint_height=effective_goal,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=budget.requests_made,
                error_code=last_err_code or default_code,
                error_message=(
                    last_err_msg
                    or f"Committed height {final_height} still lags behind verified height "
                    f"{verified_target}."
                ),
            )

        if synced_blocks > 0:
            return SyncResult(
                status="SYNCED",
                start_height=start_height,
                committed_height=final_height,
                synced_blocks=synced_blocks,
                target_hint_height=effective_goal,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=budget.requests_made,
                error_code=last_err_code,
                error_message=last_err_msg,
            )

        if final_height >= effective_goal:
            return SyncResult(
                status="UP_TO_DATE",
                start_height=start_height,
                committed_height=final_height,
                synced_blocks=0,
                target_hint_height=effective_goal,
                rejected_peers=tuple(sorted(rejected_peers)),
                requests_made=budget.requests_made,
            )

        fallback_code = (
            "SYNC_TIMEOUT"
            if budget.expired
            else ("SYNC_BUDGET_EXHAUSTED" if budget.budget_reached() else "SYNC_UNAVAILABLE")
        )
        fallback_msg = (
            "Sync run exceeded run_deadline_s."
            if budget.expired
            else (
                "Sync run reached max_requests_per_run."
                if budget.budget_reached()
                else "No valid finalized block could be fetched from peers."
            )
        )
        return SyncResult(
            status="FAILED",
            start_height=start_height,
            committed_height=final_height,
            synced_blocks=0,
            target_hint_height=effective_goal,
            rejected_peers=tuple(sorted(rejected_peers)),
            requests_made=budget.requests_made,
            error_code=last_err_code or fallback_code,
            error_message=last_err_msg or fallback_msg,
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
