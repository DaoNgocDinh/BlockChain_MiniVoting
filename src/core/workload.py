"""Deterministic workload generator and benchmark outcome classifier (Issue #17 / W5).

Supports TV4's regression/benchmark runner by generating reproducible signed
transactions with pre-computed expected balances, nonces, and state_hash, plus
labeled invalid samples and a clear classification distinguishing client
`invalid_input` rejections from node/network `system_error` failures.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from src.core.execution import ChainContext, LedgerSnapshot, execute_block
from src.core.keys import public_key_hex
from src.core.models import address_from_public_key, compute_state_hash
from src.core.primitives import ValidationError, check_positive_uint
from src.core.signing import build_signed_transaction

OutcomeCategory = Literal["committed", "accepted", "invalid_input", "system_error"]

_INVALID_INPUT_CODES: frozenset[str] = frozenset(
    {
        "MALFORMED_JSON",
        "INVALID_REQUEST",
        "INVALID_TRANSACTION",
        "INVALID_SIGNATURE",
        "INVALID_BLOCK",
        "INVALID_CERTIFICATE",
        "UNAUTHORIZED_VALIDATOR",
        "CONTEXT_MISMATCH",
        "WRONG_CHAIN",
        "UNSUPPORTED_VERSION",
        "INTEGER_OUT_OF_RANGE",
        "INVALID_INTEGER",
        "INVALID_SCHEMA",
        "INVALID_HEX",
        "NONCE_CONFLICT",
        "INSUFFICIENT_FUNDS",
        "PENDING_CONFLICT",
        "PAYLOAD_TOO_LARGE",
        "UNSUPPORTED_MEDIA_TYPE",
        "UNSUPPORTED_CONTENT_ENCODING",
    }
)


@dataclass(frozen=True)
class WorkloadBundle:
    """Reproducible signed transaction workload and its expected post-execution state."""

    chain_id: str
    genesis_hash: str
    seed: int
    transactions: tuple[dict[str, Any], ...]
    expected_accounts: tuple[dict[str, Any], ...]
    expected_state_hash: str


@dataclass(frozen=True)
class InvalidSample:
    """Labeled invalid transaction payload used to verify benchmark classification."""

    label: str
    expected_error_code: str
    transaction: dict[str, Any]


def classify_benchmark_outcome(
    http_status: int | None, error_code: str | None = None
) -> OutcomeCategory:
    """Distinguish valid submission states, client invalid_input, and system_error.

    - HTTP 200 -> "committed" (already-known committed tx)
    - HTTP 202 -> "accepted" (admitted to mempool/proposal, NOT yet committed)
    - HTTP 400/409/413/415/422 (or known validation error code) -> "invalid_input"
    - None (timeout/connection error), 429 (overload), or 5xx -> "system_error"
    """
    if http_status == 200:
        return "committed"
    if http_status == 202:
        return "accepted"
    if http_status is None or http_status == 429 or http_status >= 500:
        return "system_error"
    if http_status in (400, 409, 413, 415, 422):
        if error_code is None or error_code in _INVALID_INPUT_CODES:
            return "invalid_input"
    return "system_error"


def _wallet_map(wallet_private_keys: Mapping[str, str]) -> dict[str, str]:
    """Map derived lowercase hex address -> private_key_hex."""
    by_address: dict[str, str] = {}
    for private_hex in wallet_private_keys.values():
        addr = address_from_public_key(public_key_hex(private_hex))
        by_address[addr] = private_hex
    return by_address


def generate_valid_workload(
    genesis_record: Mapping[str, Any],
    wallet_private_keys: Mapping[str, str],
    *,
    count: int,
    seed: int,
    max_transfer: int = 10,
) -> WorkloadBundle:
    """Generate `count` valid signed transactions deterministically from `seed`.

    Tracks balances and consecutive nonces on a working copy of genesis state so
    every generated transaction is guaranteed valid when executed in sequence.
    When submitting live over HTTP against the MVP mempool (1 pending tx/sender,
    committed-snapshot balance check), wait for commit before sending the next
    transaction from the same sender or a newly funded recipient.
    """
    check_positive_uint(count, "count")
    check_positive_uint(max_transfer, "max_transfer")
    context = ChainContext.from_genesis_record(genesis_record)
    snapshot = LedgerSnapshot.genesis(context)
    by_address = _wallet_map(wallet_private_keys)
    if len(by_address) < 2:
        raise ValidationError("INSUFFICIENT_WALLETS", "at least two wallets are required")

    state: dict[str, list[int]] = {
        acc["address"]: [int(acc["balance"]), int(acc["nonce"])] for acc in snapshot.accounts
    }
    for addr in by_address:
        state.setdefault(addr, [0, 0])

    rng = random.Random(seed)
    all_addresses = sorted(by_address)
    txs: list[dict[str, Any]] = []

    for _ in range(count):
        funded = [addr for addr in all_addresses if state[addr][0] > 0]
        if not funded:
            raise ValidationError("INSUFFICIENT_FUNDS", "no funded wallet left for workload")
        sender = rng.choice(funded)
        recipients = [addr for addr in all_addresses if addr != sender]
        recipient = rng.choice(recipients)
        balance, nonce = state[sender]
        amount = rng.randint(1, min(balance, max_transfer))
        tx = build_signed_transaction(
            by_address[sender],
            chain_id=context.chain_id,
            recipient=recipient,
            amount=amount,
            nonce=nonce + 1,
        )
        txs.append(tx)
        state[sender][0] -= amount
        state[sender][1] += 1
        state[recipient][0] += amount

    # Cross-check expected state by executing in chunks of max_transactions_per_block.
    running_snap = snapshot
    chunk_size = context.max_transactions_per_block
    for start in range(0, len(txs), chunk_size):
        res = execute_block(running_snap, txs[start : start + chunk_size], context)
        running_snap = LedgerSnapshot.from_accounts(
            running_snap.committed_height + 1, running_snap.tip_hash, res.accounts
        )

    expected_accounts = tuple(dict(acc) for acc in running_snap.accounts)
    return WorkloadBundle(
        chain_id=context.chain_id,
        genesis_hash=context.genesis_hash,
        seed=seed,
        transactions=tuple(txs),
        expected_accounts=expected_accounts,
        expected_state_hash=compute_state_hash(expected_accounts),
    )


def generate_invalid_samples(
    genesis_record: Mapping[str, Any],
    wallet_private_keys: Mapping[str, str],
) -> tuple[InvalidSample, ...]:
    """Generate labeled invalid transactions for benchmark error classification.

    `expected_error_code` matches `execute_block()` core codes; over HTTP
    `POST /transactions`, `WRONG_CHAIN` maps to `409 CONTEXT_MISMATCH` and
    `INTEGER_OUT_OF_RANGE` (`amount=0`) is rejected as `422 INVALID_REQUEST`.
    """
    context = ChainContext.from_genesis_record(genesis_record)
    snapshot = LedgerSnapshot.genesis(context)
    by_address = _wallet_map(wallet_private_keys)
    funded = sorted(
        acc["address"]
        for acc in snapshot.accounts
        if acc["address"] in by_address and acc["balance"] > 0
    )
    if not funded:
        raise ValidationError("INSUFFICIENT_FUNDS", "need at least one funded wallet in genesis")
    sender = funded[0]
    sender_balance = next(acc["balance"] for acc in snapshot.accounts if acc["address"] == sender)
    recipient = next(
        (addr for addr in sorted(by_address) if addr != sender),
        "b" * 64,
    )
    priv = by_address[sender]

    base = build_signed_transaction(
        priv, chain_id=context.chain_id, recipient=recipient, amount=1, nonce=1
    )
    bad_sig = dict(base)
    bad_sig["signature"] = ("0" if base["signature"][0] != "0" else "1") + base["signature"][1:]

    wrong_chain = build_signed_transaction(
        priv, chain_id=f"{context.chain_id}-wrong", recipient=recipient, amount=1, nonce=1
    )
    bad_nonce = build_signed_transaction(
        priv, chain_id=context.chain_id, recipient=recipient, amount=1, nonce=99
    )
    overspend = build_signed_transaction(
        priv,
        chain_id=context.chain_id,
        recipient=recipient,
        amount=sender_balance + 1,
        nonce=1,
    )
    zero_amount = dict(base, amount=0)

    return (
        InvalidSample("bad_signature", "INVALID_SIGNATURE", bad_sig),
        InvalidSample("wrong_chain", "WRONG_CHAIN", wrong_chain),
        InvalidSample("nonce_gap", "NONCE_CONFLICT", bad_nonce),
        InvalidSample("overspend", "INSUFFICIENT_FUNDS", overspend),
        InvalidSample("zero_amount", "INTEGER_OUT_OF_RANGE", zero_amount),
    )


def verify_accounts_match_expected(
    observed_accounts: Sequence[Mapping[str, Any]], bundle: WorkloadBundle
) -> bool:
    """Check whether observed committed accounts match the workload's expected state.

    Pass only the committed account set corresponding to `bundle.expected_accounts`
    (do not include unseen addresses queried via `GET /accounts/{addr}` that were
    never in genesis and never received funds, as those are absent from state_hash).
    """
    normalized = sorted(
        (
            {
                "address": str(acc["address"]),
                "balance": int(acc["balance"]),
                "nonce": int(acc["nonce"]),
            }
            for acc in observed_accounts
        ),
        key=lambda item: item["address"],
    )
    return compute_state_hash(normalized) == bundle.expected_state_hash
