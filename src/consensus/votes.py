"""Vote collection, order-independent equivocation tracking, and bounded early buffer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from src.consensus._wire import VIEW_FIXED, VOTE_PHASES
from src.consensus.errors import ConsensusError
from src.consensus.types import ConsensusChainContext, EquivocationEvidence, VotePhase
from src.consensus.verification import build_certificate, verify_vote

VoteAddOutcome = Literal["valid", "duplicate", "other_hash", "equivocation"]


@dataclass(frozen=True)
class VoteAddResult:
    """Result of inserting a verified vote into VoteSet."""

    outcome: VoteAddOutcome
    vote: dict[str, Any]
    evidence: EquivocationEvidence | None = None
    is_new_equivocation: bool = False


class VoteSet:
    """Per-(height, phase) vote collector bound to an expected block_hash.

    Separates `seen_votes` (first verified vote per validator, used for
    order-independent equivocation detection) from `quorum_votes` (verified
    non-equivocating votes matching `expected_block_hash`).
    """

    def __init__(
        self,
        *,
        context: ConsensusChainContext,
        height: int,
        phase: VotePhase,
        expected_block_hash: str,
    ) -> None:
        if phase not in VOTE_PHASES:
            raise ConsensusError("CONTEXT_MISMATCH", "VoteSet phase must be PREPARE/COMMIT")
        self.context = context
        self.height = height
        self.phase = phase
        self.expected_block_hash = expected_block_hash
        self.seen_votes: dict[str, dict[str, Any]] = {}
        self.quorum_votes: dict[str, dict[str, Any]] = {}
        self.equivocation_evidence: dict[str, EquivocationEvidence] = {}

    def add_vote(self, raw_vote: Mapping[str, Any], *, verify: bool = True) -> VoteAddResult:
        """Verify (unless pre-verified) and record a vote, enforcing unique-sender quorum."""
        vote = (
            verify_vote(
                raw_vote,
                self.context,
                expected_height=self.height,
                expected_phase=self.phase,
            )
            if verify
            else dict(raw_vote)
        )
        sender_id = vote["sender_id"]

        if sender_id in self.seen_votes:
            first_vote = self.seen_votes[sender_id]
            if vote["block_hash"] == first_vote["block_hash"]:
                if sender_id in self.equivocation_evidence:
                    return VoteAddResult(
                        outcome="equivocation",
                        vote=vote,
                        evidence=self.equivocation_evidence[sender_id],
                        is_new_equivocation=False,
                    )
                return VoteAddResult(outcome="duplicate", vote=vote)

            # Equivocation detected regardless of A->B or B->A arrival order.
            self.quorum_votes.pop(sender_id, None)
            if sender_id in self.equivocation_evidence:
                return VoteAddResult(
                    outcome="equivocation",
                    vote=vote,
                    evidence=self.equivocation_evidence[sender_id],
                    is_new_equivocation=False,
                )

            ordered = sorted(
                (first_vote, vote),
                key=lambda item: (item["block_hash"], item["signature"]),
            )
            evidence = EquivocationEvidence(
                height=self.height,
                view=VIEW_FIXED,
                phase=self.phase,
                sender_id=sender_id,
                vote_a=ordered[0],
                vote_b=ordered[1],
            )
            self.equivocation_evidence[sender_id] = evidence
            return VoteAddResult(
                outcome="equivocation",
                vote=vote,
                evidence=evidence,
                is_new_equivocation=True,
            )

        self.seen_votes[sender_id] = vote
        if vote["block_hash"] == self.expected_block_hash:
            self.quorum_votes[sender_id] = vote
            return VoteAddResult(outcome="valid", vote=vote)
        return VoteAddResult(outcome="other_hash", vote=vote)

    @property
    def count(self) -> int:
        return len(self.quorum_votes)

    def has_quorum(self) -> bool:
        return len(self.quorum_votes) >= self.context.quorum

    def voter_ids(self) -> list[str]:
        return sorted(self.quorum_votes.keys())

    def build_certificate(self) -> dict[str, Any]:
        return build_certificate(
            list(self.quorum_votes.values()),
            self.context,
            height=self.height,
            phase=self.phase,
            block_hash=self.expected_block_hash,
        )


class EarlyVoteBuffer:
    """Bounded buffer for verified out-of-order votes at `target_height`.

    Enforces:
    - Total capacity cap (`max_total = 50`).
    - Deduplication by `(phase, sender_id, block_hash)`.
    - Maximum 2 distinct hashes per `(phase, sender_id)` to retain equivocation evidence.
    """

    def __init__(self, *, max_total: int = 50, max_hashes_per_sender_phase: int = 2) -> None:
        self.max_total = max_total
        self.max_hashes_per_sender_phase = max_hashes_per_sender_phase
        self._entries: dict[tuple[str, str, str], dict[str, Any]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, vote: Mapping[str, Any]) -> Literal["buffered", "duplicate"]:
        key = (str(vote["phase"]), str(vote["sender_id"]), str(vote["block_hash"]))
        if key in self._entries:
            return "duplicate"

        same_sender_phase = [
            existing
            for (phase, sender, _h), existing in self._entries.items()
            if phase == key[0] and sender == key[1]
        ]
        if len(same_sender_phase) >= self.max_hashes_per_sender_phase:
            raise ConsensusError(
                "EARLY_BUFFER_FULL",
                f"early buffer hash limit reached for {key[1]} in {key[0]}",
                status_code=429,
            )

        if len(self._entries) >= self.max_total:
            raise ConsensusError(
                "EARLY_BUFFER_FULL",
                f"early vote buffer capacity ({self.max_total}) exceeded",
                status_code=429,
            )

        self._entries[key] = dict(vote)
        return "buffered"

    def drain_phase(self, phase: VotePhase) -> list[dict[str, Any]]:
        """Remove and return all buffered votes for `phase` in insertion order."""
        drained: list[dict[str, Any]] = []
        remaining: dict[tuple[str, str, str], dict[str, Any]] = {}
        for key, vote in self._entries.items():
            if key[0] == phase:
                drained.append(vote)
            else:
                remaining[key] = vote
        self._entries = remaining
        return drained

    def clear(self) -> None:
        self._entries.clear()
