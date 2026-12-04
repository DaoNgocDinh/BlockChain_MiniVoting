"""Canonical JSON, hashing, and Ed25519 helpers for src/consensus.

Delegates to TV1's `src.core` when present on the branch. When running on
scaffolded `main` before TV1-W1/W2 merges, uses a self-contained RFC 8032
Ed25519 implementation and v1 canonical JSON rules verified against
`docs/fixtures/wire-v1.json`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from src.consensus.errors import ConsensusError

PROTOCOL_VERSION = 1
VIEW_FIXED = 0
QUORUM_FIXED = 3
MAX_UINT = (1 << 53) - 1
NODE_IDS = ("node1", "node2", "node3", "node4")
PHASES = ("PROPOSE", "PREPARE", "COMMIT")
VOTE_PHASES = ("PREPARE", "COMMIT")
SIGNING_DOMAINS = ("TX", "PROPOSE", "PREPARE", "COMMIT")
SIGNED_CONTEXT_FIELDS = (
    "protocol_version",
    "chain_id",
    "height",
    "view",
    "phase",
    "block_hash",
    "sender_id",
)

_CHAIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_DOMAIN_PREFIX = "MINIVOTING-V1/"


def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def is_hex128(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX128_RE.fullmatch(value))


def is_valid_uint(value: Any, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= MAX_UINT


def is_valid_chain_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_CHAIN_ID_RE.fullmatch(value))


def _assert_canonical_safe(value: Any) -> None:
    if isinstance(value, float):
        raise ConsensusError("INVALID_REQUEST", "Floats have no canonical JSON form")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ConsensusError("INVALID_REQUEST", "JSON object keys must be strings")
            _assert_canonical_safe(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _assert_canonical_safe(item)
    elif value is None:
        raise ConsensusError("INVALID_REQUEST", "Null is not allowed in canonical objects")
    elif not isinstance(value, str | int | bool):
        raise ConsensusError(
            "INVALID_REQUEST", f"Unsupported canonical type {type(value).__name__}"
        )


def _fallback_canonical_bytes(value: Any) -> bytes:
    _assert_canonical_safe(value)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def canonical_bytes(value: Any) -> bytes:
    """Serialize a wire object to MiniVoting v1 canonical UTF-8 JSON bytes."""
    try:
        from src.core.canonical import canonical_bytes as core_canonical_bytes

        return core_canonical_bytes(value)
    except ImportError:
        return _fallback_canonical_bytes(value)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def signing_bytes(domain: str, fields: Mapping[str, Any]) -> bytes:
    """Build ASCII('MINIVOTING-V1/' + domain) || 0x00 || canonical_bytes(fields)."""
    if domain not in SIGNING_DOMAINS:
        raise ConsensusError("INVALID_REQUEST", f"Unknown signing domain {domain!r}")
    try:
        from src.core.canonical import signing_bytes as core_signing_bytes

        return core_signing_bytes(domain, dict(fields))
    except ImportError:
        return (_DOMAIN_PREFIX + domain).encode("ascii") + b"\x00" + canonical_bytes(dict(fields))


def context_signing_bytes(message: Mapping[str, Any]) -> bytes:
    """Project the 7 SignedContext fields and compute domain-separated signing bytes."""
    missing = [k for k in SIGNED_CONTEXT_FIELDS if k not in message]
    if missing:
        raise ConsensusError("INVALID_REQUEST", f"Missing SignedContext fields: {missing}")
    fields = {name: message[name] for name in SIGNED_CONTEXT_FIELDS}
    phase = fields["phase"]
    if phase not in PHASES:
        raise ConsensusError("CONTEXT_MISMATCH", f"Invalid consensus phase {phase!r}")
    return signing_bytes(phase, fields)


# ---------------------------------------------------------------------------
# Pure-Python RFC 8032 Ed25519 fallback (used only when src.core/cryptography
# are not yet installed on the branch).
# ---------------------------------------------------------------------------

_P = 2**255 - 19
_Q = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, -1, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = (4 * pow(5, -1, _P)) % _P


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    if x2 == 0:
        return 0 if sign == 0 else None
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BX = _recover_x(_BY, 0)
assert _BX is not None
_BASE = (_BX, _BY, 1, (_BX * _BY) % _P)


def _point_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return (e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P


def _point_mul(s: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    res = (0, 1, 1, 0)
    cur = pt
    while s > 0:
        if s & 1:
            res = _point_add(res, cur)
        cur = _point_add(cur, cur)
        s >>= 1
    return res


def _encode_point(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, -1, _P)
    xp = (x * zi) % _P
    yp = (y * zi) % _P
    encoded = bytearray(yp.to_bytes(32, "little"))
    if xp & 1:
        encoded[31] |= 0x80
    return bytes(encoded)


def _decode_point(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    sign = (raw[31] >> 7) & 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _clamp_scalar(digest_prefix: bytes) -> int:
    buf = bytearray(digest_prefix)
    buf[0] &= 248
    buf[31] &= 63
    buf[31] |= 64
    return int.from_bytes(buf, "little")


def _ed25519_public_from_seed(seed: bytes) -> bytes:
    h = _sha512(seed)
    a = _clamp_scalar(h[:32])
    return _encode_point(_point_mul(a, _BASE))


def _ed25519_sign_raw(seed: bytes, message: bytes) -> bytes:
    h = _sha512(seed)
    a = _clamp_scalar(h[:32])
    prefix = h[32:]
    pub = _encode_point(_point_mul(a, _BASE))
    r = int.from_bytes(_sha512(prefix + message), "little") % _Q
    r_pt = _encode_point(_point_mul(r, _BASE))
    k = int.from_bytes(_sha512(r_pt + pub + message), "little") % _Q
    s = (r + k * a) % _Q
    return r_pt + s.to_bytes(32, "little")


def _ed25519_verify_raw(pub_bytes: bytes, message: bytes, sig_bytes: bytes) -> bool:
    if len(pub_bytes) != 32 or len(sig_bytes) != 64:
        return False
    a_pt = _decode_point(pub_bytes)
    r_pt = _decode_point(sig_bytes[:32])
    if a_pt is None or r_pt is None:
        return False
    s = int.from_bytes(sig_bytes[32:], "little")
    if s >= _Q:
        return False
    k = int.from_bytes(_sha512(sig_bytes[:32] + pub_bytes + message), "little") % _Q
    lhs = _point_mul(s, _BASE)
    rhs = _point_add(r_pt, _point_mul(k, a_pt))
    return _encode_point(lhs) == _encode_point(rhs)


def verify_signature(public_key_hex: str, message: bytes, signature_hex: str) -> bool:
    """Verify Ed25519 signature over `message`. Never raises on invalid inputs."""
    if not is_hex64(public_key_hex) or not is_hex128(signature_hex):
        return False
    try:
        from src.core.signing import verify_signature as core_verify_signature

        return core_verify_signature(public_key_hex, message, signature_hex)
    except ImportError:
        pass
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        key.verify(bytes.fromhex(signature_hex), message)
        return True
    except ImportError:
        return _ed25519_verify_raw(
            bytes.fromhex(public_key_hex), message, bytes.fromhex(signature_hex)
        )
    except (InvalidSignature, ValueError):
        return False


def sign_message(private_key_hex: str, message: bytes) -> str:
    """Sign `message` using a 32-byte Ed25519 private key seed (hex64)."""
    if not is_hex64(private_key_hex):
        raise ConsensusError("INVALID_REQUEST", "private_key must be 64 lowercase hex chars")
    try:
        from src.core.signing import sign_message as core_sign_message

        return core_sign_message(private_key_hex, message)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
        return key.sign(message).hex()
    except ImportError:
        return _ed25519_sign_raw(bytes.fromhex(private_key_hex), message).hex()


def public_key_from_private_hex(private_key_hex: str) -> str:
    """Derive 32-byte lowercase hex public key from a 32-byte Ed25519 private key seed."""
    if not is_hex64(private_key_hex):
        raise ConsensusError("INVALID_REQUEST", "private_key must be 64 lowercase hex chars")
    try:
        from src.core.keys import public_key_hex as core_public_key_hex

        return core_public_key_hex(private_key_hex)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
        return key.public_key().public_bytes_raw().hex()
    except ImportError:
        return _ed25519_public_from_seed(bytes.fromhex(private_key_hex)).hex()
