"""Bridge between TV1 (`src.core`), TV2 (`src.consensus`), and TV3 (`src.storage`) DTOs.

Provides:
- `CoreBlockValidatorAdapter`: `BlockValidatorPort` delegating to TV1's
  `src.core.execution.validate_block` when present on the branch, and falling
  back to an equivalent MiniVoting v1 pure-Python transaction/block validator
  when `src.core` is not yet merged.
- `build_v1_block`: leader helper assembling a valid hashed `Block` from signed
  transactions over a `LedgerSnapshotView` or TV3 `LedgerSnapshot`.
- `execution_result_to_storage_dto`: converts TV1 `ExecutionResult` (`accounts`
  / `changed_accounts`) into TV3 `src.storage.types.ExecutionResult`
  (`updated_accounts: dict[str, AccountState]`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from src.consensus._wire import (
    MAX_UINT,
    PROTOCOL_VERSION,
    canonical_bytes,
    is_hex64,
    is_hex128,
    is_valid_chain_id,
    is_valid_uint,
    sha256_hex,
    signing_bytes,
    verify_signature,
)
from src.consensus.errors import ConsensusError
from src.consensus.types import ConsensusChainContext, LedgerSnapshotView

_TX_FIELDS = (
    "protocol_version",
    "chain_id",
    "sender_public_key",
    "sender",
    "recipient",
    "amount",
    "nonce",
)
_TRANSACTION_FIELDS = (*_TX_FIELDS, "tx_id", "signature")
_BLOCK_FIELDS = ("header", "transactions", "block_hash")
_HEADER_FIELDS = (
    "protocol_version",
    "chain_id",
    "height",
    "prev_hash",
    "proposer_id",
    "timestamp_ms",
    "tx_list_hash",
    "state_hash",
)

_CORE_CODE_TO_CONSENSUS: dict[str, tuple[str, int]] = {
    "BAD_PROPOSER": ("UNAUTHORIZED_VALIDATOR", 422),
    "UNKNOWN_NODE": ("UNAUTHORIZED_VALIDATOR", 422),
    "WRONG_CHAIN": ("CONTEXT_MISMATCH", 409),
    "UNSUPPORTED_VERSION": ("CONTEXT_MISMATCH", 409),
    "INVALID_SIGNATURE": ("INVALID_SIGNATURE", 422),
    "INVALID_REQUEST": ("INVALID_REQUEST", 422),
}


@dataclass(frozen=True)
class CoreExecutionSummary:
    """ExecutionResult-compatible output used by pure-Python v1 fallback."""

    state_hash: str
    accounts: tuple[Mapping[str, Any], ...]
    changed_accounts: tuple[Mapping[str, Any], ...]
    tx_ids: tuple[str, ...]


def _map_core_error(exc: Exception) -> ConsensusError:
    raw_code = str(getattr(exc, "code", "INVALID_BLOCK"))
    mapped_code, status_code = _CORE_CODE_TO_CONSENSUS.get(raw_code, ("INVALID_BLOCK", 422))
    return ConsensusError(mapped_code, str(exc), status_code=status_code)


def _normalize_accounts(raw_accounts: Any) -> tuple[Mapping[str, Any], ...]:
    """Normalize accounts from TV1 tuple[Mapping], TV3 dict[str, AccountState], or sequence."""
    items: list[dict[str, Any]] = []
    if isinstance(raw_accounts, Mapping):
        values = raw_accounts.values()
    else:
        values = raw_accounts
    for acc in values:
        if isinstance(acc, Mapping):
            items.append(
                {
                    "address": str(acc["address"]),
                    "balance": int(acc["balance"]),
                    "nonce": int(acc["nonce"]),
                }
            )
        else:
            items.append(
                {
                    "address": str(acc.address),
                    "balance": int(acc.balance),
                    "nonce": int(acc.nonce),
                }
            )
    items.sort(key=lambda entry: entry["address"])
    return tuple(MappingProxyType(entry) for entry in items)


def snapshot_view_from_any(snapshot: Any) -> LedgerSnapshotView:
    """Convert a TV1/TV2/TV3 snapshot object into a `LedgerSnapshotView`."""
    if isinstance(snapshot, LedgerSnapshotView):
        return snapshot
    accounts = _normalize_accounts(snapshot.accounts)
    return LedgerSnapshotView(
        committed_height=int(snapshot.committed_height),
        tip_hash=str(snapshot.tip_hash),
        state_hash=str(snapshot.state_hash),
        accounts=accounts,
    )


def _try_import_core_execution() -> Any | None:
    try:
        from src.core import execution as core_execution

        return core_execution
    except ImportError:
        return None


def to_core_chain_context(context: ConsensusChainContext) -> Any:
    """Construct TV1's `src.core.execution.ChainContext` from `ConsensusChainContext`."""
    core_execution = _try_import_core_execution()
    if core_execution is None:
        return context
    return core_execution.ChainContext(
        genesis=context.genesis,
        genesis_hash=context.genesis_hash,
        chain_id=context.chain_id,
        leader_id=context.leader_id,
        validators=context.validators,
        max_block_bytes=context.max_block_bytes,
        max_transactions_per_block=context.max_transactions_per_block,
    )


