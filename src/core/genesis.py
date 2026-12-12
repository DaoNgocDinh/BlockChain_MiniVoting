"""Genesis, GenesisRecord and validator registry (wire-models section 2)."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from src.core.canonical import canonical_bytes, parse_strict_json, sha256_hex
from src.core.models import validate_account_list
from src.core.primitives import (
    MAX_UINT,
    NODE_IDS,
    PROTOCOL_VERSION,
    ZERO_HASH,
    ValidationError,
    check_chain_id,
    check_hash32,
    check_list,
    check_object,
    check_positive_uint,
    check_uint,
    check_version,
)

LEADER_ID = "node1"
QUORUM = 3
MAX_BLOCK_BYTES_LIMIT = 262_144
MAX_TRANSACTIONS_LIMIT = 128

GENESIS_FIELDS = (
    "protocol_version",
    "chain_id",
    "height",
    "prev_hash",
    "validators",
    "leader_id",
    "quorum",
    "accounts",
    "max_block_bytes",
    "max_transactions_per_block",
)
VALIDATOR_FIELDS = ("node_id", "public_key")
RECORD_FIELDS = ("genesis", "genesis_hash")


def _validate_validators(value: Any) -> list[dict[str, str]]:
    items = check_list(value, "validators")
    if len(items) != len(NODE_IDS):
        raise ValidationError("INVALID_GENESIS", "exactly four validators are required")
    validators = []
    for index, (item, expected_id) in enumerate(zip(items, NODE_IDS, strict=True)):
        entry = check_object(item, f"validators[{index}]", VALIDATOR_FIELDS)
        if entry["node_id"] != expected_id:
            raise ValidationError("INVALID_GENESIS", "validators must be ordered node1..node4")
        check_hash32(entry["public_key"], f"validators[{index}].public_key")
        validators.append(dict(entry))
    if len({entry["public_key"] for entry in validators}) != len(validators):
        raise ValidationError("INVALID_GENESIS", "validator public keys must be distinct")
    return validators


def validate_genesis(value: Any) -> dict[str, Any]:
    genesis = check_object(value, "genesis", GENESIS_FIELDS)
    check_version(genesis["protocol_version"])
    check_chain_id(genesis["chain_id"])
    if check_uint(genesis["height"], "height") != 0 or genesis["prev_hash"] != ZERO_HASH:
        raise ValidationError("INVALID_GENESIS", "genesis must have height 0 and zero prev_hash")
    validators = _validate_validators(genesis["validators"])
    if genesis["leader_id"] != LEADER_ID:
        raise ValidationError("INVALID_GENESIS", f"leader_id must be {LEADER_ID}")
    if check_positive_uint(genesis["quorum"], "quorum") != QUORUM:
        raise ValidationError("INVALID_GENESIS", f"quorum must be {QUORUM}")
    accounts = validate_account_list(genesis["accounts"])
    if any(account["nonce"] != 0 for account in accounts):
        raise ValidationError("INVALID_GENESIS", "genesis accounts must start with nonce 0")
    if sum(account["balance"] for account in accounts) > MAX_UINT:
        raise ValidationError("INVALID_GENESIS", "total supply exceeds 2^53-1")
    max_bytes = check_positive_uint(genesis["max_block_bytes"], "max_block_bytes")
    if max_bytes > MAX_BLOCK_BYTES_LIMIT:
        raise ValidationError("INVALID_GENESIS", f"max_block_bytes > {MAX_BLOCK_BYTES_LIMIT}")
    max_txs = check_positive_uint(
        genesis["max_transactions_per_block"], "max_transactions_per_block"
    )
    if max_txs > MAX_TRANSACTIONS_LIMIT:
        raise ValidationError("INVALID_GENESIS", f"max_transactions > {MAX_TRANSACTIONS_LIMIT}")
    return {**genesis, "validators": validators, "accounts": accounts}


def compute_genesis_hash(genesis: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_bytes(dict(genesis)))


def build_genesis(
    chain_id: str,
    validator_public_keys: Mapping[str, str],
    balances: Mapping[str, int],
    *,
    max_block_bytes: int = MAX_BLOCK_BYTES_LIMIT,
    max_transactions_per_block: int = MAX_TRANSACTIONS_LIMIT,
) -> dict[str, Any]:
    """Build and validate a GenesisRecord from public data only."""
    genesis = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": chain_id,
        "height": 0,
        "prev_hash": ZERO_HASH,
        "validators": [
            {"node_id": node_id, "public_key": validator_public_keys.get(node_id)}
            for node_id in NODE_IDS
        ],
        "leader_id": LEADER_ID,
        "quorum": QUORUM,
        "accounts": [
            {"address": address, "balance": balance, "nonce": 0}
            for address, balance in sorted(balances.items())
        ],
        "max_block_bytes": max_block_bytes,
        "max_transactions_per_block": max_transactions_per_block,
    }
    validated = validate_genesis(genesis)
    return {"genesis": validated, "genesis_hash": compute_genesis_hash(validated)}


def validate_genesis_record(value: Any, trusted_hash: str | None = None) -> dict[str, Any]:
    """Validate a record and recompute its hash; optionally pin an out-of-band hash."""
    record = check_object(value, "genesis_record", RECORD_FIELDS)
    genesis = validate_genesis(record["genesis"])
    declared = check_hash32(record["genesis_hash"], "genesis_hash")
    computed = compute_genesis_hash(genesis)
    if computed != declared:
        raise ValidationError("GENESIS_HASH_MISMATCH", "genesis_hash does not match content")
    if trusted_hash is not None and computed != trusted_hash:
        raise ValidationError("UNTRUSTED_GENESIS", "genesis_hash differs from trusted hash")
    return {"genesis": genesis, "genesis_hash": computed}


def load_genesis_record(path: Path, trusted_hash: str | None = None) -> dict[str, Any]:
    return validate_genesis_record(parse_strict_json(Path(path).read_bytes()), trusted_hash)


def validator_public_key(genesis: Mapping[str, Any], node_id: str) -> str:
    """Look up a validator key in the registry; never trust self-declared keys."""
    for entry in genesis["validators"]:
        if entry["node_id"] == node_id:
            return entry["public_key"]
    raise ValidationError("UNKNOWN_NODE", f"{node_id} is not in the registry")


def check_node_key_matches(genesis: Mapping[str, Any], node_id: str, public_key: str) -> None:
    """A process must refuse to start if its own key is not the registered one."""
    if validator_public_key(genesis, node_id) != public_key:
        raise ValidationError("KEY_MISMATCH", f"{node_id} key does not match genesis registry")
