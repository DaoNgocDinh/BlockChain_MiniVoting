"""Transaction, block, genesis, canonical bytes, signatures and state. Owner: TV1."""

from src.core.canonical import canonical_bytes, parse_strict_json, sha256_hex, signing_bytes
from src.core.execution import (
    ChainContext,
    ExecutionResult,
    LedgerSnapshot,
    build_block,
    execute_block,
    validate_block,
    verify_transaction,
)
from src.core.genesis import compute_genesis_hash, validate_genesis, validate_genesis_record
from src.core.mempool import AdmissionResult, Mempool
from src.core.models import (
    compute_block_hash,
    compute_state_hash,
    compute_tx_id,
    compute_tx_list_hash,
    hash_transaction,
    signed_context,
    validate_block_shape,
    validate_transaction,
)
from src.core.primitives import ValidationError, api_error_code
from src.core.recovery import ReplayReport, replay_chain, verify_snapshot_integrity
from src.core.signing import (
    build_signed_transaction,
    context_signing_bytes,
    sign_message,
    transaction_signing_bytes,
    verify_signature,
)
from src.core.workload import (
    InvalidSample,
    WorkloadBundle,
    classify_benchmark_outcome,
    generate_invalid_samples,
    generate_valid_workload,
    verify_accounts_match_expected,
)

__all__ = [
    "AdmissionResult",
    "ChainContext",
    "ExecutionResult",
    "InvalidSample",
    "LedgerSnapshot",
    "Mempool",
    "ReplayReport",
    "ValidationError",
    "WorkloadBundle",
    "api_error_code",
    "build_block",
    "build_signed_transaction",
    "canonical_bytes",
    "classify_benchmark_outcome",
    "compute_block_hash",
    "compute_genesis_hash",
    "compute_state_hash",
    "compute_tx_id",
    "compute_tx_list_hash",
    "context_signing_bytes",
    "execute_block",
    "generate_invalid_samples",
    "generate_valid_workload",
    "hash_transaction",
    "parse_strict_json",
    "replay_chain",
    "sha256_hex",
    "sign_message",
    "signed_context",
    "signing_bytes",
    "transaction_signing_bytes",
    "validate_block",
    "validate_block_shape",
    "validate_genesis",
    "validate_genesis_record",
    "validate_transaction",
    "verify_accounts_match_expected",
    "verify_signature",
    "verify_snapshot_integrity",
    "verify_transaction",
]
