"""Storage-layer error hierarchy with stable MiniVoting v1 codes."""

from __future__ import annotations


class StorageError(Exception):
    """Base error for persistent SQLite storage operations."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class StorageUnavailableError(StorageError):
    """Unrecoverable SQLite I/O, corruption, or PRAGMA durability verification failure."""

    def __init__(self, message: str, *, code: str = "NODE_HALTED") -> None:
        super().__init__(code, message)


class StorageBusyError(StorageError):
    """Database lock acquisition exceeded busy deadline (maps to HTTP 503 STORAGE_BUSY)."""

    def __init__(self, message: str = "SQLite database is busy; retry with backoff.") -> None:
        super().__init__("STORAGE_BUSY", message)


class StorageConflictError(StorageError):
    """Constraint or consensus state conflict (lock/vote/proposal/genesis/duplicate tx)."""


class StorageNotFoundError(StorageError):
    """Requested block, proposal, or metadata entry does not exist in local storage."""
