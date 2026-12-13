"""Peer API ingress interface and W2 storage-backed peer boundary handler.

Enforces MiniVoting v1 peer wire rules (docs/api-contract.md §3):
- Route-to-phase matching (/peer/prepare requires PREPARE, /peer/commit requires COMMIT).
- chain_id matching -> 409 CONTEXT_MISMATCH.
- Future-height guard (height > target_height) -> 409 HEIGHT_AHEAD (never buffered).
- Stale height (height < target_height) -> 200 ignored-stale.
- Bounded early vote buffer (max 50 entries) -> 202 buffered / 429 EARLY_BUFFER_FULL.
- Duplicate vote/proposal/finalized -> 200 duplicate; conflict -> 409 conflict / 503 NODE_HALTED.
- Never commits unverified blocks or fabricates consensus signatures in W2.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from src.api.schemas import (
    FinalizedBlock,
    NodeId,
    PeerReceipt,
    Proposal,
    Vote,
    VotePhase,
)
from src.network.buffer import (
    BoundedEarlyVoteBuffer,
    EarlyBufferFullError,
    FutureHeightRejectedError,
)
from src.storage.errors import StorageConflictError
from src.storage.repository import NodeStorage


@dataclass(frozen=True)
class PeerIngressResponse:
    """HTTP status code and PeerReceipt returned by a peer ingress handler."""

    status_code: int
    receipt: PeerReceipt


class PeerIngressError(Exception):
    """Structured HTTP error raised by peer ingress boundary checks."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


class PeerIngressHandler(Protocol):
    """Protocol implemented by W2 storage-backed ingress and W3 full consensus engine."""

    def handle_propose(self, proposal: Proposal) -> PeerIngressResponse: ...

    def handle_vote(self, vote: Vote, *, expected_phase: VotePhase) -> PeerIngressResponse: ...

    def handle_finalized(self, finalized: FinalizedBlock) -> PeerIngressResponse: ...


