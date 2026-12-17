"""Sequential ConsensusStateMachine / ConsensusEngine decoupled from HTTP and SQLite.

Implements MiniVoting's three-phase PBFT-inspired consensus (PROPOSE -> PREPARE -> COMMIT)
with fixed leader, 3/4 quorum, durable persist-before-send locks, bounded early-vote
buffering, order-independent equivocation evidence collection, and timer-driven retries.
"""

from __future__ import annotations

import copy
import json
import logging
import random
from collections.abc import Callable, Mapping
from typing import Any

from src.consensus._wire import (
    VIEW_FIXED,
    canonical_bytes,
    sha256_hex,
)
from src.consensus.errors import ConsensusError
from src.consensus.types import (
    BlockValidatorPort,
    ClockPort,
    ConsensusChainContext,
    ConsensusRecoveryState,
    ConsensusRuntimeConfig,
    ConsensusState,
    ConsensusStoragePort,
    ConsensusTraceEvent,
    ConsensusTransportPort,
    IngressResult,
    LedgerSnapshotView,
    Phase,
    ProposalEquivocationEvidence,
    TimerToken,
    TraceDirection,
    TraceKind,
    VoteEventOutcome,
    VoteEventRecord,
    VotePhase,
)
from src.consensus.verification import (
    make_signed_proposal,
    make_signed_vote,
    verify_certificate,
    verify_proposal,
    verify_vote,
)
from src.consensus.votes import EarlyVoteBuffer, VoteSet

logger = logging.getLogger(__name__)


def validate_structural_block(
    block: Mapping[str, Any], snapshot: LedgerSnapshotView, context: ConsensusChainContext
) -> None:
    """Pure structural block checks for decoupled consensus simulation tests."""
    header = block["header"]
    txs = block["transactions"]
    if not isinstance(txs, list) or not (1 <= len(txs) <= context.max_transactions_per_block):
        raise ConsensusError("INVALID_BLOCK", "transaction count outside genesis block limits")
    if len(canonical_bytes(dict(block))) > context.max_block_bytes:
        raise ConsensusError("INVALID_BLOCK", "block exceeds max_block_bytes")
    if header["height"] != snapshot.committed_height + 1:
        raise ConsensusError(
            "INVALID_BLOCK",
            f"expected block height {snapshot.committed_height + 1}, got {header['height']}",
        )
    if header["prev_hash"] != snapshot.tip_hash:
        raise ConsensusError("INVALID_BLOCK", "block prev_hash does not match committed tip_hash")
    if header["proposer_id"] != context.leader_id:
        raise ConsensusError("UNAUTHORIZED_VALIDATOR", "block proposer_id must be fixed leader")
    if sha256_hex(canonical_bytes(list(txs))) != header["tx_list_hash"]:
        raise ConsensusError("INVALID_BLOCK", "tx_list_hash mismatch")
    if sha256_hex(canonical_bytes(dict(header))) != block["block_hash"]:
        raise ConsensusError("INVALID_BLOCK", "block_hash mismatch")


def _default_block_validator(
    block: Mapping[str, Any], snapshot: LedgerSnapshotView, context: ConsensusChainContext
) -> Any:
    """Use TV1's validate_block when available; otherwise verify structural commitments."""
    try:
        from src.core.execution import validate_block as core_validate_block

        return core_validate_block(block, snapshot, context)
    except ImportError:
        return validate_structural_block(block, snapshot, context)


