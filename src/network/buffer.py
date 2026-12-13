"""Bounded early-vote buffer enforcing MiniVoting v1 memory and height guards (T15, T30).

Rules (docs/api-contract.md §3 & docs/module-interfaces.md §4):
- Maximum 50 distinct votes buffered for the current target_height.
- Future heights (vote.height > target_height) are NEVER buffered -> HEIGHT_AHEAD (409).
- Old heights (vote.height < target_height) are ignored -> ignored-stale (200).
- Exact duplicate (height, view, phase, sender_id, block_hash) -> duplicate (200),
  consuming no extra slot.
- At most 2 distinct block_hash values retained per (sender_id, phase) so a single
  Byzantine sender can yield equivocation evidence without exhausting buffer space.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Literal

from src.api.schemas import MAX_BUFFERED_EARLY_VOTES, Vote, VotePhase

BufferOutcome = Literal["buffered", "duplicate", "ignored-stale"]


class EarlyVoteBufferError(Exception):
    """Base error for early-vote buffer rejection with v1 API error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FutureHeightRejectedError(EarlyVoteBufferError):
    """Vote targets a future height (> target_height); never buffered."""

    def __init__(self, height: int, target_height: int) -> None:
        super().__init__(
            "HEIGHT_AHEAD",
            f"Vote height {height} is ahead of target_height {target_height}; not buffered.",
        )
        self.height = height
        self.target_height = target_height


class EarlyBufferFullError(EarlyVoteBufferError):
    """Early-vote buffer reached its v1 capacity limit (maps to HTTP 429)."""

    def __init__(self, message: str) -> None:
        super().__init__("EARLY_BUFFER_FULL", message)


class BoundedEarlyVoteBuffer:
    """In-memory bounded buffer for out-of-order votes at target_height."""

    def __init__(
        self,
        *,
        max_size: int = MAX_BUFFERED_EARLY_VOTES,
        max_hashes_per_sender_phase: int = 2,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        if max_hashes_per_sender_phase < 1:
            raise ValueError("max_hashes_per_sender_phase must be >= 1")
        self.max_size = max_size
        self.max_hashes_per_sender_phase = max_hashes_per_sender_phase
        self._entries: OrderedDict[tuple[int, int, str, str, str], Vote] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, vote: Vote, *, target_height: int) -> BufferOutcome:
        """Add an out-of-order vote if height == target_height and capacity permits."""
        if vote.height < target_height:
            return "ignored-stale"
        if vote.height > target_height:
            raise FutureHeightRejectedError(vote.height, target_height)

        key = (vote.height, vote.view, vote.phase, vote.sender_id, vote.block_hash)
        if key in self._entries:
            return "duplicate"

        sender_phase_hashes = {
            stored.block_hash
            for stored in self._entries.values()
            if stored.height == vote.height
            and stored.view == vote.view
            and stored.phase == vote.phase
            and stored.sender_id == vote.sender_id
        }
        if len(sender_phase_hashes) >= self.max_hashes_per_sender_phase:
            raise EarlyBufferFullError(
                f"Sender '{vote.sender_id}' exceeded max {self.max_hashes_per_sender_phase} "
                f"distinct hashes buffered for phase {vote.phase} at height {vote.height}."
            )

        if len(self._entries) >= self.max_size:
            raise EarlyBufferFullError(
                f"Early vote buffer full ({self.max_size} entries) at height {target_height}."
            )

        self._entries[key] = vote
        return "buffered"

    def drain(self, height: int, phase: VotePhase) -> list[Vote]:
        """Remove and return all buffered votes for (height, phase) in arrival order."""
        matched_keys = [
            key
            for key, vote in self._entries.items()
            if vote.height == height and vote.phase == phase
        ]
        return [self._entries.pop(key) for key in matched_keys]

    def advance_to(self, new_target_height: int) -> int:
        """Drop all buffered votes with height < new_target_height."""
        stale_keys = [key for key, vote in self._entries.items() if vote.height < new_target_height]
        for key in stale_keys:
            self._entries.pop(key)
        return len(stale_keys)

    def clear(self) -> None:
        self._entries.clear()