def to_core_ledger_snapshot(snapshot: Any) -> Any:
    """Construct TV1's `src.core.execution.LedgerSnapshot` from a snapshot view."""
    view = snapshot_view_from_any(snapshot)
    core_execution = _try_import_core_execution()
    if core_execution is None:
        return view
    return core_execution.LedgerSnapshot(
        committed_height=view.committed_height,
        tip_hash=view.tip_hash,
        state_hash=view.state_hash,
        accounts=view.accounts,
    )


def execution_result_to_storage_dto(result: Any) -> Any:
    """Convert a TV1 or fallback ExecutionResult into TV3's `src.storage.types.ExecutionResult`."""
    from src.api.schemas import AccountState
    from src.storage.types import ExecutionResult as StorageExecutionResult

    if isinstance(result, StorageExecutionResult):
        return result

    raw_accounts = getattr(result, "changed_accounts", None)
    if not raw_accounts:
        raw_accounts = getattr(result, "accounts", ())
    updated_accounts: dict[str, AccountState] = {}
    for acc in _normalize_accounts(raw_accounts):
        updated_accounts[acc["address"]] = AccountState(
            address=acc["address"],
            balance=acc["balance"],
            nonce=acc["nonce"],
        )

    tx_ids = tuple(str(tx_id) for tx_id in result.tx_ids)
    return StorageExecutionResult(
        state_hash=str(result.state_hash),
        updated_accounts=updated_accounts,
        tx_ids=tx_ids,
    )


