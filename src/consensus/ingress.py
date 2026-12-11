"""Serialized PeerIngressHandler adapter connecting TV3 HTTP endpoints to ConsensusEngine."""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from typing import Any

from src.api.schemas import FinalizedBlock, NodeId, PeerReceipt, Proposal, Vote, VotePhase
from src.consensus.engine import ConsensusEngine
from src.consensus.errors import ConsensusError
from src.consensus.types import IngressResult, TimerToken
from src.network.peer_ingress import PeerIngressError, PeerIngressResponse

logger = logging.getLogger(__name__)


def _to_peer_response(node_id: NodeId, result: IngressResult) -> PeerIngressResponse:
    if result.outcome == "rejected":
        raise PeerIngressError(
            result.status_code,
            result.code or "INVALID_REQUEST",
            result.reason or "Message rejected by consensus engine.",
        )
    return PeerIngressResponse(
        status_code=result.status_code,
        receipt=PeerReceipt(
            node_id=node_id,
            height=result.height,
            outcome=result.outcome,
        ),
    )


def _to_peer_error(exc: ConsensusError) -> PeerIngressError:
    retry_after_s = 2 if (exc.status_code == 429 or exc.code == "STORAGE_BUSY") else None
    return PeerIngressError(
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
        retry_after_s=retry_after_s,
    )


class ConsensusPeerIngress:
    """Thread-safe serialized ingress implementing TV3's `PeerIngressHandler` protocol."""

    def __init__(
        self,
        *,
        engine: ConsensusEngine,
        lock: threading.RLock | None = None,
    ) -> None:
        self.engine = engine
        self.node_id: NodeId = engine.node_id  # type: ignore[assignment]
        self.lock = lock or threading.RLock()

    def start(self) -> None:
        with self.lock:
            self.engine.start()

    def propose_block(self, block: Mapping[str, Any]) -> dict[str, Any]:
        with self.lock:
            return self.engine.propose_block(block)

    def handle_propose(self, proposal: Proposal) -> PeerIngressResponse:
        with self.lock:
            try:
                res = self.engine.on_proposal(
                    proposal.model_dump(),
                    peer_id=proposal.sender_id,
                )
            except ConsensusError as exc:
                raise _to_peer_error(exc) from exc
            return _to_peer_response(self.node_id, res)

    def handle_vote(self, vote: Vote, *, expected_phase: VotePhase) -> PeerIngressResponse:
        with self.lock:
            try:
                res = self.engine.on_vote(
                    vote.model_dump(),
                    expected_phase=expected_phase,
                    peer_id=vote.sender_id,
                )
            except ConsensusError as exc:
                raise _to_peer_error(exc) from exc
            return _to_peer_response(self.node_id, res)

    def handle_finalized(self, finalized: FinalizedBlock) -> PeerIngressResponse:
        with self.lock:
            try:
                res = self.engine.on_finalized(
                    finalized.model_dump(),
                    peer_id=finalized.proposal.sender_id,
                )
            except ConsensusError as exc:
                raise _to_peer_error(exc) from exc
            return _to_peer_response(self.node_id, res)

    def handle_timer(self, token: TimerToken) -> None:
        with self.lock:
            try:
                self.engine.on_timer(token)
            except ConsensusError as exc:
                logger.warning(
                    "Timer handling error node=%s height=%s kind=%s err=%s",
                    self.node_id,
                    token.height,
                    token.kind,
                    exc,
                )

    def handle_fetched_proposal(self, proposal: Mapping[str, Any], peer_id: str) -> None:
        with self.lock:
            try:
                self.engine.on_proposal(proposal, peer_id=peer_id)
            except ConsensusError as exc:
                logger.info(
                    "Fetched proposal ignored node=%s peer=%s err=%s",
                    self.node_id,
                    peer_id,
                    exc,
                )
