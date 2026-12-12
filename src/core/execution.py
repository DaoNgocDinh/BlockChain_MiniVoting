"""Pure transaction/block execution over a read-only ledger snapshot.

Interfaces follow docs/module-interfaces.md section 2. Nothing here touches a
database, the network or the clock: storage applies an ExecutionResult only
after a valid CommitCertificate exists.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from src.core.canonical import canonical_bytes
from src.core.genesis import validate_genesis_record
from src.core.models import (
    compute_block_hash,
    compute_state_hash,
    compute_tx_list_hash,
    validate_account_list,
    validate_block_shape,
    validate_transaction,
)
from src.core.primitives import MAX_UINT, PROTOCOL_VERSION, ValidationError, check_uint
from src.core.signing import transaction_signing_bytes, verify_signature


@dataclass(frozen=True)
class ChainContext:
    genesis: Mapping[str, Any]
    genesis_hash: str
    chain_id: str
    leader_id: str
    validators: Mapping[str, str]
    max_block_bytes: int
    max_transactions_per_block: int

    @classmethod
    def from_genesis_record(cls, record: Any, trusted_hash: str | None = None) -> "ChainContext":
        checked = validate_genesis_record(record, trusted_hash)
        genesis = checked["genesis"]
        return cls(
            genesis=MappingProxyType(genesis),
            genesis_hash=checked["genesis_hash"],
            chain_id=genesis["chain_id"],
            leader_id=genesis["leader_id"],
            validators=MappingProxyType(
                {entry["node_id"]: entry["public_key"] for entry in genesis["validators"]}
            ),
            max_block_bytes=genesis["max_block_bytes"],
            max_transactions_per_block=genesis["max_transactions_per_block"],
        )


@dataclass(frozen=True)
class LedgerSnapshot:
    """Committed state read in one consistent snapshot. Accounts sorted by address."""

    committed_height: int
    tip_hash: str
    state_hash: str
    accounts: tuple[Mapping[str, Any], ...]

    @classmethod
    def from_accounts(
        cls, committed_height: int, tip_hash: str, accounts: Sequence[Mapping[str, Any]]
    ) -> "LedgerSnapshot":
        checked = validate_account_list([dict(account) for account in accounts])
        return cls(
            committed_height=check_uint(committed_height, "committed_height"),
            tip_hash=tip_hash,
            state_hash=compute_state_hash(checked),
            accounts=tuple(MappingProxyType(account) for account in checked),
        )

    @classmethod
    def genesis(cls, context: ChainContext) -> "LedgerSnapshot":
        # Genesis is the committed state at height 0; its hash is the first tip.
        return cls.from_accounts(0, context.genesis_hash, context.genesis["accounts"])


@dataclass(frozen=True)
class ExecutionResult:
    state_hash: str
    accounts: tuple[Mapping[str, Any], ...]
    changed_accounts: tuple[Mapping[str, Any], ...]
    tx_ids: tuple[str, ...]


def verify_transaction(tx: Any, context: ChainContext) -> dict[str, Any]:
    """Static checks: schema, chain, sender derivation, tx_id and TX-domain signature."""
    checked = validate_transaction(tx, context.chain_id)
    message = transaction_signing_bytes(checked)
    if not verify_signature(checked["sender_public_key"], message, checked["signature"]):
        raise ValidationError("INVALID_SIGNATURE", f"bad signature for tx {checked['tx_id']}")
    return checked


def execute_block(
    snapshot: LedgerSnapshot, transactions: Sequence[Any], context: ChainContext
) -> ExecutionResult:
    """Apply transactions in order on a private copy of the snapshot state.

    Each transaction is checked against the state produced by the ones before
    it, so consecutive nonces of one sender and cumulative overspend inside a
    single block are handled exactly like separate blocks.
    """
    if not 1 <= len(transactions) <= context.max_transactions_per_block:
        raise ValidationError("INVALID_BLOCK_SIZE", "transaction count outside block limits")
    # Working copy: address -> [balance, nonce]. The snapshot is never mutated.
    state = {acc["address"]: [acc["balance"], acc["nonce"]] for acc in snapshot.accounts}
    supply_before = sum(balance for balance, _ in state.values())
    touched: set[str] = set()
    tx_ids: list[str] = []

    for index, raw in enumerate(transactions):
        tx = verify_transaction(raw, context)
        if tx["tx_id"] in tx_ids:
            raise ValidationError("DUPLICATE_TX", f"tx {index} repeats {tx['tx_id']}")
        sender = state.setdefault(tx["sender"], [0, 0])
        if tx["nonce"] != sender[1] + 1:
            raise ValidationError(
                "NONCE_CONFLICT", f"tx {index}: expected nonce {sender[1] + 1}, got {tx['nonce']}"
            )
        if tx["amount"] > sender[0]:
            raise ValidationError(
                "INSUFFICIENT_FUNDS", f"tx {index}: balance {sender[0]} < amount {tx['amount']}"
            )
        sender[0] -= tx["amount"]
        sender[1] += 1
        # Lookup after debiting so a self-transfer credits the same entry back.
        recipient = state.setdefault(tx["recipient"], [0, 0])
        recipient[0] += tx["amount"]
        touched.update((tx["sender"], tx["recipient"]))
        tx_ids.append(tx["tx_id"])

    # Defensive invariant: transfers never mint or burn coins.
    supply_after = sum(balance for balance, _ in state.values())
    if supply_after != supply_before or supply_after > MAX_UINT:
        raise ValidationError("SUPPLY_MISMATCH", "total supply changed during execution")

    accounts = tuple(
        MappingProxyType({"address": address, "balance": balance, "nonce": nonce})
        for address, (balance, nonce) in sorted(state.items())
    )
    return ExecutionResult(
        state_hash=compute_state_hash(accounts),
        accounts=accounts,
        changed_accounts=tuple(acc for acc in accounts if acc["address"] in touched),
        tx_ids=tuple(tx_ids),
    )


def validate_block(block: Any, snapshot: LedgerSnapshot, context: ChainContext) -> ExecutionResult:
    """Re-execute a proposed block on top of snapshot and check every commitment."""
    checked = validate_block_shape(
        block,
        chain_id=context.chain_id,
        max_transactions=context.max_transactions_per_block,
        max_block_bytes=context.max_block_bytes,
    )
    header = checked["header"]
    if header["height"] != snapshot.committed_height + 1:
        raise ValidationError(
            "BAD_HEIGHT", f"expected height {snapshot.committed_height + 1}, got {header['height']}"
        )
    if header["prev_hash"] != snapshot.tip_hash:
        raise ValidationError("BAD_PREV_HASH", "prev_hash does not match committed tip")
    if header["proposer_id"] != context.leader_id:
        raise ValidationError("BAD_PROPOSER", "proposer_id is not the fixed leader")
    result = execute_block(snapshot, checked["transactions"], context)
    if result.state_hash != header["state_hash"]:
        raise ValidationError("STATE_HASH_MISMATCH", "state_hash differs from re-execution")
    return result


def build_block(
    snapshot: LedgerSnapshot,
    transactions: Sequence[Any],
    context: ChainContext,
    *,
    timestamp_ms: int,
) -> dict[str, Any]:
    """Leader-side helper: execute transactions and assemble a hashed Block."""
    result = execute_block(snapshot, transactions, context)
    txs = [dict(tx) for tx in transactions]
    header = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": context.chain_id,
        "height": snapshot.committed_height + 1,
        "prev_hash": snapshot.tip_hash,
        "proposer_id": context.leader_id,
        "timestamp_ms": check_uint(timestamp_ms, "timestamp_ms"),
        "tx_list_hash": compute_tx_list_hash(txs),
        "state_hash": result.state_hash,
    }
    block = {"header": header, "transactions": txs, "block_hash": compute_block_hash(header)}
    if len(canonical_bytes(block)) > context.max_block_bytes:
        raise ValidationError("BLOCK_TOO_LARGE", "built block exceeds max_block_bytes")
    return block
