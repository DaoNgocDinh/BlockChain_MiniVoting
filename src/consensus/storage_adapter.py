"""Durable SQLite ConsensusStoragePort adapter backed by TV3's NodeStorage.

Bridges `ConsensusEngine`'s dict-based `ConsensusStoragePort` contract to
`src.storage.repository.NodeStorage` (Pydantic DTOs, WAL + synchronous=FULL,
SQLITE_BUSY mapping, persist-before-send locks, and atomic block commit).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from src.api.schemas import (
    AccountState,
    FinalizedBlock,
    GenesisRecord,
    PreparedCertificate,
    Proposal,
    Vote,
)
from src.consensus.core_adapter import (
    execution_result_to_storage_dto,
    snapshot_view_from_any,
    validate_v1_block,
)
from src.consensus.errors import ConsensusError
from src.consensus.types import (
    ConsensusChainContext,
    ConsensusRecoveryState,
    LedgerSnapshotView,
    VotePhase,
)
from src.storage.errors import (
    StorageBusyError,
    StorageConflictError,
    StorageNotFoundError,
    StorageUnavailableError,
)
from src.storage.repository import NodeStorage
from src.storage.types import LedgerSnapshot as StorageLedgerSnapshot


def _map_storage_error(exc: Exception) -> ConsensusError:
    if isinstance(exc, StorageBusyError):
        return ConsensusError("STORAGE_BUSY", exc.message, status_code=503)
    if isinstance(exc, StorageUnavailableError):
        return ConsensusError("NODE_HALTED", exc.message, status_code=503)
    if isinstance(exc, StorageNotFoundError):
        status = 503 if exc.code == "CONSENSUS_NOT_READY" else 404
        return ConsensusError(exc.code, exc.message, status_code=status)
    if isinstance(exc, StorageConflictError):
        status = 422 if exc.code == "INVALID_BLOCK" else 409
        return ConsensusError(exc.code, exc.message, status_code=status)
    if isinstance(exc, PydanticValidationError):
        return ConsensusError("INVALID_REQUEST", str(exc), status_code=422)
    if isinstance(exc, ValueError):
        return ConsensusError("INVALID_REQUEST", str(exc), status_code=422)
    if isinstance(exc, KeyError):
        return ConsensusError(
            "NODE_HALTED", f"missing storage metadata key: {exc}", status_code=503
        )
    return ConsensusError("NODE_HALTED", str(exc), status_code=503)


class SqliteConsensusStorageAdapter:
    """`ConsensusStoragePort` wrapping TV3's `NodeStorage` with strict error translation."""

    def __init__(self, storage: NodeStorage, context: ConsensusChainContext) -> None:
        if storage.chain_id != context.chain_id:
            raise ConsensusError(
                "CONTEXT_MISMATCH",
                f"storage chain_id {storage.chain_id!r} != context {context.chain_id!r}",
            )
        self.storage = storage
        self.context = context

    def _run(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except ConsensusError:
            raise
        except (
            StorageBusyError,
            StorageUnavailableError,
            StorageNotFoundError,
            StorageConflictError,
            PydanticValidationError,
            ValueError,
            KeyError,
        ) as exc:
            raise _map_storage_error(exc) from exc

    def _to_storage_snapshot(self, view: LedgerSnapshotView) -> StorageLedgerSnapshot:
        accounts = {
            str(acc["address"]): AccountState(
                address=str(acc["address"]),
                balance=int(acc["balance"]),
                nonce=int(acc["nonce"]),
            )
            for acc in view.accounts
        }
        return StorageLedgerSnapshot(
            chain_id=self.context.chain_id,
            genesis_hash=self.context.genesis_hash,
            committed_height=view.committed_height,
            tip_hash=view.tip_hash,
            state_hash=view.state_hash,
            accounts=accounts,
        )

    def initialize_genesis(self, genesis_record: GenesisRecord) -> LedgerSnapshotView:
        return self._run(
            lambda: snapshot_view_from_any(self.storage.initialize_genesis(genesis_record))
        )

    def load_snapshot(self) -> LedgerSnapshotView:
        return self._run(lambda: snapshot_view_from_any(self.storage.load_snapshot()))

    def load_recovery_state(self) -> ConsensusRecoveryState:
        def _op() -> ConsensusRecoveryState:
            rec = self.storage.load_recovery_state()
            return ConsensusRecoveryState(
                snapshot=snapshot_view_from_any(rec.snapshot),
                pending_proposal=(
                    rec.pending_proposal.model_dump() if rec.pending_proposal is not None else None
                ),
                locked_block_hash=rec.locked_block_hash,
                own_prepare_vote=(
                    rec.own_prepare_vote.model_dump() if rec.own_prepare_vote is not None else None
                ),
                prepared_certificate=(
                    rec.prepared_certificate.model_dump()
                    if rec.prepared_certificate is not None
                    else None
                ),
                own_commit_vote=(
                    rec.own_commit_vote.model_dump() if rec.own_commit_vote is not None else None
                ),
            )

        return self._run(_op)

    def get_proposal(self, height: int) -> dict[str, Any] | None:
        return self._run(
            lambda: (
                prop.model_dump()
                if (prop := self.storage.get_proposal(height)) is not None
                else None
            )
        )

    def get_own_signed_vote(self, height: int, phase: VotePhase) -> dict[str, Any] | None:
        return self._run(
            lambda: (
                vote.model_dump()
                if (vote := self.storage.get_own_signed_vote(height, phase)) is not None
                else None
            )
        )

    def get_finalized(self, height: int) -> dict[str, Any] | None:
        return self._run(
            lambda: (
                finalized.model_dump()
                if (finalized := self.storage.get_finalized(height)) is not None
                else None
            )
        )

    def persist_leader_proposal(
        self, proposal: Mapping[str, Any], base: LedgerSnapshotView
    ) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            model = Proposal.model_validate(dict(proposal))
            base_snap = self._to_storage_snapshot(base)
            return self.storage.persist_leader_proposal(model, base_snap).model_dump()

        return self._run(_op)

    def persist_prepare(
        self,
        proposal: Mapping[str, Any],
        own_vote: Mapping[str, Any],
        base: LedgerSnapshotView,
    ) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            prop_model = Proposal.model_validate(dict(proposal))
            vote_model = Vote.model_validate(dict(own_vote))
            base_snap = self._to_storage_snapshot(base)
            return self.storage.persist_prepare(prop_model, vote_model, base_snap).model_dump()

        return self._run(_op)

    def persist_commit(
        self,
        prepared: Mapping[str, Any],
        own_vote: Mapping[str, Any],
        base: LedgerSnapshotView,
    ) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            cert_model = PreparedCertificate.model_validate(dict(prepared))
            vote_model = Vote.model_validate(dict(own_vote))
            base_snap = self._to_storage_snapshot(base)
            return self.storage.persist_commit(cert_model, vote_model, base_snap).model_dump()

        return self._run(_op)

    def save_equivocation_evidence(
        self, vote_a: Mapping[str, Any], vote_b: Mapping[str, Any]
    ) -> None:
        def _op() -> None:
            va = Vote.model_validate(dict(vote_a))
            vb = Vote.model_validate(dict(vote_b))
            self.storage.save_equivocation_evidence(va, vb)

        self._run(_op)

    def apply_committed_block(
        self,
        finalized: Mapping[str, Any],
        base: LedgerSnapshotView,
        execution_result: Any = None,
    ) -> str:
        def _op() -> str:
            fb_model = FinalizedBlock.model_validate(dict(finalized))
            base_snap = self._to_storage_snapshot(base)
            effective_exec = execution_result
            if effective_exec is None:
                effective_exec = validate_v1_block(
                    finalized["proposal"]["block"], base, self.context
                )
            storage_exec = execution_result_to_storage_dto(effective_exec)
            apply_res = self.storage.apply_committed_block(fb_model, base_snap, storage_exec)
            return apply_res.status

        return self._run(_op)
