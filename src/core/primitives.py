"""Primitive wire types of MiniVoting v1 (docs/wire-models.md section 1).

Every checker raises ValidationError with a stable code so API/consensus layers
can map failures without parsing messages.
"""

import re
from collections.abc import Iterable, Mapping
from typing import Any

PROTOCOL_VERSION = 1
MAX_UINT = 2**53 - 1
NODE_IDS = ("node1", "node2", "node3", "node4")
ZERO_HASH = "0" * 64
VIEW = 0

_CHAIN_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_HEX128_RE = re.compile(r"[0-9a-f]{128}")


class ValidationError(ValueError):
    """Schema or business-rule violation with a stable machine-readable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def check_uint(value: Any, field: str, *, minimum: int = 0) -> int:
    # bool is a subclass of int in Python, so it must be rejected explicitly.
    if type(value) is not int:
        raise ValidationError("INVALID_INTEGER", f"{field} must be an integer")
    if value < minimum or value > MAX_UINT:
        raise ValidationError("INTEGER_OUT_OF_RANGE", f"{field} must be in [{minimum}, 2^53-1]")
    return value


def check_positive_uint(value: Any, field: str) -> int:
    return check_uint(value, field, minimum=1)


def check_version(value: Any, field: str = "protocol_version") -> int:
    if type(value) is not int or value != PROTOCOL_VERSION:
        raise ValidationError("UNSUPPORTED_VERSION", f"{field} must be {PROTOCOL_VERSION}")
    return value


def check_view(value: Any, field: str = "view") -> int:
    if type(value) is not int or value != VIEW:
        raise ValidationError("INVALID_VIEW", f"{field} must be {VIEW}")
    return value


def check_chain_id(value: Any, field: str = "chain_id") -> str:
    if not isinstance(value, str) or not _CHAIN_ID_RE.fullmatch(value):
        raise ValidationError("INVALID_CHAIN_ID", f"{field} has invalid format")
    return value


def check_node_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or value not in NODE_IDS:
        raise ValidationError("UNKNOWN_NODE", f"{field} must be one of {', '.join(NODE_IDS)}")
    return value


def check_hash32(value: Any, field: str) -> str:
    """Hash32, Address and PublicKey32 share the 64 lowercase hex format."""
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise ValidationError("INVALID_HEX", f"{field} must be 64 lowercase hex chars")
    return value


def check_signature64(value: Any, field: str = "signature") -> str:
    if not isinstance(value, str) or not _HEX128_RE.fullmatch(value):
        raise ValidationError("INVALID_HEX", f"{field} must be 128 lowercase hex chars")
    return value


def check_object(value: Any, field: str, expected_keys: Iterable[str]) -> Mapping[str, Any]:
    """Require a JSON object with exactly the expected keys (no extras, no missing)."""
    if not isinstance(value, Mapping):
        raise ValidationError("INVALID_SCHEMA", f"{field} must be an object")
    expected = set(expected_keys)
    actual = set(value.keys())
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(str(key) for key in actual - expected)
        raise ValidationError("INVALID_SCHEMA", f"{field} missing={missing} extra={extra}")
    return value


def check_list(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError("INVALID_SCHEMA", f"{field} must be an array")
    return value


# Fine-grained core codes -> HTTP error codes of docs/api-contract.md.
_API_CODES = {
    "INVALID_SIGNATURE": "INVALID_SIGNATURE",
    "NONCE_CONFLICT": "NONCE_CONFLICT",
    "INSUFFICIENT_FUNDS": "INSUFFICIENT_FUNDS",
    "PENDING_CONFLICT": "PENDING_CONFLICT",
    "MEMPOOL_FULL": "MEMPOOL_FULL",
    "BAD_PROPOSER": "UNAUTHORIZED_VALIDATOR",
    "WRONG_CHAIN": "CONTEXT_MISMATCH",
    "UNSUPPORTED_VERSION": "CONTEXT_MISMATCH",
}
_BLOCK_CODES = {
    "BAD_HEIGHT",
    "BAD_PREV_HASH",
    "BLOCK_HASH_MISMATCH",
    "BLOCK_TOO_LARGE",
    "DUPLICATE_TX",
    "EMPTY_BLOCK",
    "INVALID_BLOCK_SIZE",
    "STATE_HASH_MISMATCH",
    "SUPPLY_MISMATCH",
    "TX_LIST_HASH_MISMATCH",
}


def api_error_code(code: str, *, in_block: bool = False) -> str:
    """Map a ValidationError code to the stable API code used by TV3's routes."""
    if code in _API_CODES:
        return _API_CODES[code]
    if in_block or code in _BLOCK_CODES:
        return "INVALID_BLOCK"
    return "INVALID_TRANSACTION"
