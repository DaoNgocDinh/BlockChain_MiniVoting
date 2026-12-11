"""Transaction, AccountState, BlockHeader, Block and SignedContext (wire-models 2-4, 6).

Validators check schema and self-consistent hashes only. Balance, nonce and
signature checks against ledger state belong to execution (TV1-W2).
"""

from collections.abc import Mapping, Sequence
from typing import Any

from src.core.canonical import canonical_bytes, sha256_hex
from src.core.primitives import (
    ValidationError,
    check_chain_id,
    check_hash32,
    check_list,
    check_node_id,
    check_object,
    check_positive_uint,
    check_signature64,
    check_uint,
    check_version,
    check_view,
)

ACCOUNT_FIELDS = ("address", "balance", "nonce")
TX_FIELDS = (
    "protocol_version",
    "chain_id",
    "sender_public_key",
    "sender",
    "recipient",
    "amount",
    "nonce",
)
TRANSACTION_FIELDS = (*TX_FIELDS, "tx_id", "signature")
HEADER_FIELDS = (
    "protocol_version",
    "chain_id",
    "height",
    "prev_hash",
    "proposer_id",
    "timestamp_ms",
    "tx_list_hash",
    "state_hash",
)
BLOCK_FIELDS = ("header", "transactions", "block_hash")
SIGNED_CONTEXT_FIELDS = (
    "protocol_version",
    "chain_id",
    "height",
    "view",
    "phase",
    "block_hash",
    "sender_id",
)
PHASES = ("PROPOSE", "PREPARE", "COMMIT")


# ---------------------------------------------------------------- accounts --


def validate_account_state(value: Any, field: str = "account") -> dict[str, Any]:
    account = check_object(value, field, ACCOUNT_FIELDS)
    check_hash32(account["address"], f"{field}.address")
    check_uint(account["balance"], f"{field}.balance")
    check_uint(account["nonce"], f"{field}.nonce")
    return dict(account)


def validate_account_list(value: Any, field: str = "accounts") -> list[dict[str, Any]]:
    """Accounts must be strictly ascending by address (unique, deterministic order)."""
    items = check_list(value, field)
    accounts = [validate_account_state(item, f"{field}[{i}]") for i, item in enumerate(items)]
    for previous, current in zip(accounts, accounts[1:], strict=False):
        if previous["address"] >= current["address"]:
            raise ValidationError("INVALID_ACCOUNT_ORDER", f"{field} must be strictly ascending")
    return accounts


def compute_state_hash(accounts: Sequence[Mapping[str, Any]]) -> str:
    return sha256_hex(canonical_bytes([dict(account) for account in accounts]))


# ------------------------------------------------------------ transactions --


def address_from_public_key(public_key_hex: str) -> str:
    """Address = sha256 over the 32 raw public-key bytes, not over the hex text."""
    check_hash32(public_key_hex, "public_key")
    return sha256_hex(bytes.fromhex(public_key_hex))


def tx_fields(tx: Mapping[str, Any]) -> dict[str, Any]:
    """Project exactly the TxFields that are hashed and signed (no tx_id/signature)."""
    return {name: tx[name] for name in TX_FIELDS}


def compute_tx_id(tx: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_bytes(tx_fields(tx)))


hash_transaction = compute_tx_id


def validate_transaction(value: Any, chain_id: str | None = None) -> dict[str, Any]:
    """Check schema, sender derivation and tx_id; signature is verified in W2."""
    tx = check_object(value, "transaction", TRANSACTION_FIELDS)
    check_version(tx["protocol_version"])
    check_chain_id(tx["chain_id"])
    if chain_id is not None and tx["chain_id"] != chain_id:
        raise ValidationError("WRONG_CHAIN", "transaction chain_id does not match genesis")
    check_hash32(tx["sender_public_key"], "sender_public_key")
    check_hash32(tx["sender"], "sender")
    check_hash32(tx["recipient"], "recipient")
    check_positive_uint(tx["amount"], "amount")
    check_positive_uint(tx["nonce"], "nonce")
    check_hash32(tx["tx_id"], "tx_id")
    check_signature64(tx["signature"])
    if address_from_public_key(tx["sender_public_key"]) != tx["sender"]:
        raise ValidationError("SENDER_MISMATCH", "sender is not derived from sender_public_key")
    if compute_tx_id(tx) != tx["tx_id"]:
        raise ValidationError("TX_ID_MISMATCH", "tx_id does not match TxFields")
    return dict(tx)


