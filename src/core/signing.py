"""Ed25519 signing and verification over v1 signing bytes (wire-models section 6)."""

from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from src.core.canonical import signing_bytes
from src.core.keys import public_key_hex
from src.core.models import address_from_public_key, compute_tx_id, signed_context, tx_fields
from src.core.primitives import PROTOCOL_VERSION, check_hash32, check_signature64


def sign_message(private_key_hex: str, message: bytes) -> str:
    check_hash32(private_key_hex, "private_key")
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
    return key.sign(message).hex()


def verify_signature(public_key_hex_value: str, message: bytes, signature_hex: str) -> bool:
    """Return False for any malformed key/signature instead of raising."""
    try:
        check_hash32(public_key_hex_value, "public_key")
        check_signature64(signature_hex)
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex_value))
        key.verify(bytes.fromhex(signature_hex), message)
    except (InvalidSignature, ValueError):
        return False
    return True


def transaction_signing_bytes(tx: Mapping[str, Any]) -> bytes:
    return signing_bytes("TX", tx_fields(tx))


def context_signing_bytes(message: Mapping[str, Any]) -> bytes:
    """Signing bytes for a Proposal or Vote; the domain is the message phase."""
    context = signed_context(message)
    return signing_bytes(context["phase"], context)


def build_signed_transaction(
    private_key_hex: str,
    *,
    chain_id: str,
    recipient: str,
    amount: int,
    nonce: int,
) -> dict[str, Any]:
    """Create a complete Transaction (wallet side). No ledger checks happen here."""
    sender_public_key = public_key_hex(private_key_hex)
    tx: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": chain_id,
        "sender_public_key": sender_public_key,
        "sender": address_from_public_key(sender_public_key),
        "recipient": recipient,
        "amount": amount,
        "nonce": nonce,
    }
    tx["tx_id"] = compute_tx_id(tx)
    tx["signature"] = sign_message(private_key_hex, transaction_signing_bytes(tx))
    return tx