class StorageBackedPeerIngress:
    """W2 peer ingress enforcing context, height, idempotency, and buffer bounds over SQLite.

    Full cryptographic signature verification and block re-execution are wired in W3
    when TV1 (src/core) and TV2 (src/consensus) are integrated.
    """

    def __init__(
        self,
        *,
        node_id: NodeId,
        leader_id: NodeId,
        storage: NodeStorage,
        early_buffer: BoundedEarlyVoteBuffer | None = None,
    ) -> None:
        self.node_id: NodeId = node_id
        self.leader_id: NodeId = leader_id
        self.storage = storage
        self.early_buffer = early_buffer or BoundedEarlyVoteBuffer()

    def handle_propose(self, proposal: Proposal) -> PeerIngressResponse:
        if (
            proposal.chain_id != self.storage.chain_id
            or proposal.block.header.chain_id != self.storage.chain_id
            or proposal.height != proposal.block.header.height
            or proposal.block_hash != proposal.block.block_hash
        ):
            raise PeerIngressError(
                409,
                "CONTEXT_MISMATCH",
                "Proposal envelope and attached block context fields do not match.",
            )
        if (
            proposal.sender_id != self.leader_id
            or proposal.block.header.proposer_id != self.leader_id
        ):
            raise PeerIngressError(
                422,
                "UNAUTHORIZED_VALIDATOR",
                f"Proposal sender/proposer must be fixed leader '{self.leader_id}'.",
            )

        snapshot = self.storage.load_snapshot()
        target_height = snapshot.target_height

        if proposal.height < target_height:
            return PeerIngressResponse(
                status_code=200,
                receipt=PeerReceipt(
                    node_id=self.node_id,
                    height=proposal.height,
                    outcome="ignored-stale",
                ),
            )
        if proposal.height > target_height:
            raise PeerIngressError(
                409,
                "HEIGHT_AHEAD",
                f"Proposal height {proposal.height} is ahead of target_height {target_height}.",
            )
        if proposal.block.header.prev_hash != snapshot.tip_hash:
            raise PeerIngressError(
                409,
                "CONTEXT_MISMATCH",
                "Proposal prev_hash does not match local committed tip_hash.",
            )

        existing = self.storage.get_proposal(proposal.height)
        if existing is not None:
            if existing.block_hash == proposal.block_hash:
                return PeerIngressResponse(
                    status_code=200,
                    receipt=PeerReceipt(
                        node_id=self.node_id,
                        height=proposal.height,
                        outcome="duplicate",
                    ),
                )
            raise PeerIngressError(
                409,
                "PROPOSAL_CONFLICT",
                f"Conflicting proposal already stored for height {proposal.height}.",
            )

        try:
            self.storage.persist_leader_proposal(proposal, snapshot)
        except StorageConflictError as exc:
            raise PeerIngressError(409, exc.code, exc.message) from exc

        return PeerIngressResponse(
            status_code=200,
            receipt=PeerReceipt(
                node_id=self.node_id,
                height=proposal.height,
                outcome="accepted",
            ),
        )

    def handle_vote(self, vote: Vote, *, expected_phase: VotePhase) -> PeerIngressResponse:
        if vote.chain_id != self.storage.chain_id or vote.phase != expected_phase:
            raise PeerIngressError(
                409,
                "CONTEXT_MISMATCH",
                f"Vote context mismatch (chain_id={vote.chain_id}, phase={vote.phase}, "
                f"expected_phase={expected_phase}).",
            )

        snapshot = self.storage.load_snapshot()
        target_height = snapshot.target_height

        if vote.height < target_height:
            return PeerIngressResponse(
                status_code=200,
                receipt=PeerReceipt(
                    node_id=self.node_id,
                    height=vote.height,
                    outcome="ignored-stale",
                ),
            )
        if vote.height > target_height:
            raise PeerIngressError(
                409,
                "HEIGHT_AHEAD",
                f"Vote height {vote.height} is ahead of target_height {target_height}.",
            )

        # If proposal for target_height has not arrived yet, buffer with strict v1 bounds (T15/T30).
        existing_proposal = self.storage.get_proposal(target_height)
        if existing_proposal is None:
            try:
                outcome = self.early_buffer.add(vote, target_height=target_height)
            except FutureHeightRejectedError as exc:
                raise PeerIngressError(409, exc.code, exc.message) from exc
            except EarlyBufferFullError as exc:
                raise PeerIngressError(429, exc.code, exc.message, retry_after_s=2) from exc

            http_code = 202 if outcome == "buffered" else 200
            return PeerIngressResponse(
                status_code=http_code,
                receipt=PeerReceipt(
                    node_id=self.node_id,
                    height=vote.height,
                    outcome=outcome,
                ),
            )

        is_new, conflicting = self.storage.save_received_vote(vote)
        if conflicting is not None:
            self.storage.save_equivocation_evidence(conflicting, vote)
            raise PeerIngressError(
                409,
                "VOTE_CONFLICT",
                f"Equivocation detected for {vote.sender_id} at height {vote.height} "
                f"phase {vote.phase}.",
            )

        return PeerIngressResponse(
            status_code=200,
            receipt=PeerReceipt(
                node_id=self.node_id,
                height=vote.height,
                outcome="accepted" if is_new else "duplicate",
            ),
        )

    def handle_finalized(self, finalized: FinalizedBlock) -> PeerIngressResponse:
        proposal = finalized.proposal
        cert = finalized.certificate
        if (
            proposal.chain_id != self.storage.chain_id
            or cert.chain_id != self.storage.chain_id
            or proposal.block.header.chain_id != self.storage.chain_id
            or proposal.height != cert.height
            or proposal.block_hash != cert.block_hash
            or proposal.block_hash != proposal.block.block_hash
        ):
            raise PeerIngressError(
                409,
                "CONTEXT_MISMATCH",
                "FinalizedBlock proposal, block, and certificate context fields do not match.",
            )

        snapshot = self.storage.load_snapshot()
        height = proposal.height

        if height <= snapshot.committed_height:
            existing = self.storage.get_finalized(height)
            if existing is not None and existing.proposal.block_hash == proposal.block_hash:
                return PeerIngressResponse(
                    status_code=200,
                    receipt=PeerReceipt(
                        node_id=self.node_id,
                        height=height,
                        outcome="duplicate",
                    ),
                )
            raise PeerIngressError(
                503,
                "NODE_HALTED",
                f"Conflicting finalized block received for already-committed height {height}.",
            )

        if height > snapshot.target_height:
            return PeerIngressResponse(
                status_code=202,
                receipt=PeerReceipt(
                    node_id=self.node_id,
                    height=height,
                    outcome="sync-required",
                ),
            )

        # height == target_height: full cryptographic certificate + execution verification
        # is integrated in W3; do not commit unverified blocks in W2.
        raise PeerIngressError(
            503,
            "CONSENSUS_NOT_READY",
            "Finalized block verification and commit pipeline is wired in W3.",
        )
