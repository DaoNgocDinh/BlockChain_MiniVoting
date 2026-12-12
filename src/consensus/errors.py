"""Stable consensus error codes aligned with docs/api-contract.md."""

from __future__ import annotations


class ConsensusError(Exception):
    """Consensus boundary or protocol validation error with a stable API error code."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status_code = status_code or _DEFAULT_HTTP_STATUS.get(code, 422)


_DEFAULT_HTTP_STATUS: dict[str, int] = {
    "CONTEXT_MISMATCH": 409,
    "HEIGHT_AHEAD": 409,
    "PROPOSAL_CONFLICT": 409,
    "VOTE_CONFLICT": 409,
    "INVALID_REQUEST": 422,
    "INVALID_SIGNATURE": 422,
    "INVALID_BLOCK": 422,
    "INVALID_CERTIFICATE": 422,
    "UNAUTHORIZED_VALIDATOR": 422,
    "EARLY_BUFFER_FULL": 429,
    "NODE_HALTED": 503,
    "STORAGE_BUSY": 503,
}