def _require_keys(obj: Any, expected: tuple[str, ...], label: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise ConsensusError("INVALID_BLOCK", f"{label} must be an object")
    if set(obj.keys()) != set(expected):
        raise ConsensusError("INVALID_BLOCK", f"{label} fields mismatch")
    return obj


def validate_v1_transaction(tx: Any, chain_id: str) -> dict[str, Any]:
    """Validate v1 transaction schema, sender derivation, tx_id, and TX Ed25519 signature."""
    checked = _require_keys(tx, _TRANSACTION_FIELDS, "transaction")
    if type(checked["protocol_version"]) is not int or (
        checked["protocol_version"] != PROTOCOL_VERSION
    ):
        raise ConsensusError("INVALID_BLOCK", "transaction protocol_version must be 1")
    if not is_valid_chain_id(checked["chain_id"]) or checked["chain_id"] != chain_id:
        raise ConsensusError("CONTEXT_MISMATCH", "transaction chain_id mismatch")
    if (
        not is_hex64(checked["sender_public_key"])
        or not is_hex64(checked["sender"])
        or not is_hex64(checked["recipient"])
        or not is_hex64(checked["tx_id"])
    ):
        raise ConsensusError("INVALID_BLOCK", "transaction hex32 field malformed")
    if not is_valid_uint(checked["amount"], minimum=1):
        raise ConsensusError("INVALID_BLOCK", "transaction amount must be PositiveUInt")
    if not is_valid_uint(checked["nonce"], minimum=1):
        raise ConsensusError("INVALID_BLOCK", "transaction nonce must be PositiveUInt")
    if not is_hex128(checked["signature"]):
        raise ConsensusError("INVALID_SIGNATURE", "transaction signature must be Signature64")

    expected_sender = sha256_hex(bytes.fromhex(checked["sender_public_key"]))
    if expected_sender != checked["sender"]:
        raise ConsensusError("INVALID_BLOCK", "transaction sender does not match sender_public_key")

    fields = {name: checked[name] for name in _TX_FIELDS}
    if sha256_hex(canonical_bytes(fields)) != checked["tx_id"]:
        raise ConsensusError("INVALID_BLOCK", "transaction tx_id mismatch")

    payload = signing_bytes("TX", fields)
    if not verify_signature(checked["sender_public_key"], payload, checked["signature"]):
        raise ConsensusError("INVALID_SIGNATURE", f"bad signature for tx {checked['tx_id']}")

    return dict(checked)


def execute_v1_block(
    snapshot: Any,
    transactions: Sequence[Mapping[str, Any]],
    context: ConsensusChainContext,
) -> CoreExecutionSummary:
    """Execute transactions sequentially on a copy of snapshot without mutating it."""
    core_execution = _try_import_core_execution()
    if core_execution is not None:
        try:
            res = core_execution.execute_block(
                to_core_ledger_snapshot(snapshot),
                transactions,
                to_core_chain_context(context),
            )
            return CoreExecutionSummary(
                state_hash=res.state_hash,
                accounts=res.accounts,
                changed_accounts=res.changed_accounts,
                tx_ids=res.tx_ids,
            )
        except Exception as exc:
            if isinstance(exc, ConsensusError):
                raise
            raise _map_core_error(exc) from exc

    view = snapshot_view_from_any(snapshot)
    if not (1 <= len(transactions) <= context.max_transactions_per_block):
        raise ConsensusError("INVALID_BLOCK", "transaction count outside genesis block limits")

    state: dict[str, list[int]] = {
        acc["address"]: [int(acc["balance"]), int(acc["nonce"])] for acc in view.accounts
    }
    supply_before = sum(balance for balance, _ in state.values())
    touched: set[str] = set()
    tx_ids: list[str] = []
    seen_ids: set[str] = set()

    for idx, raw_tx in enumerate(transactions):
        tx = validate_v1_transaction(raw_tx, context.chain_id)
        tx_id = tx["tx_id"]
        if tx_id in seen_ids:
            raise ConsensusError("INVALID_BLOCK", f"tx {idx} repeats tx_id {tx_id}")
        seen_ids.add(tx_id)

        sender_state = state.setdefault(tx["sender"], [0, 0])
        if tx["nonce"] != sender_state[1] + 1:
            raise ConsensusError(
                "INVALID_BLOCK",
                f"tx {idx} nonce conflict: expected {sender_state[1] + 1}, got {tx['nonce']}",
            )
        if tx["amount"] > sender_state[0]:
            raise ConsensusError(
                "INVALID_BLOCK",
                f"tx {idx} insufficient funds: {sender_state[0]} < {tx['amount']}",
            )

        sender_state[0] -= tx["amount"]
        sender_state[1] += 1
        recipient_state = state.setdefault(tx["recipient"], [0, 0])
        recipient_state[0] += tx["amount"]
        touched.update((tx["sender"], tx["recipient"]))
        tx_ids.append(tx_id)

    supply_after = sum(balance for balance, _ in state.values())
    if supply_after != supply_before or supply_after > MAX_UINT:
        raise ConsensusError("INVALID_BLOCK", "total supply invariant violated during execution")

    accounts_list = [
        MappingProxyType({"address": address, "balance": balance, "nonce": nonce})
        for address, (balance, nonce) in sorted(state.items())
    ]
    accounts = tuple(accounts_list)
    changed = tuple(acc for acc in accounts if acc["address"] in touched)
    state_hash = sha256_hex(canonical_bytes([dict(acc) for acc in accounts]))
    return CoreExecutionSummary(
        state_hash=state_hash,
        accounts=accounts,
        changed_accounts=changed,
        tx_ids=tuple(tx_ids),
    )


def validate_v1_block(
    block: Mapping[str, Any],
    snapshot: Any,
    context: ConsensusChainContext,
) -> Any:
    """Validate block shape, hashes, signatures, and re-executed state_hash."""
    core_execution = _try_import_core_execution()
    if core_execution is not None:
        try:
            return core_execution.validate_block(
                block,
                to_core_ledger_snapshot(snapshot),
                to_core_chain_context(context),
            )
        except Exception as exc:
            if isinstance(exc, ConsensusError):
                raise
            raise _map_core_error(exc) from exc

    view = snapshot_view_from_any(snapshot)
    checked_block = _require_keys(block, _BLOCK_FIELDS, "block")
    header = _require_keys(checked_block["header"], _HEADER_FIELDS, "block.header")
    txs = checked_block["transactions"]
    if not isinstance(txs, list) or not (1 <= len(txs) <= context.max_transactions_per_block):
        raise ConsensusError("INVALID_BLOCK", "transaction count outside genesis block limits")
    if len(canonical_bytes(dict(checked_block))) > context.max_block_bytes:
        raise ConsensusError("INVALID_BLOCK", "block exceeds max_block_bytes")
    if type(header["protocol_version"]) is not int or (
        header["protocol_version"] != context.protocol_version
    ):
        raise ConsensusError("CONTEXT_MISMATCH", "block header protocol_version mismatch")
    if header["chain_id"] != context.chain_id:
        raise ConsensusError("CONTEXT_MISMATCH", "block header chain_id mismatch")
    if type(header["height"]) is not int or header["height"] != view.committed_height + 1:
        raise ConsensusError(
            "INVALID_BLOCK",
            f"expected block height {view.committed_height + 1}, got {header['height']}",
        )
    if header["prev_hash"] != view.tip_hash:
        raise ConsensusError("INVALID_BLOCK", "block prev_hash does not match committed tip_hash")
    if header["proposer_id"] != context.leader_id:
        raise ConsensusError("UNAUTHORIZED_VALIDATOR", "block proposer_id must be fixed leader")
    if not is_valid_uint(header["timestamp_ms"]):
        raise ConsensusError("INVALID_BLOCK", "block timestamp_ms must be UInt")
    if sha256_hex(canonical_bytes(list(txs))) != header["tx_list_hash"]:
        raise ConsensusError("INVALID_BLOCK", "tx_list_hash mismatch")
    if sha256_hex(canonical_bytes(dict(header))) != checked_block["block_hash"]:
        raise ConsensusError("INVALID_BLOCK", "block_hash mismatch")

    result = execute_v1_block(view, txs, context)
    if result.state_hash != header["state_hash"]:
        raise ConsensusError("INVALID_BLOCK", "state_hash differs from sequential re-execution")
    return result


def build_v1_block(
    snapshot: Any,
    transactions: Sequence[Mapping[str, Any]],
    context: ConsensusChainContext,
    *,
    timestamp_ms: int,
) -> dict[str, Any]:
    """Leader-side helper to execute transactions and construct a canonical hashed Block."""
    core_execution = _try_import_core_execution()
    if core_execution is not None:
        try:
            return core_execution.build_block(
                to_core_ledger_snapshot(snapshot),
                transactions,
                to_core_chain_context(context),
                timestamp_ms=timestamp_ms,
            )
        except Exception as exc:
            if isinstance(exc, ConsensusError):
                raise
            raise _map_core_error(exc) from exc

    if not is_valid_uint(timestamp_ms):
        raise ConsensusError("INVALID_REQUEST", "timestamp_ms must be UInt")
    view = snapshot_view_from_any(snapshot)
    result = execute_v1_block(view, transactions, context)
    tx_dicts = [dict(tx) for tx in transactions]
    header: dict[str, Any] = {
        "protocol_version": context.protocol_version,
        "chain_id": context.chain_id,
        "height": view.committed_height + 1,
        "prev_hash": view.tip_hash,
        "proposer_id": context.leader_id,
        "timestamp_ms": timestamp_ms,
        "tx_list_hash": sha256_hex(canonical_bytes(tx_dicts)),
        "state_hash": result.state_hash,
    }
    block: dict[str, Any] = {
        "header": header,
        "transactions": tx_dicts,
        "block_hash": sha256_hex(canonical_bytes(header)),
    }
    if len(canonical_bytes(block)) > context.max_block_bytes:
        raise ConsensusError("INVALID_BLOCK", "built block exceeds max_block_bytes")
    return block


class CoreBlockValidatorAdapter:
    """`BlockValidatorPort` bridging `ConsensusEngine` to TV1's `validate_block`."""

    def __call__(
        self,
        block: Mapping[str, Any],
        snapshot: Any,
        context: ConsensusChainContext,
    ) -> Any:
        return validate_v1_block(block, snapshot, context)
