"""Deterministic chain replay and local corruption detection (Issue #13 / T26).

Storage layers (TV3) call replay_chain or verify_snapshot_integrity on startup
before allowing a validator to sign or vote. Any mismatch halts voting rather
than letting a node sign blindly on top of corrupted local state.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from src.core.execution import ChainContext, LedgerSnapshot, validate_block
from src.core.models import compute_state_hash, validate_account_list
from src.core.primitives import ValidationError


@dataclass(frozen=True)
class ReplayReport:
    snapshot: LedgerSnapshot
    applied_tx_ids: frozenset[str]


def replay_chain(
    blocks: Sequence[Any],
    context: ChainContext,
    *,
    expected_height: int | None = None,
    expected_tip_hash: str | None = None,
    expected_state_hash: str | None = None,
) -> ReplayReport:
    """Replay committed blocks from genesis and verify every link and tx_id uniqueness.

    Raises ValidationError with a stable code (including CORRUPTED_LEDGER when
    replayed tip/state/height differs from stored metadata) on any anomaly.
    """
    snapshot = LedgerSnapshot.genesis(context)
    seen_tx_ids: set[str] = set()

    for index, block in enumerate(blocks):
        try:
            result = validate_block(block, snapshot, context)
        except ValidationError as exc:
            raise ValidationError(
                "CORRUPTED_LEDGER",
                f"block index {index} failed validation ({exc.code}): {exc.detail}",
            ) from exc

        # Guard against cross-block transaction replay even if state/nonce were tampered.
        for tx_id in result.tx_ids:
            if tx_id in seen_tx_ids:
                raise ValidationError(
                    "CORRUPTED_LEDGER",
                    f"duplicate tx_id {tx_id} across blocks at height {index + 1}",
                )
            seen_tx_ids.add(tx_id)

        snapshot = LedgerSnapshot.from_accounts(
            committed_height=snapshot.committed_height + 1,
            tip_hash=block["block_hash"],
            accounts=result.accounts,
        )

    if expected_height is not None and snapshot.committed_height != expected_height:
        raise ValidationError(
            "CORRUPTED_LEDGER",
            f"height mismatch: replayed {snapshot.committed_height}, stored {expected_height}",
        )
    if expected_tip_hash is not None and snapshot.tip_hash != expected_tip_hash:
        raise ValidationError(
            "CORRUPTED_LEDGER",
            f"tip_hash mismatch: replayed {snapshot.tip_hash}, stored {expected_tip_hash}",
        )
    if expected_state_hash is not None and snapshot.state_hash != expected_state_hash:
        raise ValidationError(
            "CORRUPTED_LEDGER",
            f"state_hash mismatch: replayed {snapshot.state_hash}, stored {expected_state_hash}",
        )

    return ReplayReport(snapshot=snapshot, applied_tx_ids=frozenset(seen_tx_ids))


def verify_snapshot_integrity(
    stored_snapshot: LedgerSnapshot,
    blocks: Sequence[Any],
    context: ChainContext,
) -> ReplayReport:
    """Verify that stored_snapshot matches a fresh replay from genesis (T26).

    Detects silent DB edits (e.g., debited balance without a committed block,
    altered nonce/balance, missing or tampered historical block, or stale hash).
    """
    # First check internal consistency of the stored snapshot's own accounts vs state_hash.
    try:
        checked_accounts = validate_account_list([dict(acc) for acc in stored_snapshot.accounts])
    except ValidationError as exc:
        raise ValidationError(
            "CORRUPTED_LEDGER",
            f"stored snapshot accounts failed validation ({exc.code}): {exc.detail}",
        ) from exc
    if compute_state_hash(checked_accounts) != stored_snapshot.state_hash:
        raise ValidationError(
            "CORRUPTED_LEDGER", "stored snapshot accounts do not match declared state_hash"
        )

    report = replay_chain(
        blocks,
        context,
        expected_height=stored_snapshot.committed_height,
        expected_tip_hash=stored_snapshot.tip_hash,
        expected_state_hash=stored_snapshot.state_hash,
    )
    if [dict(acc) for acc in report.snapshot.accounts] != checked_accounts:
        raise ValidationError(
            "CORRUPTED_LEDGER", "stored snapshot accounts differ from replayed genesis state"
        )
    return report
