"""Ed25519 key helpers for genesis generation (raw 32-byte keys as lowercase hex).

Transaction/vote signing and verification are added in TV1-W2 on top of
src.core.canonical.signing_bytes.
"""

from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.core.primitives import ValidationError, check_hash32

_PLACEHOLDER_PREFIX = "# Dev key placeholder"


def generate_private_key_hex() -> str:
    return Ed25519PrivateKey.generate().private_bytes_raw().hex()


def public_key_hex(private_key_hex: str) -> str:
    check_hash32(private_key_hex, "private_key")
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
    return key.public_key().public_bytes_raw().hex()


def load_or_create_private_key(path: Path) -> tuple[str, bool]:
    """Return (private_key_hex, created). Replaces TV3 placeholder files only."""
    path = Path(path)
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if not text.startswith(_PLACEHOLDER_PREFIX):
            try:
                return check_hash32(text, str(path)), False
            except ValidationError as exc:
                raise ValidationError(
                    "INVALID_KEY_FILE", f"{path} is not a 64-hex Ed25519 seed"
                ) from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    private_hex = generate_private_key_hex()
    path.write_text(private_hex + "\n", encoding="utf-8")
    return private_hex, True