def compute_tx_list_hash(transactions: Sequence[Mapping[str, Any]]) -> str:
    # Full transactions (including tx_id and signature) in block order.
    return sha256_hex(canonical_bytes([dict(tx) for tx in transactions]))


# ------------------------------------------------------------------ blocks --


def validate_block_header(value: Any, chain_id: str | None = None) -> dict[str, Any]:
    header = check_object(value, "header", HEADER_FIELDS)
    check_version(header["protocol_version"], "header.protocol_version")
    check_chain_id(header["chain_id"], "header.chain_id")
    if chain_id is not None and header["chain_id"] != chain_id:
        raise ValidationError("WRONG_CHAIN", "header chain_id does not match genesis")
    check_positive_uint(header["height"], "header.height")
    check_hash32(header["prev_hash"], "header.prev_hash")
    check_node_id(header["proposer_id"], "header.proposer_id")
    check_uint(header["timestamp_ms"], "header.timestamp_ms")
    check_hash32(header["tx_list_hash"], "header.tx_list_hash")
    check_hash32(header["state_hash"], "header.state_hash")
    return dict(header)


def compute_block_hash(header: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_bytes(dict(header)))


def validate_block_shape(
    value: Any,
    *,
    chain_id: str | None = None,
    max_transactions: int | None = None,
    max_block_bytes: int | None = None,
) -> dict[str, Any]:
    """Check schema, tx_list_hash, block_hash and size limits.

    state_hash, prev_hash/height linkage and execution are validated against a
    ledger snapshot in TV1-W2 (validate_block).
    """
    block = check_object(value, "block", BLOCK_FIELDS)
    header = validate_block_header(block["header"], chain_id)
    txs = check_list(block["transactions"], "transactions")
    if not txs:
        raise ValidationError("EMPTY_BLOCK", "block needs at least one transaction")
    if max_transactions is not None and len(txs) > max_transactions:
        raise ValidationError("BLOCK_TOO_LARGE", "too many transactions")
    transactions = [validate_transaction(tx, chain_id) for tx in txs]
    seen: set[str] = set()
    for tx in transactions:
        if tx["tx_id"] in seen:
            raise ValidationError("DUPLICATE_TX", f"duplicate tx_id {tx['tx_id']}")
        seen.add(tx["tx_id"])
    check_hash32(block["block_hash"], "block_hash")
    if compute_tx_list_hash(transactions) != header["tx_list_hash"]:
        raise ValidationError("TX_LIST_HASH_MISMATCH", "tx_list_hash does not match")
    if compute_block_hash(header) != block["block_hash"]:
        raise ValidationError("BLOCK_HASH_MISMATCH", "block_hash does not match header")
    result = {"header": header, "transactions": transactions, "block_hash": block["block_hash"]}
    if max_block_bytes is not None and len(canonical_bytes(result)) > max_block_bytes:
        raise ValidationError("BLOCK_TOO_LARGE", "block exceeds max_block_bytes")
    return result


# ---------------------------------------------------------- signed context --


def signed_context(message: Any) -> dict[str, Any]:
    """Project exactly the seven SignedContext fields; envelope fields are dropped."""
    if not isinstance(message, Mapping):
        raise ValidationError("INVALID_SCHEMA", "signed_context input must be an object")
    missing = [name for name in SIGNED_CONTEXT_FIELDS if name not in message]
    if missing:
        raise ValidationError("INVALID_SCHEMA", f"signed_context missing={missing}")
    context = {name: message[name] for name in SIGNED_CONTEXT_FIELDS}
    check_version(context["protocol_version"])
    check_chain_id(context["chain_id"])
    check_positive_uint(context["height"], "height")
    check_view(context["view"])
    if context["phase"] not in PHASES:
        raise ValidationError("INVALID_PHASE", "phase must be PROPOSE, PREPARE or COMMIT")
    check_hash32(context["block_hash"], "block_hash")
    check_node_id(context["sender_id"], "sender_id")
    return context