class ConsensusEngine:
    """Single-node deterministic consensus state machine."""

    def __init__(
        self,
        *,
        node_id: str,
        private_key_hex: str | None,
        context: ConsensusChainContext,
        storage: ConsensusStoragePort,
        transport: ConsensusTransportPort,
        clock: ClockPort,
        block_validator: BlockValidatorPort | None = None,
        runtime: ConsensusRuntimeConfig | None = None,
        probe_jitter_fn: Callable[[float], float] | None = None,
        on_trace: Callable[[ConsensusTraceEvent], None] | None = None,
    ) -> None:
        if node_id not in context.validators:
            raise ConsensusError("UNAUTHORIZED_VALIDATOR", f"unknown local node_id {node_id!r}")
        self.node_id = node_id
        self.private_key_hex = private_key_hex
        self.context = context
        self.storage = storage
        self.transport = transport
        self.clock = clock
        self.block_validator = block_validator or _default_block_validator
        self.runtime = runtime or ConsensusRuntimeConfig()
        self._probe_jitter_fn = probe_jitter_fn or (lambda jitter: random.uniform(-jitter, jitter))

        self.state = ConsensusState.INITIALIZING
        self.committed_height = 0
        self.target_height = 1
        self.tip_hash = context.genesis_hash
        self.locked_block_hash: str | None = None
        self.active_proposal: dict[str, Any] | None = None
        self.own_prepare_vote: dict[str, Any] | None = None
        self.prepared_certificate: dict[str, Any] | None = None
        self.own_commit_vote: dict[str, Any] | None = None
        self.prepare_votes: VoteSet | None = None
        self.commit_votes: VoteSet | None = None
        self.early_buffer = EarlyVoteBuffer(max_total=self.runtime.max_early_votes)
        self.retry_count = 0
        self._validated_execution: tuple[str, int, Any] | None = None
        self._event_seq = 0
        self._timer_generation = 0
        self._events: list[VoteEventRecord] = []
        self._on_trace = on_trace
        self._trace_seq = 0
        self._message_counts: dict[str, int] = {
            "out_propose": 0,
            "out_prepare": 0,
            "out_commit": 0,
            "out_finalized": 0,
            "out_req_proposal": 0,
            "out_retry_propose": 0,
            "out_retry_prepare": 0,
            "out_retry_commit": 0,
            "in_propose": 0,
            "in_prepare": 0,
            "in_commit": 0,
            "in_finalized": 0,
        }
        self.proposal_equivocations: dict[int, ProposalEquivocationEvidence] = {}

    def start(self) -> None:
        """Load durable recovery state and initialize the active consensus round."""
        if self.state == ConsensusState.SAFETY_HALT:
            raise ConsensusError(
                "NODE_HALTED",
                "node is halted for safety investigation",
                status_code=503,
            )
        self.active_proposal = None
        self.locked_block_hash = None
        self.own_prepare_vote = None
        self.prepared_certificate = None
        self.own_commit_vote = None
        self._validated_execution = None
        self.retry_count = 0
        self.early_buffer.clear()

        try:
            recovery = self.storage.load_recovery_state()
            snap = recovery.snapshot
            pending = self._validate_recovery_state(recovery)
            self.committed_height = snap.committed_height
            self.target_height = snap.target_height
            self.tip_hash = snap.tip_hash
            self.locked_block_hash = recovery.locked_block_hash
            self.own_prepare_vote = recovery.own_prepare_vote
            self.prepared_certificate = recovery.prepared_certificate
            self.own_commit_vote = recovery.own_commit_vote
        except ConsensusError as exc:
            if exc.code == "STORAGE_BUSY":
                raise
            self.enter_safety_halt(exc.code)
            raise ConsensusError(
                "NODE_HALTED",
                f"corrupted recovery state: {exc.message}",
                status_code=503,
            ) from exc

        if pending is not None:
            if self.own_commit_vote is not None:
                self.active_proposal = pending
                self._init_vote_sets(pending["block_hash"])
                assert self.commit_votes is not None
                self.state = ConsensusState.COMMITTING
                self._emit_state_transition(
                    ConsensusState.COMMITTING,
                    height=self.target_height,
                    block_hash=pending["block_hash"],
                    reason="recovery",
                )
                if self.own_prepare_vote is not None and self.prepare_votes is not None:
                    self.prepare_votes.add_vote(self.own_prepare_vote, verify=False)
                self.commit_votes.add_vote(self.own_commit_vote, verify=False)
                self._schedule_timer("COMMIT", self.runtime.commit_timeout_s)
                self._send_vote(self.own_commit_vote, is_retry=True)
                return
            if self.own_prepare_vote is not None:
                self.active_proposal = pending
                self._init_vote_sets(pending["block_hash"])
                assert self.prepare_votes is not None
                self.state = ConsensusState.PREPARING
                self._emit_state_transition(
                    ConsensusState.PREPARING,
                    height=self.target_height,
                    block_hash=pending["block_hash"],
                    reason="recovery",
                )
                self.prepare_votes.add_vote(self.own_prepare_vote, verify=False)
                self._schedule_timer("PREPARE", self.runtime.prepare_timeout_s)
                self._send_vote(self.own_prepare_vote, is_retry=True)
                return

            # Proposal was persisted without durable lock or own PREPARE (leader crashed
            # between persist_leader_proposal and persist_prepare): keep active_proposal=None
            # so on_proposal validates and persists lock + own PREPARE.
            self.state = ConsensusState.WAIT_PROPOSAL
            if self.node_id == self.context.leader_id:
                self._send_proposal(pending, is_retry=True)
            self.on_proposal(pending, peer_id=self.context.leader_id)
            return

        self.state = ConsensusState.WAIT_PROPOSAL
        self._schedule_timer("PROPOSAL", self.runtime.proposal_timeout_s)

    def _validate_recovery_state(self, recovery: ConsensusRecoveryState) -> dict[str, Any] | None:
        """Verify integrity of persisted recovery artifacts before re-broadcasting."""
        snap = recovery.snapshot
        pending = recovery.pending_proposal
        has_round_artifacts = any(
            item is not None
            for item in (
                recovery.locked_block_hash,
                recovery.own_prepare_vote,
                recovery.prepared_certificate,
                recovery.own_commit_vote,
            )
        )
        if pending is None and not has_round_artifacts:
            return None
        if pending is None:
            raise ConsensusError(
                "INVALID_REQUEST", "recovery lock or vote without pending_proposal"
            )

        checked_pending = verify_proposal(pending, self.context)
        if checked_pending["height"] != snap.target_height:
            raise ConsensusError(
                "CONTEXT_MISMATCH",
                (
                    f"recovery proposal height {checked_pending['height']} "
                    f"!= target_height {snap.target_height}"
                ),
            )
        if checked_pending["block"]["header"]["prev_hash"] != snap.tip_hash:
            raise ConsensusError(
                "INVALID_BLOCK",
                "recovery proposal prev_hash does not match committed tip_hash",
            )

        block_hash = checked_pending["block_hash"]
        if recovery.locked_block_hash is not None and recovery.locked_block_hash != block_hash:
            raise ConsensusError(
                "PROPOSAL_CONFLICT",
                f"recovery lock {recovery.locked_block_hash} != proposal {block_hash}",
            )
        if has_round_artifacts and recovery.locked_block_hash != block_hash:
            raise ConsensusError(
                "PROPOSAL_CONFLICT",
                "recovery votes/certificate exist without matching durable lock",
            )
        if recovery.locked_block_hash is not None and recovery.own_prepare_vote is None:
            raise ConsensusError(
                "VOTE_CONFLICT",
                "recovery durable lock exists without own PREPARE vote",
            )

        if recovery.own_prepare_vote is not None:
            prep_vote = verify_vote(
                recovery.own_prepare_vote,
                self.context,
                expected_height=snap.target_height,
                expected_phase="PREPARE",
            )
            if prep_vote["sender_id"] != self.node_id or prep_vote["block_hash"] != block_hash:
                raise ConsensusError(
                    "CONTEXT_MISMATCH",
                    "recovery own PREPARE does not match local node_id or proposal block_hash",
                )

        if recovery.prepared_certificate is not None:
            if recovery.own_prepare_vote is None:
                raise ConsensusError(
                    "INVALID_CERTIFICATE",
                    "recovery PreparedCertificate exists without own PREPARE vote",
                )
            verify_certificate(
                recovery.prepared_certificate,
                self.context,
                height=snap.target_height,
                phase="PREPARE",
                block_hash=block_hash,
            )

        if recovery.own_commit_vote is not None:
            if recovery.own_prepare_vote is None or recovery.prepared_certificate is None:
                raise ConsensusError(
                    "VOTE_CONFLICT",
                    "recovery own COMMIT exists without own PREPARE and PreparedCertificate",
                )
            commit_vote = verify_vote(
                recovery.own_commit_vote,
                self.context,
                expected_height=snap.target_height,
                expected_phase="COMMIT",
            )
            if commit_vote["sender_id"] != self.node_id or commit_vote["block_hash"] != block_hash:
                raise ConsensusError(
                    "CONTEXT_MISMATCH",
                    "recovery own COMMIT does not match local node_id or proposal block_hash",
                )

        if self.node_id != self.context.leader_id and recovery.own_prepare_vote is None:
            raise ConsensusError(
                "PROPOSAL_CONFLICT",
                "follower recovery pending_proposal exists without own PREPARE vote",
            )

        try:
            exec_res = self.block_validator(checked_pending["block"], snap, self.context)
        except ConsensusError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", "INVALID_BLOCK")
            raise ConsensusError(code, str(exc), status_code=422) from exc
        self._validated_execution = (block_hash, snap.committed_height, exec_res)

        return checked_pending

    def propose_block(self, block: Mapping[str, Any]) -> dict[str, Any]:
        """Leader-only entry point: persist signed proposal, broadcast, and process locally."""
        if self.node_id != self.context.leader_id:
            raise ConsensusError("UNAUTHORIZED_VALIDATOR", "only fixed leader can propose blocks")
        if self.state == ConsensusState.SAFETY_HALT:
            raise ConsensusError("NODE_HALTED", "node is halted for safety investigation")
        if self.private_key_hex is None:
            raise ConsensusError("INVALID_REQUEST", "leader private key is not configured")

        snap = self.storage.load_snapshot()
        header = block.get("header") if isinstance(block, Mapping) else None
        proposed_height = header.get("height") if isinstance(header, Mapping) else None
        proposed_hash = block.get("block_hash") if isinstance(block, Mapping) else None
        is_target_round = (
            isinstance(proposed_height, int)
            and not isinstance(proposed_height, bool)
            and proposed_height == snap.target_height
        )
        if is_target_round and isinstance(proposed_hash, str):
            held_hash = (
                self.locked_block_hash
                if self.locked_block_hash is not None
                else (
                    self.active_proposal["block_hash"] if self.active_proposal is not None else None
                )
            )
            if held_hash is not None and held_hash != proposed_hash:
                raise ConsensusError(
                    "PROPOSAL_CONFLICT",
                    f"height {snap.target_height} already holds proposal/lock {held_hash}",
                    status_code=409,
                )

        existing = self.storage.get_proposal(snap.target_height) if is_target_round else None
        if existing is not None:
            if not isinstance(proposed_hash, str) or existing["block_hash"] != proposed_hash:
                raise ConsensusError(
                    "PROPOSAL_CONFLICT",
                    (
                        f"height {snap.target_height} already holds persisted proposal "
                        f"{existing['block_hash']}"
                    ),
                    status_code=409,
                )
            persisted = verify_proposal(existing, self.context)
            if (
                persisted["height"] != snap.target_height
                or persisted["block"]["header"]["prev_hash"] != snap.tip_hash
            ):
                raise ConsensusError(
                    "CONTEXT_MISMATCH",
                    "persisted proposal height/prev_hash does not match snapshot",
                    status_code=409,
                )
            self._send_proposal(persisted, is_retry=True)
            self.on_proposal(persisted, peer_id=self.node_id)
            return persisted

        proposal = make_signed_proposal(
            context=self.context,
            block=block,
            private_key_hex=self.private_key_hex,
        )
        persisted = self.storage.persist_leader_proposal(proposal, snap)
        self._send_proposal(persisted)
        self.on_proposal(persisted, peer_id=self.node_id)
        return persisted

    def on_proposal(
        self, proposal: Mapping[str, Any], *, peer_id: str | None = None
    ) -> IngressResult:
        """Process an incoming leader PROPOSE message."""
        if self.state == ConsensusState.SAFETY_HALT:
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                outcome="rejected",
                reason="NODE_HALTED",
            )
            raise ConsensusError("NODE_HALTED", "node is halted")

        try:
            checked = verify_proposal(proposal, self.context)
        except ConsensusError as exc:
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                outcome="rejected",
                reason=exc.code,
            )
            raise
        height = checked["height"]

        if height < self.target_height:
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=checked["block_hash"],
                outcome="ignored-stale",
            )
            return IngressResult(outcome="ignored-stale", height=height, status_code=200)
        if height > self.target_height:
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=checked["block_hash"],
                outcome="rejected",
                reason="HEIGHT_AHEAD",
            )
            raise ConsensusError(
                "HEIGHT_AHEAD",
                f"proposal height {height} is ahead of target_height {self.target_height}",
                status_code=409,
            )

        block_hash = checked["block_hash"]
        if self.active_proposal is not None:
            if self.active_proposal["block_hash"] == block_hash:
                self._emit_trace(
                    kind="PROPOSE",
                    direction="IN",
                    height=height,
                    peer_id=peer_id,
                    sender_id=checked["sender_id"],
                    block_hash=block_hash,
                    outcome="duplicate",
                )
                return IngressResult(outcome="duplicate", height=height, status_code=200)
            self._record_proposal_conflict(height, checked)
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason="PROPOSAL_CONFLICT",
            )
            raise ConsensusError(
                "PROPOSAL_CONFLICT",
                (
                    f"conflicting proposal at height {height}: "
                    f"already holding {self.active_proposal['block_hash']}"
                ),
                status_code=409,
            )

        if self.locked_block_hash is not None and self.locked_block_hash != block_hash:
            self._record_proposal_conflict(height, checked)
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason="PROPOSAL_CONFLICT",
            )
            raise ConsensusError(
                "PROPOSAL_CONFLICT",
                f"height {height} is durably locked to {self.locked_block_hash}",
                status_code=409,
            )

        prev_state = self.state
        self.state = ConsensusState.VALIDATING_PROPOSAL
        snap = self.storage.load_snapshot()
        try:
            exec_res = self.block_validator(checked["block"], snap, self.context)
        except ConsensusError as exc:
            self.state = prev_state
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason=exc.code,
            )
            raise
        except Exception as exc:
            self.state = prev_state
            code = getattr(exc, "code", "INVALID_BLOCK")
            self._emit_trace(
                kind="PROPOSE",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason=str(code),
            )
            raise ConsensusError(code, str(exc), status_code=422) from exc

        if self.private_key_hex is None:
            self.state = prev_state
            raise ConsensusError("INVALID_REQUEST", "validator private key is not configured")

        own_prepare = make_signed_vote(
            context=self.context,
            height=height,
            phase="PREPARE",
            block_hash=block_hash,
            sender_id=self.node_id,
            private_key_hex=self.private_key_hex,
        )
        # Persist-before-send: commit lock + own PREPARE before voting or broadcasting.
        try:
            persisted_prepare = self.storage.persist_prepare(checked, own_prepare, snap)
        except Exception:
            self.state = prev_state
            raise

        self._validated_execution = (block_hash, snap.committed_height, exec_res)
        self.locked_block_hash = block_hash
        self.active_proposal = checked
        self.own_prepare_vote = persisted_prepare
        self._init_vote_sets(block_hash)
        self.retry_count = 0
        self.state = ConsensusState.PREPARING
        self._emit_trace(
            kind="PROPOSE",
            direction="IN",
            height=height,
            peer_id=peer_id,
            sender_id=checked["sender_id"],
            block_hash=block_hash,
            outcome="accepted",
        )
        self._emit_state_transition(
            ConsensusState.PREPARING,
            height=height,
            block_hash=block_hash,
        )

        assert self.prepare_votes is not None
        self.prepare_votes.add_vote(persisted_prepare, verify=False)
        self._record_event(
            peer_id=self.node_id,
            sender_id=self.node_id,
            phase="PREPARE",
            block_hash=block_hash,
            outcome="valid",
            reason=None,
        )
        self._schedule_timer("PREPARE", self.runtime.prepare_timeout_s)
        self._send_vote(persisted_prepare)

        # Flush early PREPARE votes buffered before the proposal arrived.
        self._flush_early_buffer("PREPARE", expected_height=height, peer_id=peer_id)

        return IngressResult(
            outcome="accepted",
            height=height,
            status_code=200,
            prepared_certificate=self.prepared_certificate,
        )

    def on_vote(
        self,
        vote: Mapping[str, Any],
        *,
        expected_phase: VotePhase | None = None,
        peer_id: str | None = None,
    ) -> IngressResult:
        """Process an incoming PREPARE or COMMIT vote."""
        claimed_sender = (
            vote.get("sender_id")
            if isinstance(vote, Mapping) and vote.get("sender_id") in self.context.validators
            else None
        )
        raw_phase: VotePhase = (
            vote.get("phase")  # type: ignore[assignment]
            if isinstance(vote, Mapping) and vote.get("phase") in ("PREPARE", "COMMIT")
            else (expected_phase or "PREPARE")
        )
        raw_hash = (
            vote.get("block_hash")
            if isinstance(vote, Mapping) and isinstance(vote.get("block_hash"), str)
            else None
        )
        if self.state == ConsensusState.SAFETY_HALT:
            self._emit_trace(
                kind=raw_phase,
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                sender_id=claimed_sender,
                block_hash=raw_hash if raw_hash and len(raw_hash) == 64 else None,
                outcome="rejected",
                reason="NODE_HALTED",
            )
            raise ConsensusError("NODE_HALTED", "node is halted")

        try:
            checked = verify_vote(vote, self.context, expected_phase=expected_phase)
        except ConsensusError as exc:
            self._record_event(
                peer_id=peer_id,
                sender_id=claimed_sender,
                phase=raw_phase,
                block_hash=raw_hash if raw_hash and len(raw_hash) == 64 else None,
                outcome="invalid",
                reason=exc.code,
            )
            self._emit_trace(
                kind=raw_phase,
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                sender_id=claimed_sender,
                block_hash=raw_hash if raw_hash and len(raw_hash) == 64 else None,
                outcome="rejected",
                reason=exc.code,
            )
            raise

        height = checked["height"]
        if height < self.target_height:
            self._emit_trace(
                kind=checked["phase"],
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=checked["block_hash"],
                outcome="ignored-stale",
            )
            return IngressResult(outcome="ignored-stale", height=height, status_code=200)
        if height > self.target_height:
            self._emit_trace(
                kind=checked["phase"],
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=checked["block_hash"],
                outcome="rejected",
                reason="HEIGHT_AHEAD",
            )
            raise ConsensusError(
                "HEIGHT_AHEAD",
                f"vote height {height} is ahead of target_height {self.target_height}",
                status_code=409,
            )

        phase: VotePhase = checked["phase"]
        # Buffer early votes when proposal isn't validated yet, or COMMIT arrives before own COMMIT.
        if self.active_proposal is None or (phase == "COMMIT" and self.own_commit_vote is None):
            buf_outcome = self.early_buffer.add(checked)
            if buf_outcome == "duplicate":
                self._record_event(
                    peer_id=peer_id,
                    sender_id=checked["sender_id"],
                    phase=phase,
                    block_hash=checked["block_hash"],
                    outcome="duplicate",
                    reason=None,
                )
                self._emit_trace(
                    kind=phase,
                    direction="IN",
                    height=height,
                    peer_id=peer_id,
                    sender_id=checked["sender_id"],
                    block_hash=checked["block_hash"],
                    outcome="duplicate",
                )
                return IngressResult(outcome="duplicate", height=height, status_code=200)

            self._record_event(
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                phase=phase,
                block_hash=checked["block_hash"],
                outcome="buffered",
                reason="Waiting for proposal"
                if self.active_proposal is None
                else "Waiting for PREPARE quorum",
            )
            self._emit_trace(
                kind=phase,
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=checked["block_hash"],
                outcome="buffered",
            )
            if self.active_proposal is None:
                self._send_request_proposal(height)
            return IngressResult(outcome="buffered", height=height, status_code=202)

        return self._apply_verified_vote(checked, peer_id=peer_id)

    def _apply_verified_vote(
        self,
        checked: dict[str, Any],
        *,
        peer_id: str | None = None,
        from_buffer: bool = False,
    ) -> IngressResult:
        height = checked["height"]
        phase: VotePhase = checked["phase"]
        vote_set = self.prepare_votes if phase == "PREPARE" else self.commit_votes
        assert vote_set is not None

        res = vote_set.add_vote(checked, verify=False)
        if res.outcome == "equivocation":
            if res.is_new_equivocation and res.evidence is not None:
                self.storage.save_equivocation_evidence(res.evidence.vote_a, res.evidence.vote_b)
            self._record_event(
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                phase=phase,
                block_hash=checked["block_hash"],
                outcome="equivocation",
                reason="VOTE_CONFLICT",
            )
            if not from_buffer:
                self._emit_trace(
                    kind=phase,
                    direction="IN",
                    height=height,
                    peer_id=peer_id,
                    sender_id=checked["sender_id"],
                    block_hash=checked["block_hash"],
                    outcome="equivocation",
                    reason="VOTE_CONFLICT",
                )
            raise ConsensusError(
                "VOTE_CONFLICT",
                f"equivocation detected for {checked['sender_id']} in {phase} at height {height}",
                status_code=409,
            )

        if res.outcome == "duplicate":
            self._record_event(
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                phase=phase,
                block_hash=checked["block_hash"],
                outcome="duplicate",
                reason=None,
            )
            if not from_buffer:
                self._emit_trace(
                    kind=phase,
                    direction="IN",
                    height=height,
                    peer_id=peer_id,
                    sender_id=checked["sender_id"],
                    block_hash=checked["block_hash"],
                    outcome="duplicate",
                )
            # If quorum was already reached earlier but storage failed transiently
            # (e.g. STORAGE_BUSY or STALE_SNAPSHOT), retry progression on duplicate vote.
            progressed = self._progress_quorums(peer_id=peer_id)
            if progressed is not None:
                return progressed
            return IngressResult(
                outcome="duplicate",
                height=height,
                status_code=200,
                prepared_certificate=self.prepared_certificate,
            )

        self._record_event(
            peer_id=peer_id,
            sender_id=checked["sender_id"],
            phase=phase,
            block_hash=checked["block_hash"],
            outcome="valid",
            reason=None if res.outcome == "valid" else "OTHER_BLOCK_HASH",
        )
        if not from_buffer:
            self._emit_trace(
                kind=phase,
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=checked["sender_id"],
                block_hash=checked["block_hash"],
                outcome="accepted",
                reason=None if res.outcome == "valid" else "OTHER_BLOCK_HASH",
            )

        progressed = self._progress_quorums(peer_id=peer_id)
        if progressed is not None:
            return progressed

        return IngressResult(
            outcome="accepted",
            height=height,
            status_code=200,
            prepared_certificate=self.prepared_certificate,
        )

    def _progress_quorums(self, *, peer_id: str | None = None) -> IngressResult | None:
        """Advance state when PREPARE or COMMIT quorum is met (idempotent across retries)."""
        if (
            self.prepare_votes is not None
            and self.prepare_votes.has_quorum()
            and self.own_commit_vote is None
            and self.active_proposal is not None
        ):
            self._advance_to_commit_phase(peer_id=peer_id)

        if (
            self.commit_votes is not None
            and self.commit_votes.has_quorum()
            and self.state != ConsensusState.DECIDED
            and self.active_proposal is not None
        ):
            commit_cert = self.commit_votes.build_certificate()
            return self._finalize_round(self.active_proposal, commit_cert)

        return None

    def _advance_to_commit_phase(self, *, peer_id: str | None = None) -> None:
        assert self.prepare_votes is not None
        assert self.active_proposal is not None
        if self.private_key_hex is None:
            raise ConsensusError("INVALID_REQUEST", "validator private key is not configured")

        prepared_cert = self.prepare_votes.build_certificate()
        block_hash = self.active_proposal["block_hash"]
        own_commit = make_signed_vote(
            context=self.context,
            height=self.target_height,
            phase="COMMIT",
            block_hash=block_hash,
            sender_id=self.node_id,
            private_key_hex=self.private_key_hex,
        )
        snap = self.storage.load_snapshot()
        # Persist-before-send: only transition out of PREPARING/STALLED after DB commit succeeds.
        persisted_commit = self.storage.persist_commit(prepared_cert, own_commit, snap)

        self.prepared_certificate = prepared_cert
        self.state = ConsensusState.PREPARED
        self._emit_state_transition(
            ConsensusState.PREPARED,
            height=self.target_height,
            block_hash=block_hash,
        )
        self.retry_count = 0
        self.own_commit_vote = persisted_commit
        self.state = ConsensusState.COMMITTING
        self._emit_state_transition(
            ConsensusState.COMMITTING,
            height=self.target_height,
            block_hash=block_hash,
        )
        assert self.commit_votes is not None
        self.commit_votes.add_vote(persisted_commit, verify=False)
        self._record_event(
            peer_id=self.node_id,
            sender_id=self.node_id,
            phase="COMMIT",
            block_hash=block_hash,
            outcome="valid",
            reason=None,
        )
        self._schedule_timer("COMMIT", self.runtime.commit_timeout_s)
        self._send_vote(persisted_commit)

        # Only flush early COMMIT buffer AFTER own COMMIT is durably persisted.
        self._flush_early_buffer("COMMIT", expected_height=self.target_height, peer_id=peer_id)

    def _flush_early_buffer(
        self, phase: VotePhase, *, expected_height: int, peer_id: str | None = None
    ) -> None:
        """Apply buffered votes for `phase`, isolating per-vote errors such as VOTE_CONFLICT."""
        for buffered_vote in self.early_buffer.drain_phase(phase):
            if (
                self.state in (ConsensusState.DECIDED, ConsensusState.SAFETY_HALT)
                or self.target_height != expected_height
            ):
                break
            vote_set = self.prepare_votes if phase == "PREPARE" else self.commit_votes
            if vote_set is None:
                break
            try:
                self._apply_verified_vote(buffered_vote, peer_id=peer_id, from_buffer=True)
            except ConsensusError:
                # Equivocation evidence and vote events are already persisted inside
                # _apply_verified_vote; continue draining honest buffered votes.
                continue

    def on_finalized(
        self, finalized: Mapping[str, Any], *, peer_id: str | None = None
    ) -> IngressResult:
        """Verify and apply a FinalizedBlock (Proposal + CommitCertificate) fast-path."""
        if self.state == ConsensusState.SAFETY_HALT:
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                outcome="rejected",
                reason="NODE_HALTED",
            )
            raise ConsensusError("NODE_HALTED", "node is halted")
        if not isinstance(finalized, Mapping) or set(finalized.keys()) != {
            "proposal",
            "certificate",
        }:
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                outcome="rejected",
                reason="INVALID_REQUEST",
            )
            raise ConsensusError(
                "INVALID_REQUEST", "FinalizedBlock must contain proposal and certificate"
            )

        try:
            proposal = verify_proposal(finalized["proposal"], self.context)
            height = proposal["height"]
            block_hash = proposal["block_hash"]
            cert = verify_certificate(
                finalized["certificate"],
                self.context,
                height=height,
                phase="COMMIT",
                block_hash=block_hash,
            )
        except ConsensusError as exc:
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=self.target_height,
                peer_id=peer_id,
                outcome="rejected",
                reason=exc.code,
            )
            raise

        snap = self.storage.load_snapshot()
        if height <= snap.committed_height:
            existing = self.storage.get_finalized(height)
            if existing is not None and existing["proposal"]["block_hash"] == block_hash:
                if self.target_height <= snap.committed_height:
                    self._advance_to_next_height()
                self._emit_trace(
                    kind="FINALIZED",
                    direction="IN",
                    height=height,
                    peer_id=peer_id,
                    sender_id=proposal["sender_id"],
                    block_hash=block_hash,
                    outcome="duplicate",
                )
                return IngressResult(outcome="duplicate", height=height, status_code=200)
            self.enter_safety_halt(
                "CONFLICTING_FINALIZED",
                height=height,
                block_hash=block_hash,
            )
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=proposal["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason="NODE_HALTED",
            )
            raise ConsensusError(
                "NODE_HALTED",
                f"conflicting valid FinalizedBlock at already-committed height {height}",
                status_code=503,
            )

        if height > snap.target_height:
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=proposal["sender_id"],
                block_hash=block_hash,
                outcome="sync-required",
            )
            return IngressResult(
                outcome="sync-required",
                height=height,
                status_code=202,
                commit_certificate=cert,
            )

        try:
            exec_res = self.block_validator(proposal["block"], snap, self.context)
        except ConsensusError as exc:
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=proposal["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason=exc.code,
            )
            raise
        except Exception as exc:
            code = getattr(exc, "code", "INVALID_BLOCK")
            self._emit_trace(
                kind="FINALIZED",
                direction="IN",
                height=height,
                peer_id=peer_id,
                sender_id=proposal["sender_id"],
                block_hash=block_hash,
                outcome="rejected",
                reason=str(code),
            )
            raise ConsensusError(code, str(exc), status_code=422) from exc

        res = self._finalize_round(proposal, cert, base_snap=snap, execution_result=exec_res)
        self._emit_trace(
            kind="FINALIZED",
            direction="IN",
            height=height,
            peer_id=peer_id,
            sender_id=proposal["sender_id"],
            block_hash=block_hash,
            outcome=res.outcome,
        )
        return res

    def _finalize_round(
        self,
        proposal: dict[str, Any],
        commit_cert: dict[str, Any],
        *,
        base_snap: LedgerSnapshotView | None = None,
        execution_result: Any = None,
    ) -> IngressResult:
        snap = base_snap if base_snap is not None else self.storage.load_snapshot()
        block_hash = proposal["block_hash"]

        exec_res = execution_result
        if exec_res is None:
            if (
                self._validated_execution is not None
                and self._validated_execution[0] == block_hash
                and self._validated_execution[1] == snap.committed_height
                and self._validated_execution[2] is not None
            ):
                exec_res = self._validated_execution[2]
            else:
                try:
                    exec_res = self.block_validator(proposal["block"], snap, self.context)
                except ConsensusError:
                    raise
                except Exception as exc:
                    code = getattr(exc, "code", "INVALID_BLOCK")
                    raise ConsensusError(code, str(exc), status_code=422) from exc

        finalized = {"proposal": proposal, "certificate": commit_cert}
        apply_raw = self.storage.apply_committed_block(finalized, snap, exec_res)
        apply_status = getattr(apply_raw, "status", apply_raw)

        height = proposal["height"]
        if apply_status == "DUPLICATE":
            latest_snap = self.storage.load_snapshot()
            if (
                latest_snap.committed_height >= height
                and self.target_height <= latest_snap.committed_height
            ):
                self._advance_to_next_height()
            return IngressResult(
                outcome="duplicate",
                height=height,
                status_code=200,
                commit_certificate=commit_cert,
            )
        if apply_status == "CONFLICTING_FINALIZED":
            self.enter_safety_halt(
                "CONFLICTING_FINALIZED",
                height=height,
                block_hash=block_hash,
            )
            raise ConsensusError(
                "NODE_HALTED", f"conflicting finalized block at height {height}", status_code=503
            )
        if apply_status != "APPLIED":
            raise ConsensusError(
                "CONTEXT_MISMATCH", f"snapshot changed during commit ({apply_status})"
            )

        prepared_cert = self.prepared_certificate
        self.state = ConsensusState.DECIDED
        self._emit_state_transition(
            ConsensusState.DECIDED,
            height=height,
            block_hash=block_hash,
        )
        self._advance_to_next_height()
        self._send_finalized(finalized)
        return IngressResult(
            outcome="applied",
            height=height,
            status_code=200,
            prepared_certificate=prepared_cert,
            commit_certificate=commit_cert,
        )

    def on_timer(self, token: TimerToken) -> None:
        """Handle monotonic timer expiration; stale tokens are safely ignored."""
        if token.height != self.target_height or token.view != VIEW_FIXED:
            return
        if token.generation != 0 and token.generation != self._timer_generation:
            return
        if self.state in (
            ConsensusState.DECIDED,
            ConsensusState.SAFETY_HALT,
            ConsensusState.SYNCING,
        ):
            return

        if token.kind == "PROPOSAL":
            if self.state in (ConsensusState.WAIT_PROPOSAL, ConsensusState.LEADER_UNAVAILABLE) and (
                self.active_proposal is None
            ):
                prev = self.state
                self.state = ConsensusState.LEADER_UNAVAILABLE
                if prev != ConsensusState.LEADER_UNAVAILABLE:
                    self._emit_state_transition(
                        ConsensusState.LEADER_UNAVAILABLE,
                        height=self.target_height,
                        reason="PROPOSAL_TIMEOUT",
                    )
                self._send_request_proposal(self.target_height)
                self._schedule_timer("PROPOSAL", self.runtime.proposal_timeout_s)
            return

        if token.kind == "PREPARE":
            if self.state != ConsensusState.PREPARING or token.attempt != self.retry_count:
                return
            try:
                if self._progress_quorums() is not None:
                    return
            except ConsensusError:
                pass
            if self.state != ConsensusState.PREPARING:
                return
            if self.retry_count < self.runtime.max_fast_retries:
                self.retry_count += 1
                own_prepare = self.storage.get_own_signed_vote(self.target_height, "PREPARE")
                if own_prepare is not None:
                    self._send_vote(own_prepare, is_retry=True)
                self._schedule_timer("PREPARE", self.runtime.prepare_timeout_s)
            else:
                self.state = ConsensusState.STALLED
                self._emit_state_transition(
                    ConsensusState.STALLED,
                    height=self.target_height,
                    block_hash=self.locked_block_hash,
                    reason="PREPARE_RETRIES_EXHAUSTED",
                )
                self._schedule_timer("STALLED_PROBE", self._next_stalled_probe_delay_s())
            return

        if token.kind == "COMMIT":
            if self.state != ConsensusState.COMMITTING or token.attempt != self.retry_count:
                return
            try:
                if self._progress_quorums() is not None:
                    return
            except ConsensusError:
                pass
            if self.state != ConsensusState.COMMITTING:
                return
            if self.retry_count < self.runtime.max_fast_retries:
                self.retry_count += 1
                own_commit = self.storage.get_own_signed_vote(self.target_height, "COMMIT")
                if own_commit is not None:
                    self._send_vote(own_commit, is_retry=True)
                self._schedule_timer("COMMIT", self.runtime.commit_timeout_s)
            else:
                self.state = ConsensusState.STALLED
                self._emit_state_transition(
                    ConsensusState.STALLED,
                    height=self.target_height,
                    block_hash=self.locked_block_hash,
                    reason="COMMIT_RETRIES_EXHAUSTED",
                )
                self._schedule_timer("STALLED_PROBE", self._next_stalled_probe_delay_s())
            return

        if token.kind == "STALLED_PROBE" and self.state == ConsensusState.STALLED:
            try:
                if self._progress_quorums() is not None:
                    return
            except ConsensusError:
                pass
            if self.state != ConsensusState.STALLED:
                return
            # Dual-vote retransmission: emit both saved PREPARE and COMMIT so lagging peers recover.
            own_prepare = self.storage.get_own_signed_vote(self.target_height, "PREPARE")
            if own_prepare is not None:
                self._send_vote(own_prepare, is_retry=True)
            own_commit = self.storage.get_own_signed_vote(self.target_height, "COMMIT")
            if own_commit is not None:
                self._send_vote(own_commit, is_retry=True)
            if self.active_proposal is None:
                self._send_request_proposal(self.target_height)
            self._schedule_timer("STALLED_PROBE", self._next_stalled_probe_delay_s())

    def get_phase(self) -> Phase | None:
        if self.state in (
            ConsensusState.WAIT_PROPOSAL,
            ConsensusState.VALIDATING_PROPOSAL,
            ConsensusState.LEADER_UNAVAILABLE,
        ):
            return "PROPOSE"
        if self.state == ConsensusState.PREPARING:
            return "PREPARE"
        if self.state in (
            ConsensusState.PREPARED,
            ConsensusState.COMMITTING,
            ConsensusState.DECIDED,
        ):
            return "COMMIT"
        if self.state == ConsensusState.STALLED:
            return "COMMIT" if self.own_commit_vote is not None else "PREPARE"
        return None

    def get_events(self) -> list[VoteEventRecord]:
        return list(self._events)

    def set_trace_callback(self, on_trace: Callable[[ConsensusTraceEvent], None] | None) -> None:
        self._on_trace = on_trace

    def get_message_counts(self) -> dict[str, int]:
        """Return cumulative engine-level message counts across heights for reconciliation."""
        return dict(self._message_counts)

    def enter_safety_halt(
        self,
        reason: str = "SAFETY_HALT",
        *,
        height: int | None = None,
        block_hash: str | None = None,
    ) -> None:
        """Transition into SAFETY_HALT once and emit a structured STATE trace event."""
        if self.state == ConsensusState.SAFETY_HALT:
            return
        self.state = ConsensusState.SAFETY_HALT
        self._emit_state_transition(
            ConsensusState.SAFETY_HALT,
            height=height,
            block_hash=block_hash,
            reason=reason,
        )

    def enter_syncing(self, *, reason: str | None = None) -> ConsensusState:
        """Enter SYNCING unless already halted; return the prior ConsensusState."""
        prior = self.state
        if prior == ConsensusState.SAFETY_HALT:
            return ConsensusState.SAFETY_HALT
        if prior != ConsensusState.SYNCING:
            self.state = ConsensusState.SYNCING
            self._emit_state_transition(
                ConsensusState.SYNCING,
                height=self.target_height,
                block_hash=self.locked_block_hash,
                reason=reason,
            )
        return prior

    def rearm_active_timer(self) -> bool:
        """Schedule the liveness timer corresponding to the active ConsensusState."""
        if self.state in (ConsensusState.WAIT_PROPOSAL, ConsensusState.LEADER_UNAVAILABLE):
            self._schedule_timer("PROPOSAL", self.runtime.proposal_timeout_s)
            return True
        if self.state == ConsensusState.PREPARING:
            self._schedule_timer("PREPARE", self.runtime.prepare_timeout_s)
            return True
        if self.state == ConsensusState.COMMITTING:
            self._schedule_timer("COMMIT", self.runtime.commit_timeout_s)
            return True
        if self.state == ConsensusState.STALLED:
            self._schedule_timer("STALLED_PROBE", self._next_stalled_probe_delay_s())
            return True
        return False

    def exit_syncing(
        self,
        target_state: ConsensusState,
        *,
        reason: str | None = None,
        rearm_timer: bool = False,
    ) -> None:
        """Exit SYNCING to target_state without ever overriding SAFETY_HALT."""
        if self.state == ConsensusState.SAFETY_HALT:
            return
        if target_state == ConsensusState.SAFETY_HALT:
            self.enter_safety_halt(reason or "SAFETY_HALT")
            return
        changed = self.state != target_state
        self.state = target_state
        if changed:
            self._emit_state_transition(
                target_state,
                height=self.target_height,
                block_hash=self.locked_block_hash,
                reason=reason,
            )
        if rearm_timer:
            self.rearm_active_timer()

    def get_proposal_equivocations(self) -> dict[int, ProposalEquivocationEvidence]:
        return dict(self.proposal_equivocations)

    def _record_proposal_conflict(self, height: int, incoming: dict[str, Any]) -> None:
        if height in self.proposal_equivocations:
            return
        existing = self.active_proposal or self.storage.get_proposal(height)
        if existing is None or existing["block_hash"] == incoming["block_hash"]:
            return
        ordered = sorted(
            (copy.deepcopy(dict(existing)), copy.deepcopy(dict(incoming))),
            key=lambda item: (item["block_hash"], item["signature"]),
        )
        self.proposal_equivocations[height] = ProposalEquivocationEvidence(
            height=height,
            view=VIEW_FIXED,
            leader_id=str(incoming["sender_id"]),
            proposal_a=ordered[0],
            proposal_b=ordered[1],
        )

    def _init_vote_sets(self, block_hash: str) -> None:
        self.prepare_votes = VoteSet(
            context=self.context,
            height=self.target_height,
            phase="PREPARE",
            expected_block_hash=block_hash,
        )
        self.commit_votes = VoteSet(
            context=self.context,
            height=self.target_height,
            phase="COMMIT",
            expected_block_hash=block_hash,
        )

    def _advance_to_next_height(self) -> None:
        snap = self.storage.load_snapshot()
        self.committed_height = snap.committed_height
        self.target_height = snap.target_height
        self.tip_hash = snap.tip_hash
        self.locked_block_hash = None
        self.active_proposal = None
        self.own_prepare_vote = None
        self.prepared_certificate = None
        self.own_commit_vote = None
        self.prepare_votes = None
        self.commit_votes = None
        self.early_buffer.clear()
        self._validated_execution = None
        self.retry_count = 0
        self._events.clear()
        self.state = ConsensusState.WAIT_PROPOSAL
        self._schedule_timer("PROPOSAL", self.runtime.proposal_timeout_s)

    def _next_stalled_probe_delay_s(self) -> float:
        jitter = self.runtime.stalled_probe_jitter_s
        offset = self._probe_jitter_fn(jitter) if jitter > 0 else 0.0
        return max(0.001, self.runtime.stalled_probe_interval_s + offset)

    def _schedule_timer(self, kind: str, delay_s: float) -> None:
        self._timer_generation += 1
        token = TimerToken(
            height=self.target_height,
            view=VIEW_FIXED,
            kind=kind,  # type: ignore[arg-type]
            phase=self.get_phase(),
            attempt=self.retry_count,
            generation=self._timer_generation,
        )
        self.transport.schedule_timer(delay_s, token)

    def _record_event(
        self,
        *,
        peer_id: str | None,
        sender_id: str | None,
        phase: VotePhase,
        block_hash: str | None,
        outcome: VoteEventOutcome,
        reason: str | None,
    ) -> None:
        self._event_seq += 1
        event = VoteEventRecord(
            seq=self._event_seq,
            observed_at_ms=self.clock.now_ms(),
            peer_id=peer_id,
            sender_id=sender_id,
            phase=phase,
            block_hash=block_hash,
            outcome=outcome,
            reason=reason,
        )
        self._events.append(event)
        if len(self._events) > self.runtime.max_events:
            self._events = self._events[-self.runtime.max_events :]

    def _emit_trace(
        self,
        *,
        kind: TraceKind,
        direction: TraceDirection,
        height: int,
        peer_id: str | None = None,
        sender_id: str | None = None,
        block_hash: str | None = None,
        is_retry: bool = False,
        outcome: str | None = None,
        state: str | None = None,
        reason: str | None = None,
    ) -> None:
        if direction == "OUT":
            key = f"out_{kind.lower()}"
            if key in self._message_counts:
                self._message_counts[key] += 1
            if is_retry:
                retry_key = f"out_retry_{kind.lower()}"
                if retry_key in self._message_counts:
                    self._message_counts[retry_key] += 1
        elif direction == "IN":
            key = f"in_{kind.lower()}"
            if key in self._message_counts:
                self._message_counts[key] += 1

        self._trace_seq += 1
        event = ConsensusTraceEvent(
            seq=self._trace_seq,
            monotonic_s=self.clock.monotonic_s(),
            observed_at_ms=self.clock.now_ms(),
            node_id=self.node_id,
            height=height,
            kind=kind,
            direction=direction,
            peer_id=peer_id,
            sender_id=sender_id,
            block_hash=block_hash,
            is_retry=is_retry,
            outcome=outcome,
            state=state,
            reason=reason,
        )
        logger.info(
            "consensus_trace %s",
            json.dumps(event.to_dict(), sort_keys=True, separators=(",", ":")),
        )
        if self._on_trace is not None:
            try:
                self._on_trace(event)
            except Exception as exc:
                logger.warning(
                    "Consensus trace callback failed node=%s seq=%s kind=%s err=%s",
                    self.node_id,
                    event.seq,
                    event.kind,
                    exc,
                )

    def _emit_state_transition(
        self,
        new_state: ConsensusState,
        *,
        height: int | None = None,
        block_hash: str | None = None,
        reason: str | None = None,
    ) -> None:
        self._emit_trace(
            kind="STATE",
            direction="INTERNAL",
            height=self.target_height if height is None else height,
            block_hash=block_hash,
            state=new_state.value,
            reason=reason,
        )

    def _send_proposal(self, proposal: dict[str, Any], *, is_retry: bool = False) -> None:
        self.transport.broadcast_proposal(proposal, is_retry=is_retry)
        self._emit_trace(
            kind="PROPOSE",
            direction="OUT",
            height=int(proposal["height"]),
            sender_id=str(proposal["sender_id"]),
            block_hash=str(proposal["block_hash"]),
            is_retry=is_retry,
        )

    def _send_vote(self, vote: dict[str, Any], *, is_retry: bool = False) -> None:
        self.transport.broadcast_vote(vote, is_retry=is_retry)
        self._emit_trace(
            kind=str(vote["phase"]),  # type: ignore[arg-type]
            direction="OUT",
            height=int(vote["height"]),
            sender_id=str(vote["sender_id"]),
            block_hash=str(vote["block_hash"]),
            is_retry=is_retry,
        )

    def _send_finalized(self, finalized: dict[str, Any]) -> None:
        self.transport.broadcast_finalized(finalized)
        prop = finalized["proposal"]
        self._emit_trace(
            kind="FINALIZED",
            direction="OUT",
            height=int(prop["height"]),
            sender_id=str(prop["sender_id"]),
            block_hash=str(prop["block_hash"]),
        )

    def _send_request_proposal(self, height: int) -> None:
        self.transport.request_proposal(height)
        self._emit_trace(
            kind="REQ_PROPOSAL",
            direction="OUT",
            height=height,
            peer_id=self.context.leader_id,
            sender_id=self.node_id,
        )
