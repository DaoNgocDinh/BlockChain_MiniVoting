"""In-memory ConsensusStoragePort implementation for W2 simulation and unit tests.

Enforces the exact atomic persistence and durable-lock invariants specified in
docs/module-interfaces.md §3 so simulation tests catch lock/conflict bugs before
SQLite integration in W3.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from src.consensus._wire import VIEW_FIXED, canonical_bytes, sha256_hex
from src.consensus.errors import ConsensusError
from src.consensus.types import (
    ConsensusChainContext,
    ConsensusRecoveryState,
    LedgerSnapshotView,
    VotePhase,
)


class InMemoryConsensusStorage:
    """In-memory durable storage simulator preserving locks, own votes, and evidence."""

    def __init__(
        self, context: ConsensusChainContext, initial_snapshot: LedgerSnapshotView | None = None
    ) -> None:
        self.context = context
        if initial_snapshot is not None:
            self.snapshot = initial_snapshot
        else:
            genesis_accounts = tuple(
                MappingProxyType(dict(acc)) for acc in context.genesis.get("accounts", ())
            )
            genesis_state_hash = sha256_hex(
                canonical_bytes([dict(acc) for acc in genesis_accounts])
            )
            self.snapshot = LedgerSnapshotView(
                committed_height=0,
                tip_hash=context.genesis_hash,
                state_hash=genesis_state_hash,
                accounts=genesis_accounts,
            )
        self.leader_proposals: dict[int, dict[str, Any]] = {}
        self.pending_proposals: dict[int, dict[str, Any]] = {}
        self.locks: dict[int, str] = {}
        self.own_votes: dict[tuple[int, VotePhase], dict[str, Any]] = {}
        self.prepared_certs: dict[int, dict[str, Any]] = {}
        self.finalized_blocks: dict[int, dict[str, Any]] = {}
        self.equivocations: dict[
            tuple[int, int, VotePhase, str], tuple[dict[str, Any], dict[str, Any]]
        ] = {}

    def load_snapshot(self) -> LedgerSnapshotView:
        return self.snapshot

    def load_recovery_state(self) -> ConsensusRecoveryState:
        target = self.snapshot.target_height
        pending = self.pending_proposals.get(target) or self.leader_proposals.get(target)
        return ConsensusRecoveryState(
            snapshot=self.snapshot,
            pending_proposal=copy.deepcopy(pending),
            locked_block_hash=self.locks.get(target),
            own_prepare_vote=copy.deepcopy(self.own_votes.get((target, "PREPARE"))),
            prepared_certificate=copy.deepcopy(self.prepared_certs.get(target)),
            own_commit_vote=copy.deepcopy(self.own_votes.get((target, "COMMIT"))),
        )

    def get_proposal(self, height: int) -> dict[str, Any] | None:
        if height in self.finalized_blocks:
            return copy.deepcopy(self.finalized_blocks[height]["proposal"])
        if height in self.pending_proposals:
            return copy.deepcopy(self.pending_proposals[height])
        if height in self.leader_proposals:
            return copy.deepcopy(self.leader_proposals[height])
        return None

    def get_own_signed_vote(self, height: int, phase: VotePhase) -> dict[str, Any] | None:
        vote = self.own_votes.get((height, phase))
        return copy.deepcopy(vote) if vote is not None else None

    def get_finalized(self, height: int) -> dict[str, Any] | None:
        finalized = self.finalized_blocks.get(height)
        return copy.deepcopy(finalized) if finalized is not None else None

    def persist_leader_proposal(
        self, proposal: Mapping[str, Any], base: LedgerSnapshotView
    ) -> dict[str, Any]:
        if base.committed_height != self.snapshot.committed_height:
            raise ConsensusError(
                "CONTEXT_MISMATCH", "Stale snapshot while persisting leader proposal"
            )
        height = proposal["height"]
        if height != self.snapshot.target_height:
            raise ConsensusError("CONTEXT_MISMATCH", "Leader proposal height != target_height")
        existing = self.leader_proposals.get(height)
        if existing is not None:
            if existing["block_hash"] == proposal["block_hash"]:
                return copy.deepcopy(existing)
            raise ConsensusError(
                "PROPOSAL_CONFLICT", f"Conflicting leader proposal at height {height}"
            )
        stored = copy.deepcopy(dict(proposal))
        self.leader_proposals[height] = stored
        return copy.deepcopy(stored)

    def persist_prepare(
        self,
        proposal: Mapping[str, Any],
        own_vote: Mapping[str, Any],
        base: LedgerSnapshotView,
    ) -> dict[str, Any]:
        if base.committed_height != self.snapshot.committed_height:
            raise ConsensusError("CONTEXT_MISMATCH", "Stale snapshot during persist_prepare")
        height = proposal["height"]
        if height != self.snapshot.target_height or own_vote["height"] != height:
            raise ConsensusError("CONTEXT_MISMATCH", "Proposal/vote height != target_height")
        block_hash = proposal["block_hash"]
        if own_vote["block_hash"] != block_hash or own_vote["phase"] != "PREPARE":
            raise ConsensusError("CONTEXT_MISMATCH", "Own PREPARE does not match proposal")

        existing_lock = self.locks.get(height)
        if existing_lock is not None and existing_lock != block_hash:
            raise ConsensusError(
                "PROPOSAL_CONFLICT",
                f"Height {height} already locked to {existing_lock}, cannot lock {block_hash}",
            )

        existing_vote = self.own_votes.get((height, "PREPARE"))
        if existing_vote is not None:
            if existing_vote["block_hash"] == block_hash:
                return copy.deepcopy(existing_vote)
            raise ConsensusError(
                "VOTE_CONFLICT", f"Own PREPARE already signed for different hash at height {height}"
            )

        self.pending_proposals[height] = copy.deepcopy(dict(proposal))
        self.locks[height] = block_hash
        stored_vote = copy.deepcopy(dict(own_vote))
        self.own_votes[(height, "PREPARE")] = stored_vote
        return copy.deepcopy(stored_vote)

    def persist_commit(
        self,
        prepared: Mapping[str, Any],
        own_vote: Mapping[str, Any],
        base: LedgerSnapshotView,
    ) -> dict[str, Any]:
        if base.committed_height != self.snapshot.committed_height:
            raise ConsensusError("CONTEXT_MISMATCH", "Stale snapshot during persist_commit")
        height = own_vote["height"]
        block_hash = own_vote["block_hash"]
        if own_vote["phase"] != "COMMIT" or prepared["height"] != height:
            raise ConsensusError("CONTEXT_MISMATCH", "Own COMMIT context mismatch")
        if self.locks.get(height) != block_hash:
            raise ConsensusError("PROPOSAL_CONFLICT", "Cannot persist COMMIT without matching lock")
        own_prepare = self.own_votes.get((height, "PREPARE"))
        if own_prepare is None or own_prepare["block_hash"] != block_hash:
            raise ConsensusError("PROPOSAL_CONFLICT", "Cannot persist COMMIT without own PREPARE")

        existing_commit = self.own_votes.get((height, "COMMIT"))
        if existing_commit is not None:
            if existing_commit["block_hash"] == block_hash:
                return copy.deepcopy(existing_commit)
            raise ConsensusError(
                "VOTE_CONFLICT", f"Own COMMIT already signed for different hash at height {height}"
            )

        self.prepared_certs[height] = copy.deepcopy(dict(prepared))
        stored_commit = copy.deepcopy(dict(own_vote))
        self.own_votes[(height, "COMMIT")] = stored_commit
        return copy.deepcopy(stored_commit)

    def save_equivocation_evidence(
        self, vote_a: Mapping[str, Any], vote_b: Mapping[str, Any]
    ) -> None:
        ordered = sorted(
            (dict(vote_a), dict(vote_b)),
            key=lambda item: (item["block_hash"], item["signature"]),
        )
        key = (
            int(ordered[0]["height"]),
            VIEW_FIXED,
            ordered[0]["phase"],
            str(ordered[0]["sender_id"]),
        )
        if key not in self.equivocations:
            self.equivocations[key] = (copy.deepcopy(ordered[0]), copy.deepcopy(ordered[1]))

    def apply_committed_block(
        self,
        finalized: Mapping[str, Any],
        base: LedgerSnapshotView,
        execution_result: Any = None,
    ) -> str:
        proposal = finalized["proposal"]
        block = proposal["block"]
        height = block["header"]["height"]
        block_hash = block["block_hash"]

        if height <= self.snapshot.committed_height:
            existing = self.finalized_blocks.get(height)
            if existing is not None and existing["proposal"]["block_hash"] == block_hash:
                return "DUPLICATE"
            return "CONFLICTING_FINALIZED"

        if (
            base.committed_height != self.snapshot.committed_height
            or base.tip_hash != self.snapshot.tip_hash
            or height != self.snapshot.target_height
        ):
            return "STALE_SNAPSHOT"

        new_state_hash = (
            getattr(execution_result, "state_hash", None) or block["header"]["state_hash"]
        )
        raw_accounts = getattr(execution_result, "accounts", None)
        next_accounts = (
            tuple(MappingProxyType(dict(acc)) for acc in raw_accounts)
            if raw_accounts is not None
            else self.snapshot.accounts
        )
        self.finalized_blocks[height] = copy.deepcopy(dict(finalized))
        self.locks.pop(height, None)
        self.pending_proposals.pop(height, None)
        self.leader_proposals.pop(height, None)
        self.snapshot = LedgerSnapshotView(
            committed_height=height,
            tip_hash=block_hash,
            state_hash=new_state_hash,
            accounts=next_accounts,
        )
        return "APPLIED"
