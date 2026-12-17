"""Async HTTPX ConsensusTransportPort adapter bridging ConsensusEngine to TV3."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine, Mapping
from typing import Any

from src.api.schemas import FinalizedBlock, NodeId, Proposal, Vote
from src.consensus.types import ConsensusChainContext, TimerToken
from src.network.config import ClusterConfig
from src.network.transport import HttpPeerTransport

logger = logging.getLogger(__name__)


class AsyncConsensusTransportAdapter:
    """Thread-safe async bridge from synchronous `ConsensusEngine` to `HttpPeerTransport`."""

    def __init__(
        self,
        *,
        node_id: NodeId,
        cluster_config: ClusterConfig,
        context: ConsensusChainContext,
        http_transport: HttpPeerTransport,
        on_timer_fire: Callable[[TimerToken], None] | None = None,
        on_proposal_fetched: Callable[[dict[str, Any], str], None] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.node_id: NodeId = node_id
        self.cluster_config = cluster_config
        self.context = context
        self.http_transport = http_transport
        self.peer_ids: tuple[NodeId, ...] = tuple(
            nid for nid in cluster_config.nodes if nid != node_id
        )
        self._on_timer_fire = on_timer_fire
        self._on_proposal_fetched = on_proposal_fetched
        self._loop = loop
        self._tasks: set[asyncio.Task[Any]] = set()
        self._timers: set[asyncio.TimerHandle] = set()
        self._inflight_proposal_heights: set[int] = set()
        self._closed = False
        self._dispatch_counts: dict[str, int] = {
            "propose": 0,
            "prepare": 0,
            "commit": 0,
            "finalized": 0,
            "req_proposal": 0,
            "retry_propose": 0,
            "retry_prepare": 0,
            "retry_commit": 0,
        }

    def get_dispatch_counts(self) -> dict[str, int]:
        """Return per-peer outbound dispatch counts including REQ_PROPOSAL."""
        return dict(self._dispatch_counts)

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def set_callbacks(
        self,
        *,
        on_timer_fire: Callable[[TimerToken], None],
        on_proposal_fetched: Callable[[dict[str, Any], str], None],
    ) -> None:
        self._on_timer_fire = on_timer_fire
        self._on_proposal_fetched = on_proposal_fetched

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._loop = running
        return running

    def _schedule_coro(
        self,
        coro_factory: Callable[[], Coroutine[Any, Any, None]],
        guard: Callable[[], bool] | None = None,
    ) -> None:
        if self._closed:
            return
        loop = self._get_loop()
        if loop is None:
            logger.debug(
                "No event loop attached; skipping async dispatch for node=%s", self.node_id
            )
            return

        def _spawn() -> None:
            if self._closed or loop.is_closed():
                return
            if guard is not None and not guard():
                return
            task = loop.create_task(coro_factory())
            self._tasks.add(task)
            task.add_done_callback(self._on_task_done)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _spawn()
        else:
            loop.call_soon_threadsafe(_spawn)

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning(
                    "Background peer dispatch error node=%s err=%s",
                    self.node_id,
                    exc,
                )

    def _dispatch_guard(self, action: str, *, is_retry: bool = False) -> Callable[[], bool]:
        """Record outbound peer dispatch only when an async task is actually spawned."""

        def _record() -> bool:
            self._dispatch_counts[action] += len(self.peer_ids)
            if is_retry:
                self._dispatch_counts[f"retry_{action}"] += len(self.peer_ids)
            return True

        return _record

    def broadcast_proposal(self, proposal: Mapping[str, Any], *, is_retry: bool = False) -> None:
        model = Proposal.model_validate(dict(proposal))

        async def _send() -> None:
            results = await asyncio.gather(
                *(
                    self.http_transport.send_proposal(peer_id, model, is_retry=is_retry)
                    for peer_id in self.peer_ids
                ),
                return_exceptions=True,
            )
            self._log_peer_results("propose", model.height, results, is_retry=is_retry)

        self._schedule_coro(_send, guard=self._dispatch_guard("propose", is_retry=is_retry))

    def broadcast_vote(self, vote: Mapping[str, Any], *, is_retry: bool = False) -> None:
        model = Vote.model_validate(dict(vote))
        action = model.phase.lower()

        async def _send() -> None:
            results = await asyncio.gather(
                *(
                    self.http_transport.send_vote(peer_id, model, is_retry=is_retry)
                    for peer_id in self.peer_ids
                ),
                return_exceptions=True,
            )
            self._log_peer_results(action, model.height, results, is_retry=is_retry)

        self._schedule_coro(_send, guard=self._dispatch_guard(action, is_retry=is_retry))

    def broadcast_finalized(self, finalized: Mapping[str, Any]) -> None:
        model = FinalizedBlock.model_validate(dict(finalized))

        async def _send() -> None:
            results = await asyncio.gather(
                *(self.http_transport.send_finalized(peer_id, model) for peer_id in self.peer_ids),
                return_exceptions=True,
            )
            self._log_peer_results("finalized", model.proposal.height, results, is_retry=False)

        self._schedule_coro(_send, guard=self._dispatch_guard("finalized"))

    def request_proposal(self, height: int) -> None:
        leader_id: NodeId = self.context.leader_id  # type: ignore[assignment]
        if leader_id == self.node_id:
            return

        def _reserve() -> bool:
            if height in self._inflight_proposal_heights:
                return False
            self._inflight_proposal_heights.add(height)
            self._dispatch_counts["req_proposal"] += 1
            return True

        async def _fetch() -> None:
            try:
                proposal = await self.http_transport.fetch_proposal(leader_id, height)
                logger.info(
                    "consensus_dispatch %s",
                    json.dumps(
                        {
                            "node_id": self.node_id,
                            "peer_id": leader_id,
                            "action": "req_proposal",
                            "height": height,
                            "found": proposal is not None,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                )
                if proposal is not None and self._on_proposal_fetched is not None:
                    self._on_proposal_fetched(proposal.model_dump(), leader_id)
            finally:
                self._inflight_proposal_heights.discard(height)

        self._schedule_coro(_fetch, guard=_reserve)

    def schedule_timer(self, delay_s: float, token: TimerToken) -> None:
        if self._closed:
            return
        loop = self._get_loop()
        if loop is None:
            return
        bounded_delay = max(0.0, float(delay_s))

        def _arm() -> None:
            if self._closed:
                return
            handle_box: list[asyncio.TimerHandle] = []

            def _fire() -> None:
                if handle_box:
                    self._timers.discard(handle_box[0])
                if not self._closed and self._on_timer_fire is not None:
                    self._on_timer_fire(token)

            handle = loop.call_later(bounded_delay, _fire)
            handle_box.append(handle)
            self._timers.add(handle)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _arm()
        else:
            loop.call_soon_threadsafe(_arm)

    def _log_peer_results(
        self, action: str, height: int, results: list[Any], *, is_retry: bool = False
    ) -> None:
        for peer_id, item in zip(self.peer_ids, results, strict=True):
            if isinstance(item, Exception):
                logger.warning(
                    "Peer transport exception node=%s peer=%s action=%s height=%s err=%s",
                    self.node_id,
                    peer_id,
                    action,
                    height,
                    item,
                )
            else:
                payload = {
                    "node_id": self.node_id,
                    "peer_id": peer_id,
                    "action": action,
                    "height": height,
                    "is_retry": is_retry,
                    "ok": bool(getattr(item, "ok", False)),
                    "status_code": getattr(item, "status_code", None),
                    "error_code": getattr(item, "error_code", None),
                    "sent_bytes": int(getattr(item, "sent_bytes", 0)),
                    "received_bytes": int(getattr(item, "received_bytes", 0)),
                }
                logger.info(
                    "consensus_dispatch %s",
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                )

    async def wait_idle(self, timeout_s: float = 5.0) -> None:
        """Await currently scheduled background broadcast/fetch tasks."""
        deadline = asyncio.get_running_loop().time() + timeout_s
        while self._tasks:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            pending = list(self._tasks)
            await asyncio.wait(pending, timeout=remaining)

    async def aclose(self) -> None:
        """Cancel pending timers and background network tasks."""
        self._closed = True
        for handle in list(self._timers):
            handle.cancel()
        self._timers.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
