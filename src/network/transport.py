"""Shared asynchronous HTTPX peer transport for MiniVoting v1.

Implements docs/module-interfaces.md §4 and docs/api-contract.md §2–§3:
- Single shared httpx.AsyncClient with per-request timeouts from RuntimeTimeouts.
- Peer routing strictly via ClusterConfig registry (never inferred from IPs).
- Streaming response byte limits before JSON parsing (4 KiB small / 512 KiB large).
- Peer timeouts and connection failures return structured PeerTransportResult with
  node_id/peer_id/action/context — never crashing the calling validator node.
- No nested retries on consensus POSTs (consensus timers drive retries).
- Transaction forwarding to fixed leader with exponential backoff + Retry-After.
- In-flight deduplication for fetch_proposal(peer_id, height).
- Live PeerCounters tracking for GET /metrics.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from src.api.schemas import (
    MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
    MAX_TX_OR_VOTE_BODY_BYTES,
    FinalizedBlock,
    NodeId,
    NodeStatus,
    PeerCounters,
    PeerDirectionCounters,
    PeerReceipt,
    Proposal,
    RoundStatus,
    Transaction,
    TxSubmission,
    Vote,
)
from src.network.config import ClusterConfig
from src.network.faults import FaultInjector

logger = logging.getLogger(__name__)

MessageKind = Literal["propose", "prepare", "commit", "finalized"]

_RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


def _serialize_wire_bytes(model: Any) -> bytes:
    return json.dumps(
        model.model_dump(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def _extract_error_code_and_message(raw_bytes: bytes, status_code: int) -> tuple[str, str]:
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, dict) and isinstance(detail.get("code"), str):
            return detail["code"], str(detail.get("message", ""))
    except (UnicodeDecodeError, ValueError):
        pass
    return f"HTTP_{status_code}", f"Peer returned HTTP {status_code}."


@dataclass(frozen=True)
class PeerTransportResult:
    """Structured outcome of an outbound peer HTTP call."""

    node_id: NodeId
    peer_id: NodeId
    action: str
    ok: bool
    retryable: bool
    status_code: int | None = None
    receipt: PeerReceipt | None = None
    submission: TxSubmission | None = None
    error_code: str | None = None
    error_message: str | None = None
    retry_after_s: float | None = None
    height: int | None = None
    tx_id: str | None = None
    sent_bytes: int = 0
    received_bytes: int = 0
    attempts: int = 1


@dataclass
class _MutableCounters:
    sent: int = 0
    received: int = 0
    retry_sent: int = 0
    sent_bytes: int = 0
    received_bytes: int = 0

    def to_dto(self) -> PeerDirectionCounters:
        return PeerDirectionCounters(
            sent=self.sent,
            received=self.received,
            retry_sent=self.retry_sent,
            sent_bytes=self.sent_bytes,
            received_bytes=self.received_bytes,
        )


class HttpPeerTransport:
    """Shared async HTTPX transport for a single MiniVoting validator node."""

    def __init__(
        self,
        node_id: NodeId,
        cluster_config: ClusterConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        fault_injector: FaultInjector | None = None,
    ) -> None:
        if node_id not in cluster_config.nodes:
            raise ValueError(f"Unknown local node_id '{node_id}'")
        self.node_id: NodeId = node_id
        self.cluster_config = cluster_config
        self.timeout_s: float = cluster_config.runtime.peer_request_timeout_s
        self._sleep_fn = sleep_fn
        self.fault_injector = fault_injector
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(self.timeout_s),
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        self._counters: dict[MessageKind, _MutableCounters] = {
            "propose": _MutableCounters(),
            "prepare": _MutableCounters(),
            "commit": _MutableCounters(),
            "finalized": _MutableCounters(),
        }
        self._inflight_proposal_fetches: dict[
            tuple[NodeId, int], asyncio.Task[Proposal | None]
        ] = {}

    async def __aenter__(self) -> HttpPeerTransport:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _peer_base_url(self, peer_id: NodeId) -> str:
        if peer_id == self.node_id:
            raise ValueError(f"Refusing to send peer HTTP request to self ('{self.node_id}')")
        return self.cluster_config.get_node(peer_id).base_url

    def record_received(self, kind: MessageKind, byte_count: int) -> None:
        """Record an inbound peer wire message for GET /metrics counters."""
        counter = self._counters[kind]
        counter.received += 1
        counter.received_bytes += max(0, byte_count)

    def snapshot_peer_counters(self) -> PeerCounters:
        """Return immutable PeerCounters DTO snapshot for GET /metrics."""
        return PeerCounters(
            propose=self._counters["propose"].to_dto(),
            prepare=self._counters["prepare"].to_dto(),
            commit=self._counters["commit"].to_dto(),
            finalized=self._counters["finalized"].to_dto(),
        )

    async def _read_bounded_body(
        self,
        response: httpx.Response,
        *,
        max_bytes: int,
    ) -> tuple[bytes | None, int]:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                return None, total
            if chunk:
                chunks.append(chunk)
        return b"".join(chunks), total

    async def _post_peer_message(
        self,
        *,
        peer_id: NodeId,
        route: str,
        kind: MessageKind,
        payload_bytes: bytes,
        height: int,
        is_retry: bool,
    ) -> PeerTransportResult:
        url = f"{self._peer_base_url(peer_id)}{route}"
        counter = self._counters[kind]
        counter.sent += 1
        if is_retry:
            counter.retry_sent += 1
        counter.sent_bytes += len(payload_bytes)

        duplicate_delivery = False
        if self.fault_injector is not None:
            decision = self.fault_injector.evaluate(self.node_id, peer_id, kind)
            if decision.blocked:
                logger.info(
                    "Fault injector blocked peer message node=%s peer=%s action=%s "
                    "height=%s reason=%s",
                    self.node_id,
                    peer_id,
                    kind,
                    height,
                    decision.reason,
                )
                return PeerTransportResult(
                    node_id=self.node_id,
                    peer_id=peer_id,
                    action=kind,
                    ok=False,
                    retryable=True,
                    error_code=decision.reason,
                    error_message=(
                        f"Fault injector blocked {kind} from {self.node_id} to {peer_id} "
                        f"at height {height} ({decision.reason})."
                    ),
                    height=height,
                    sent_bytes=len(payload_bytes),
                )
            if decision.delay_s > 0.0:
                await self._sleep_fn(decision.delay_s)
            duplicate_delivery = decision.duplicate

        primary = await self._execute_peer_post(
            url=url,
            peer_id=peer_id,
            kind=kind,
            payload_bytes=payload_bytes,
            height=height,
        )

        if duplicate_delivery:
            counter.sent += 1
            counter.sent_bytes += len(payload_bytes)
            await self._execute_peer_post(
                url=url,
                peer_id=peer_id,
                kind=kind,
                payload_bytes=payload_bytes,
                height=height,
            )

        return primary

    async def _execute_peer_post(
        self,
        *,
        url: str,
        peer_id: NodeId,
        kind: MessageKind,
        payload_bytes: bytes,
        height: int,
    ) -> PeerTransportResult:
        try:
            async with self._client.stream(
                "POST",
                url,
                content=payload_bytes,
                headers={"Content-Type": "application/json", "Content-Encoding": "identity"},
                timeout=self.timeout_s,
            ) as response:
                body_bytes, received_len = await self._read_bounded_body(
                    response,
                    max_bytes=MAX_TX_OR_VOTE_BODY_BYTES,
                )
                status_code = response.status_code
                retry_after = _parse_retry_after(response)
        except httpx.TimeoutException as exc:
            logger.warning(
                "Peer request timeout node=%s peer=%s action=%s height=%s timeout_s=%s err=%s",
                self.node_id,
                peer_id,
                kind,
                height,
                self.timeout_s,
                exc,
            )
            return PeerTransportResult(
                node_id=self.node_id,
                peer_id=peer_id,
                action=kind,
                ok=False,
                retryable=True,
                error_code="PEER_TIMEOUT",
                error_message=f"Timeout sending {kind} to {peer_id} at height {height}: {exc}",
                height=height,
                sent_bytes=len(payload_bytes),
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Peer connection error node=%s peer=%s action=%s height=%s err=%s",
                self.node_id,
                peer_id,
                kind,
                height,
                exc,
            )
            return PeerTransportResult(
                node_id=self.node_id,
                peer_id=peer_id,
                action=kind,
                ok=False,
                retryable=True,
                error_code="PEER_UNREACHABLE",
                error_message=(
                    f"Network error sending {kind} to {peer_id} at height {height}: {exc}"
                ),
                height=height,
                sent_bytes=len(payload_bytes),
            )

        if body_bytes is None:
            logger.warning(
                "Oversized peer response node=%s peer=%s action=%s height=%s bytes>%d",
                self.node_id,
                peer_id,
                kind,
                height,
                MAX_TX_OR_VOTE_BODY_BYTES,
            )
            return PeerTransportResult(
                node_id=self.node_id,
                peer_id=peer_id,
                action=kind,
                ok=False,
                retryable=False,
                status_code=status_code,
                error_code="RESPONSE_TOO_LARGE",
                error_message=(
                    f"Peer {peer_id} response for {kind} exceeded "
                    f"{MAX_TX_OR_VOTE_BODY_BYTES} bytes."
                ),
                height=height,
                sent_bytes=len(payload_bytes),
                received_bytes=received_len,
            )

        if status_code in (200, 202):
            try:
                receipt = PeerReceipt.model_validate_json(body_bytes)
            except (ValidationError, ValueError) as exc:
                logger.warning(
                    "Invalid PeerReceipt node=%s peer=%s action=%s height=%s err=%s",
                    self.node_id,
                    peer_id,
                    kind,
                    height,
                    exc,
                )
                return PeerTransportResult(
                    node_id=self.node_id,
                    peer_id=peer_id,
                    action=kind,
                    ok=False,
                    retryable=False,
                    status_code=status_code,
                    error_code="INVALID_PEER_RESPONSE",
                    error_message=f"Peer {peer_id} returned invalid PeerReceipt: {exc}",
                    height=height,
                    sent_bytes=len(payload_bytes),
                    received_bytes=received_len,
                )
            return PeerTransportResult(
                node_id=self.node_id,
                peer_id=peer_id,
                action=kind,
                ok=True,
                retryable=False,
                status_code=status_code,
                receipt=receipt,
                height=height,
                sent_bytes=len(payload_bytes),
                received_bytes=received_len,
            )

        err_code, err_msg = _extract_error_code_and_message(body_bytes, status_code)
        retryable = status_code in _RETRYABLE_HTTP_STATUSES or status_code >= 500
        logger.info(
            "Peer rejected message node=%s peer=%s action=%s height=%s status=%d code=%s",
            self.node_id,
            peer_id,
            kind,
            height,
            status_code,
            err_code,
        )
        return PeerTransportResult(
            node_id=self.node_id,
            peer_id=peer_id,
            action=kind,
            ok=False,
            retryable=retryable,
            status_code=status_code,
            error_code=err_code,
            error_message=err_msg,
            retry_after_s=retry_after,
            height=height,
            sent_bytes=len(payload_bytes),
            received_bytes=received_len,
        )

    # -------------------------------------------------------------------------
    # Outbound Peer Consensus Sends (module-interfaces.md §4)
    # -------------------------------------------------------------------------

    async def send_proposal(
        self,
        peer_id: NodeId,
        proposal: Proposal,
        *,
        is_retry: bool = False,
    ) -> PeerTransportResult:
        return await self._post_peer_message(
            peer_id=peer_id,
            route="/peer/propose",
            kind="propose",
            payload_bytes=_serialize_wire_bytes(proposal),
            height=proposal.height,
            is_retry=is_retry,
        )

    async def send_vote(
        self,
        peer_id: NodeId,
        vote: Vote,
        *,
        is_retry: bool = False,
    ) -> PeerTransportResult:
        if vote.phase == "PREPARE":
            route = "/peer/prepare"
            kind: MessageKind = "prepare"
        else:
            route = "/peer/commit"
            kind = "commit"
        return await self._post_peer_message(
            peer_id=peer_id,
            route=route,
            kind=kind,
            payload_bytes=_serialize_wire_bytes(vote),
            height=vote.height,
            is_retry=is_retry,
        )

    async def send_finalized(
        self,
        peer_id: NodeId,
        finalized: FinalizedBlock,
        *,
        is_retry: bool = False,
    ) -> PeerTransportResult:
        return await self._post_peer_message(
            peer_id=peer_id,
            route="/peer/finalized",
            kind="finalized",
            payload_bytes=_serialize_wire_bytes(finalized),
            height=finalized.proposal.height,
            is_retry=is_retry,
        )

    async def broadcast_proposal(
        self,
        proposal: Proposal,
        *,
        is_retry: bool = False,
    ) -> list[PeerTransportResult]:
        peers = self.cluster_config.get_peers(self.node_id)
        tasks = [
            self.send_proposal(peer.id, proposal, is_retry=is_retry)  # type: ignore[arg-type]
            for peer in peers
        ]
        return list(await asyncio.gather(*tasks))

    async def broadcast_vote(
        self,
        vote: Vote,
        *,
        is_retry: bool = False,
    ) -> list[PeerTransportResult]:
        peers = self.cluster_config.get_peers(self.node_id)
        tasks = [
            self.send_vote(peer.id, vote, is_retry=is_retry)  # type: ignore[arg-type]
            for peer in peers
        ]
        return list(await asyncio.gather(*tasks))

    async def broadcast_finalized(
        self,
        finalized: FinalizedBlock,
        *,
        is_retry: bool = False,
    ) -> list[PeerTransportResult]:
        peers = self.cluster_config.get_peers(self.node_id)
        tasks = [
            self.send_finalized(peer.id, finalized, is_retry=is_retry)  # type: ignore[arg-type]
            for peer in peers
        ]
        return list(await asyncio.gather(*tasks))

    # -------------------------------------------------------------------------
    # Pull / Probe / Sync Fetch Endpoints (module-interfaces.md §4)
    # -------------------------------------------------------------------------

    async def _fetch_json(
        self,
        *,
        peer_id: NodeId,
        route: str,
        action: str,
        height: int,
        max_bytes: int,
    ) -> bytes | None:
        url = f"{self._peer_base_url(peer_id)}{route}"
        if self.fault_injector is not None:
            decision = self.fault_injector.evaluate(
                self.node_id,
                peer_id,
                action,
                allow_duplicate=False,
            )
            if decision.blocked:
                logger.info(
                    "Fault injector blocked peer fetch node=%s peer=%s action=%s "
                    "height=%d reason=%s",
                    self.node_id,
                    peer_id,
                    action,
                    height,
                    decision.reason,
                )
                return None
            if decision.delay_s > 0.0:
                await self._sleep_fn(decision.delay_s)
        try:
            async with self._client.stream("GET", url, timeout=self.timeout_s) as response:
                if response.status_code != 200:
                    return None
                body_bytes, _ = await self._read_bounded_body(response, max_bytes=max_bytes)
                if body_bytes is None:
                    logger.warning(
                        "Oversized GET response node=%s peer=%s action=%s height=%d limit=%d",
                        self.node_id,
                        peer_id,
                        action,
                        height,
                        max_bytes,
                    )
                    return None
                return body_bytes
        except httpx.HTTPError as exc:
            logger.warning(
                "Peer fetch failed node=%s peer=%s action=%s height=%d err=%s",
                self.node_id,
                peer_id,
                action,
                height,
                exc,
            )
            return None

    async def _fetch_proposal_uncached(self, peer_id: NodeId, height: int) -> Proposal | None:
        raw = await self._fetch_json(
            peer_id=peer_id,
            route=f"/consensus/proposal?height={height}",
            action="fetch_proposal",
            height=height,
            max_bytes=MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
        )
        if raw is None:
            return None
        try:
            return Proposal.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            logger.warning(
                "Invalid proposal payload node=%s peer=%s height=%d err=%s",
                self.node_id,
                peer_id,
                height,
                exc,
            )
            return None

    async def fetch_proposal(self, peer_id: NodeId, height: int) -> Proposal | None:
        """Fetch stored proposal from peer with per-(peer, height) in-flight deduplication."""
        if height < 1:
            raise ValueError("height must be >= 1")
        key = (peer_id, height)
        existing_task = self._inflight_proposal_fetches.get(key)
        if existing_task is not None and not existing_task.done():
            return await existing_task

        task = asyncio.create_task(self._fetch_proposal_uncached(peer_id, height))
        self._inflight_proposal_fetches[key] = task
        try:
            return await task
        finally:
            if self._inflight_proposal_fetches.get(key) is task:
                self._inflight_proposal_fetches.pop(key, None)

    async def fetch_peer_status(self, peer_id: NodeId, height: int) -> RoundStatus | None:
        """Fetch peer RoundStatus hint via GET /consensus/status?height=H."""
        if height < 1:
            raise ValueError("height must be >= 1")
        raw = await self._fetch_json(
            peer_id=peer_id,
            route=f"/consensus/status?height={height}",
            action="fetch_peer_status",
            height=height,
            max_bytes=MAX_TX_OR_VOTE_BODY_BYTES,
        )
        if raw is None:
            return None
        try:
            return RoundStatus.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            logger.warning(
                "Invalid RoundStatus payload node=%s peer=%s height=%d err=%s",
                self.node_id,
                peer_id,
                height,
                exc,
            )
            return None

    async def fetch_node_status(self, peer_id: NodeId) -> NodeStatus | None:
        """Fetch peer NodeStatus hint via GET /status."""
        raw = await self._fetch_json(
            peer_id=peer_id,
            route="/status",
            action="fetch_node_status",
            height=0,
            max_bytes=MAX_TX_OR_VOTE_BODY_BYTES,
        )
        if raw is None:
            return None
        try:
            return NodeStatus.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            logger.warning(
                "Invalid NodeStatus payload node=%s peer=%s err=%s",
                self.node_id,
                peer_id,
                exc,
            )
            return None

    async def fetch_finalized(self, peer_id: NodeId, height: int) -> FinalizedBlock | None:
        """Fetch committed FinalizedBlock via GET /blocks/{height} (height >= 1)."""
        if height < 1:
            raise ValueError("height must be >= 1")
        raw = await self._fetch_json(
            peer_id=peer_id,
            route=f"/blocks/{height}",
            action="fetch_finalized",
            height=height,
            max_bytes=MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
        )
        if raw is None:
            return None
        try:
            return FinalizedBlock.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            logger.warning(
                "Invalid FinalizedBlock payload node=%s peer=%s height=%d err=%s",
                self.node_id,
                peer_id,
                height,
                exc,
            )
            return None

    # -------------------------------------------------------------------------
    # Follower -> Leader Transaction Forwarding (api-contract.md §2)
    # -------------------------------------------------------------------------

    async def forward_transaction(
        self,
        tx: Transaction,
        *,
        max_retries: int = 5,
        base_backoff_s: float = 0.5,
        max_backoff_s: float = 5.0,
    ) -> PeerTransportResult:
        """Forward verbatim signed transaction bytes to fixed leader with bounded retry."""
        leader_id: NodeId = self.cluster_config.leader_id  # type: ignore[assignment]
        if self.node_id == leader_id:
            raise ValueError("Leader must not recursively forward transactions to itself.")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        url = f"{self._peer_base_url(leader_id)}/transactions"
        payload_bytes = _serialize_wire_bytes(tx)
        last_result: PeerTransportResult | None = None

        for attempt in range(1, max_retries + 2):
            if self.fault_injector is not None:
                decision = self.fault_injector.evaluate(
                    self.node_id,
                    leader_id,
                    "forward_transaction",
                    allow_duplicate=False,
                )
                if decision.blocked:
                    last_result = PeerTransportResult(
                        node_id=self.node_id,
                        peer_id=leader_id,
                        action="forward_transaction",
                        ok=False,
                        retryable=True,
                        error_code=decision.reason,
                        error_message=(
                            f"Fault injector blocked tx {tx.tx_id} forward to {leader_id} "
                            f"({decision.reason})."
                        ),
                        tx_id=tx.tx_id,
                        sent_bytes=len(payload_bytes),
                        attempts=attempt,
                    )
                    if attempt <= max_retries:
                        backoff = min(base_backoff_s * (2 ** (attempt - 1)), max_backoff_s)
                        await self._sleep_fn(backoff)
                    continue
                if decision.delay_s > 0.0:
                    await self._sleep_fn(decision.delay_s)
            try:
                async with self._client.stream(
                    "POST",
                    url,
                    content=payload_bytes,
                    headers={"Content-Type": "application/json", "Content-Encoding": "identity"},
                    timeout=self.timeout_s,
                ) as response:
                    body_bytes, received_len = await self._read_bounded_body(
                        response,
                        max_bytes=MAX_TX_OR_VOTE_BODY_BYTES,
                    )
                    status_code = response.status_code
                    retry_after = _parse_retry_after(response)
            except httpx.TimeoutException as exc:
                last_result = PeerTransportResult(
                    node_id=self.node_id,
                    peer_id=leader_id,
                    action="forward_transaction",
                    ok=False,
                    retryable=True,
                    error_code="PEER_TIMEOUT",
                    error_message=f"Timeout forwarding tx {tx.tx_id} to {leader_id}: {exc}",
                    tx_id=tx.tx_id,
                    sent_bytes=len(payload_bytes),
                    attempts=attempt,
                )
            except httpx.HTTPError as exc:
                last_result = PeerTransportResult(
                    node_id=self.node_id,
                    peer_id=leader_id,
                    action="forward_transaction",
                    ok=False,
                    retryable=True,
                    error_code="PEER_UNREACHABLE",
                    error_message=f"Network error forwarding tx {tx.tx_id} to {leader_id}: {exc}",
                    tx_id=tx.tx_id,
                    sent_bytes=len(payload_bytes),
                    attempts=attempt,
                )
            else:
                if body_bytes is None:
                    return PeerTransportResult(
                        node_id=self.node_id,
                        peer_id=leader_id,
                        action="forward_transaction",
                        ok=False,
                        retryable=False,
                        status_code=status_code,
                        error_code="RESPONSE_TOO_LARGE",
                        error_message="Leader response exceeded 4 KiB limit.",
                        tx_id=tx.tx_id,
                        sent_bytes=len(payload_bytes),
                        received_bytes=received_len,
                        attempts=attempt,
                    )
                if status_code in (200, 202):
                    try:
                        submission = TxSubmission.model_validate_json(body_bytes)
                    except (ValidationError, ValueError) as exc:
                        return PeerTransportResult(
                            node_id=self.node_id,
                            peer_id=leader_id,
                            action="forward_transaction",
                            ok=False,
                            retryable=False,
                            status_code=status_code,
                            error_code="INVALID_PEER_RESPONSE",
                            error_message=f"Invalid TxSubmission from leader: {exc}",
                            tx_id=tx.tx_id,
                            sent_bytes=len(payload_bytes),
                            received_bytes=received_len,
                            attempts=attempt,
                        )
                    return PeerTransportResult(
                        node_id=self.node_id,
                        peer_id=leader_id,
                        action="forward_transaction",
                        ok=True,
                        retryable=False,
                        status_code=status_code,
                        submission=submission,
                        tx_id=tx.tx_id,
                        sent_bytes=len(payload_bytes),
                        received_bytes=received_len,
                        attempts=attempt,
                    )

                err_code, err_msg = _extract_error_code_and_message(body_bytes, status_code)
                retryable = status_code in _RETRYABLE_HTTP_STATUSES or status_code >= 500
                last_result = PeerTransportResult(
                    node_id=self.node_id,
                    peer_id=leader_id,
                    action="forward_transaction",
                    ok=False,
                    retryable=retryable,
                    status_code=status_code,
                    error_code=err_code,
                    error_message=err_msg,
                    retry_after_s=retry_after,
                    tx_id=tx.tx_id,
                    sent_bytes=len(payload_bytes),
                    received_bytes=received_len,
                    attempts=attempt,
                )
                if not retryable:
                    return last_result

            if attempt <= max_retries:
                backoff = min(base_backoff_s * (2 ** (attempt - 1)), max_backoff_s)
                if last_result.retry_after_s is not None:
                    delay = min(max(backoff, last_result.retry_after_s), max_backoff_s)
                else:
                    delay = backoff
                await self._sleep_fn(delay)

        assert last_result is not None
        return last_result
