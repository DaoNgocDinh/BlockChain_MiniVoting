"""Observation DTO builders aligned with TV3 API schemas and TV4 dashboard/timeline."""

from __future__ import annotations

import threading
import time

from src.api.schemas import (
    CommitCertificate,
    ConsensusView,
    NodeId,
    NodeStatus,
    Proposal,
    RoundStatus,
    VoteEvent,
)
from src.api.schemas import (
    ConsensusState as ApiConsensusState,
)
from src.consensus.engine import ConsensusEngine
from src.consensus.errors import ConsensusError
from src.consensus.types import ClockPort, ConsensusState, ConsensusStoragePort


class SystemClock:
    """Production `ClockPort` using monotonic seconds and Unix UTC millisecond timestamps."""

    def monotonic_s(self) -> float:
        return time.monotonic()

    def now_ms(self) -> int:
        return int(time.time() * 1000)


def _api_state_or_raise_halted(state: ConsensusState) -> ApiConsensusState:
    if state == ConsensusState.SAFETY_HALT:
        raise ConsensusError(
            "NODE_HALTED", "node is halted for safety investigation", status_code=503
        )
    return state.value  # type: ignore[return-value]


def build_node_status(
    engine: ConsensusEngine,
    clock: ClockPort,
    *,
    lock: threading.RLock | None = None,
) -> NodeStatus:
    """Build `NodeStatus` DTO from the consensus engine's current round state."""
    if lock is not None:
        with lock:
            return _build_node_status_unlocked(engine, clock)
    return _build_node_status_unlocked(engine, clock)


def _build_node_status_unlocked(engine: ConsensusEngine, clock: ClockPort) -> NodeStatus:
    consensus_state = _api_state_or_raise_halted(engine.state)
    sync_state = "SYNCING" if engine.state == ConsensusState.SYNCING else "SYNCED"
    return NodeStatus(
        protocol_version=engine.context.protocol_version,  # type: ignore[arg-type]
        chain_id=engine.context.chain_id,
        node_id=engine.node_id,  # type: ignore[arg-type]
        leader_id=engine.context.leader_id,  # type: ignore[arg-type]
        committed_height=engine.committed_height,
        tip_hash=engine.tip_hash,
        target_height=engine.target_height,
        consensus_state=consensus_state,
        phase=engine.get_phase(),
        sync_state=sync_state,
        observed_at_ms=clock.now_ms(),
    )


def build_round_status(
    engine: ConsensusEngine,
    storage: ConsensusStoragePort,
    height: int,
    clock: ClockPort,
    *,
    lock: threading.RLock | None = None,
) -> RoundStatus | None:
    """Build `RoundStatus` for current `target_height` or a committed height >= 1."""
    if lock is not None:
        with lock:
            return _build_round_status_unlocked(engine, storage, height, clock)
    return _build_round_status_unlocked(engine, storage, height, clock)


def _build_round_status_unlocked(
    engine: ConsensusEngine,
    storage: ConsensusStoragePort,
    height: int,
    clock: ClockPort,
) -> RoundStatus | None:
    _api_state_or_raise_halted(engine.state)
    if height < 1:
        return None
    node_id: NodeId = engine.node_id  # type: ignore[assignment]

    if height == engine.target_height:
        proposal_hash = (
            str(engine.active_proposal["block_hash"])
            if engine.active_proposal is not None
            else None
        )
        return RoundStatus(
            node_id=node_id,
            height=height,
            committed_height=engine.committed_height,
            target_height=engine.target_height,
            consensus_state=engine.state.value,  # type: ignore[arg-type]
            phase=engine.get_phase(),
            proposal_hash=proposal_hash,
            prepare_count=engine.prepare_votes.count if engine.prepare_votes is not None else 0,
            commit_count=engine.commit_votes.count if engine.commit_votes is not None else 0,
            is_locked=engine.locked_block_hash is not None,
            observed_at_ms=clock.now_ms(),
        )

    if height <= engine.committed_height:
        finalized = storage.get_finalized(height)
        if finalized is None:
            return None
        cert_sigs = finalized["certificate"]["signatures"]
        return RoundStatus(
            node_id=node_id,
            height=height,
            committed_height=engine.committed_height,
            target_height=engine.target_height,
            consensus_state="DECIDED",
            phase="COMMIT",
            proposal_hash=finalized["proposal"]["block_hash"],
            prepare_count=0,
            commit_count=len(cert_sigs),
            is_locked=False,
            observed_at_ms=clock.now_ms(),
        )

    return None


def build_consensus_view(
    engine: ConsensusEngine,
    storage: ConsensusStoragePort,
    height: int,
    clock: ClockPort,
    *,
    lock: threading.RLock | None = None,
) -> ConsensusView | None:
    """Build full `ConsensusView` (round, proposal, voter IDs, certificate, events)."""
    if lock is not None:
        with lock:
            return _build_consensus_view_unlocked(engine, storage, height, clock)
    return _build_consensus_view_unlocked(engine, storage, height, clock)


def _build_consensus_view_unlocked(
    engine: ConsensusEngine,
    storage: ConsensusStoragePort,
    height: int,
    clock: ClockPort,
) -> ConsensusView | None:
    round_status = _build_round_status_unlocked(engine, storage, height, clock)
    if round_status is None:
        return None

    if height == engine.target_height:
        proposal_model = (
            Proposal.model_validate(engine.active_proposal)
            if engine.active_proposal is not None
            else None
        )
        prepare_ids: list[NodeId] = (
            engine.prepare_votes.voter_ids()  # type: ignore[assignment]
            if engine.prepare_votes is not None
            else []
        )
        commit_ids: list[NodeId] = (
            engine.commit_votes.voter_ids()  # type: ignore[assignment]
            if engine.commit_votes is not None
            else []
        )
        events = [
            VoteEvent(
                seq=ev.seq,
                observed_at_ms=ev.observed_at_ms,
                peer_id=ev.peer_id,  # type: ignore[arg-type]
                sender_id=ev.sender_id,  # type: ignore[arg-type]
                phase=ev.phase,
                block_hash=ev.block_hash,
                outcome=ev.outcome,
                reason=ev.reason,
            )
            for ev in engine.get_events()
        ]
        return ConsensusView(
            round=round_status,
            proposal=proposal_model,
            prepare_voter_ids=prepare_ids,
            commit_voter_ids=commit_ids,
            certificate=None,
            events=events,
        )

    finalized = storage.get_finalized(height)
    if finalized is None:
        return None
    cert_model = CommitCertificate.model_validate(finalized["certificate"])
    commit_ids_sorted: list[NodeId] = sorted(cert_model.signatures.keys())  # type: ignore[assignment]
    return ConsensusView(
        round=round_status,
        proposal=Proposal.model_validate(finalized["proposal"]),
        prepare_voter_ids=[],
        commit_voter_ids=commit_ids_sorted,
        certificate=cert_model,
        events=[],
    )
