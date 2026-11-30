"""Strict JSON parsing, canonical bytes, hashing and signing domains (wire-models 5-6)."""

import hashlib
import json
from typing import Any

from src.core.primitives import ValidationError

SIGNING_DOMAINS = ("TX", "PROPOSE", "PREPARE", "COMMIT")
_DOMAIN_PREFIX = "MINIVOTING-V1/"


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        # Keys are compared after escape decoding, so "a" and "\u0061" collide.
        if key in result:
            raise ValidationError("DUPLICATE_KEY", f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_float(token: str) -> Any:
    raise ValidationError("INVALID_INTEGER", f"non-integer number {token!r}")


def _reject_constant(token: str) -> Any:
    raise ValidationError("INVALID_JSON", f"forbidden constant {token}")


def _parse_int(token: str) -> int:
    if token == "-0":
        raise ValidationError("INVALID_INTEGER", "-0 is not allowed")
    return int(token)


def parse_strict_json(raw: bytes) -> Any:
    """Parse exactly one JSON value under the v1 rules.

    Rejects BOM, invalid UTF-8, duplicate keys, fractions/exponents, -0, NaN and
    Infinity before any schema validation can coerce or overwrite values.
    """
    if not isinstance(raw, bytes | bytearray):
        raise ValidationError("INVALID_JSON", "input must be bytes")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValidationError("INVALID_JSON", "BOM is not allowed")
    try:
        text = bytes(raw).decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValidationError("INVALID_JSON", "invalid UTF-8") from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_float=_reject_float,
            parse_int=_parse_int,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ValidationError("INVALID_JSON", exc.msg) from exc


def canonical_bytes(value: Any) -> bytes:
    """Serialize an already-validated wire value to v1 canonical bytes.

    Object keys are sorted by ASCII byte order, arrays keep their order, there
    is no whitespace, and output is pure ASCII (hence identical UTF-8).
    """
    _assert_canonical_safe(value)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _assert_canonical_safe(value: Any) -> None:
    # Defensive guard: canonical form is only defined for str/int/bool/list/dict.
    if isinstance(value, float):
        raise ValidationError("INVALID_INTEGER", "floats have no canonical form")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationError("INVALID_SCHEMA", "object keys must be strings")
            _assert_canonical_safe(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _assert_canonical_safe(item)
    elif value is None:
        raise ValidationError("INVALID_SCHEMA", "null has no place in v1 hashed objects")
    elif not isinstance(value, str | int | bool):
        raise ValidationError("INVALID_SCHEMA", f"unsupported type {type(value).__name__}")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def signing_bytes(domain: str, fields: dict[str, Any]) -> bytes:
    """Build ASCII("MINIVOTING-V1/" + domain) || 0x00 || canonical_bytes(fields)."""
    if domain not in SIGNING_DOMAINS:
        raise ValidationError("INVALID_DOMAIN", f"unknown signing domain {domain!r}")
    return (_DOMAIN_PREFIX + domain).encode("ascii") + b"\x00" + canonical_bytes(fields)
