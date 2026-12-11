"""Pure verification and construction of proposals, votes, and certificates.

Aligned with docs/module-interfaces.md §2 and docs/wire-models.md §4, §6.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.consensus._wire import (
    SIGNED_CONTEXT_FIELDS,
    VIEW_FIXED,
    VOTE_PHASES,
    canonical_bytes,
    context_signing_bytes,
    is_hex64,
    is_hex128,
    is_valid_chain_id,
    is_valid_uint,
    sha256_hex,
    sign_message,
    verify_signature,
)
from src.consensus.errors import ConsensusError
from src.consensus.types import ConsensusChainContext, VotePhase

_PROPOSAL_FIELDS = (*SIGNED_CONTEXT_FIELDS, "signature", "block")
_VOTE_FIELDS = (*SIGNED_CONTEXT_FIELDS, "signature")
_CERT_FIELDS = ("protocol_version", "chain_id", "height", "view", "block_hash", "signatures")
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


def _require_exact_keys(obj: Any, expected: tuple[str, ...], label: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise ConsensusError("INVALID_REQUEST", f"{label} must be an object")
    expected_set = set(expected)
    actual_set = set(obj.keys())
    if actual_set != expected_set:
        missing = sorted(expected_set - actual_set)
        extra = sorted(str(k) for k in actual_set - expected_set)
        raise ConsensusError("INVALID_REQUEST", f"{label} missing={missing} extra={extra}")
    return obj


def _check_base_context(
    msg: Mapping[str, Any],
    context: ConsensusChainContext,
    *,
    label: str,
) -> None:
    if msg["protocol_version"] != context.protocol_version:
        raise ConsensusError(
            "CONTEXT_MISMATCH",
            f"{label} protocol_version {msg['protocol_version']!r} != {context.protocol_version}",
        )
    if not is_valid_chain_id(msg["chain_id"]) or msg["chain_id"] != context.chain_id:
        raise ConsensusError(
            "CONTEXT_MISMATCH",
            f"{label} chain_id {msg['chain_id']!r} != {context.chain_id!r}",
        )
    if type(msg["view"]) is not int or msg["view"] != VIEW_FIXED:
        raise ConsensusError("CONTEXT_MISMATCH", f"{label} view {msg['view']!r} != {VIEW_FIXED}")


def verify_proposal(proposal: Mapping[str, Any], context: ConsensusChainContext) -> dict[str, Any]:
    """Verify leader proposal envelope, context, attached block linkage, and signature."""
    checked = _require_exact_keys(proposal, _PROPOSAL_FIELDS, "proposal")
    _check_base_context(checked, context, label="proposal")

    if not is_valid_uint(checked["height"], minimum=1):
        raise ConsensusError("INVALID_REQUEST", "proposal height must be PositiveUInt")
    if checked["phase"] != "PROPOSE":
        raise ConsensusError(
            "CONTEXT_MISMATCH", f"proposal phase must be PROPOSE, got {checked['phase']!r}"
        )
    if not is_hex64(checked["block_hash"]):
        raise ConsensusError("INVALID_BLOCK", "proposal block_hash must be Hash32")

    sender_id = checked["sender_id"]
    if sender_id not in context.validators or sender_id != context.leader_id:
        raise ConsensusError(
            "UNAUTHORIZED_VALIDATOR",
            f"proposal sender_id {sender_id!r} must be fixed leader {context.leader_id!r}",
        )

    block = _require_exact_keys(checked["block"], _BLOCK_FIELDS, "proposal.block")
    header = _require_exact_keys(block["header"], _HEADER_FIELDS, "proposal.block.header")
    if not isinstance(block["transactions"], list):
        raise ConsensusError("INVALID_BLOCK", "proposal.block.transactions must be a list")

    if (
        header["protocol_version"] != checked["protocol_version"]
        or header["chain_id"] != checked["chain_id"]
        or header["height"] != checked["height"]
    ):
        raise ConsensusError(
            "CONTEXT_MISMATCH", "proposal envelope context differs from attached block header"
        )
    if header["proposer_id"] != context.leader_id:
        raise ConsensusError(
            "UNAUTHORIZED_VALIDATOR",
            f"block header proposer_id {header['proposer_id']!r} != {context.leader_id!r}",
        )
    if not is_hex64(block["block_hash"]) or block["block_hash"] != checked["block_hash"]:
        raise ConsensusError(
            "INVALID_BLOCK", "proposal block_hash does not match attached block.block_hash"
        )
    if sha256_hex(canonical_bytes(dict(header))) != block["block_hash"]:
        raise ConsensusError(
            "INVALID_BLOCK", "block_hash does not match SHA-256 of canonical header"
        )

    signature = checked["signature"]
    if not is_hex128(signature):
        raise ConsensusError("INVALID_SIGNATURE", "proposal signature must be Signature64")

    leader_pub = context.validators[context.leader_id]
    signing_payload = context_signing_bytes(checked)
    if not verify_signature(leader_pub, signing_payload, signature):
        raise ConsensusError("INVALID_SIGNATURE", "proposal leader signature verification failed")

    return dict(checked)


def verify_vote(
    vote: Mapping[str, Any],
    context: ConsensusChainContext,
    *,
    expected_height: int | None = None,
    expected_phase: VotePhase | None = None,
) -> dict[str, Any]:
    """Verify vote schema, context, validator authorization, and phase-domain Ed25519 signature."""
    checked = _require_exact_keys(vote, _VOTE_FIELDS, "vote")
    _check_base_context(checked, context, label="vote")

    if not is_valid_uint(checked["height"], minimum=1):
        raise ConsensusError("INVALID_REQUEST", "vote height must be PositiveUInt")
    if checked["phase"] not in VOTE_PHASES:
        raise ConsensusError(
            "CONTEXT_MISMATCH", f"vote phase must be PREPARE or COMMIT, got {checked['phase']!r}"
        )
    if expected_phase is not None and checked["phase"] != expected_phase:
        raise ConsensusError(
            "CONTEXT_MISMATCH",
            f"vote phase {checked['phase']!r} != expected {expected_phase!r}",
        )

    sender_id = checked["sender_id"]
    if sender_id not in context.validators:
        raise ConsensusError(
            "UNAUTHORIZED_VALIDATOR", f"vote sender_id {sender_id!r} is not in genesis validators"
        )

    if expected_height is not None and checked["height"] != expected_height:
        if checked["height"] > expected_height:
            raise ConsensusError(
                "HEIGHT_AHEAD",
                f"vote height {checked['height']} is ahead of expected {expected_height}",
            )
        raise ConsensusError(
            "CONTEXT_MISMATCH",
            f"vote height {checked['height']} != expected {expected_height}",
        )

    if not is_hex64(checked["block_hash"]):
        raise ConsensusError("INVALID_REQUEST", "vote block_hash must be Hash32")

    signature = checked["signature"]
    if not is_hex128(signature):
        raise ConsensusError("INVALID_SIGNATURE", "vote signature must be Signature64")

    pub_key = context.validators[sender_id]
    signing_payload = context_signing_bytes(checked)
    if not verify_signature(pub_key, signing_payload, signature):
        raise ConsensusError(
            "INVALID_SIGNATURE", f"vote signature verification failed for {sender_id}"
        )

    return dict(checked)


def build_certificate(
    votes: Sequence[Mapping[str, Any]],
    context: ConsensusChainContext,
    *,
    height: int,
    phase: VotePhase,
    block_hash: str,
) -> dict[str, Any]:
    """Assemble a PreparedCertificate or CommitCertificate from >= quorum valid votes."""
    if not is_valid_uint(height, minimum=1):
        raise ConsensusError("INVALID_REQUEST", "certificate height must be PositiveUInt")
    if phase not in VOTE_PHASES:
        raise ConsensusError("CONTEXT_MISMATCH", f"invalid certificate phase {phase!r}")
    if not is_hex64(block_hash):
        raise ConsensusError("INVALID_REQUEST", "certificate block_hash must be Hash32")

    signatures: dict[str, str] = {}
    for raw_vote in votes:
        vote = verify_vote(raw_vote, context, expected_height=height, expected_phase=phase)
        if vote["block_hash"] != block_hash:
            raise ConsensusError(
                "INVALID_CERTIFICATE",
                f"vote from {vote['sender_id']} has hash {vote['block_hash']} != {block_hash}",
            )
        sender_id = vote["sender_id"]
        if sender_id in signatures and signatures[sender_id] != vote["signature"]:
            raise ConsensusError("INVALID_CERTIFICATE", f"conflicting signatures for {sender_id}")
        signatures[sender_id] = vote["signature"]

    if len(signatures) < context.quorum:
        raise ConsensusError(
            "INVALID_CERTIFICATE",
            f"insufficient quorum: got {len(signatures)}, need {context.quorum}",
        )

    return {
        "protocol_version": context.protocol_version,
        "chain_id": context.chain_id,
        "height": height,
        "view": VIEW_FIXED,
        "block_hash": block_hash,
        "signatures": dict(sorted(signatures.items())),
    }


def verify_certificate(
    cert: Mapping[str, Any],
    context: ConsensusChainContext,
    *,
    height: int,
    phase: VotePhase,
    block_hash: str,
) -> dict[str, Any]:
    """Verify every signature and quorum requirement of a Prepared/Commit certificate."""
    checked = _require_exact_keys(cert, _CERT_FIELDS, "certificate")
    _check_base_context(checked, context, label="certificate")

    if phase not in VOTE_PHASES:
        raise ConsensusError("CONTEXT_MISMATCH", f"invalid expected certificate phase {phase!r}")
    if not is_valid_uint(checked["height"], minimum=1) or checked["height"] != height:
        raise ConsensusError(
            "CONTEXT_MISMATCH",
            f"certificate height {checked['height']!r} != expected {height}",
        )
    if not is_hex64(checked["block_hash"]) or checked["block_hash"] != block_hash:
        raise ConsensusError(
            "INVALID_CERTIFICATE",
            f"certificate block_hash {checked['block_hash']!r} != expected {block_hash!r}",
        )

    signatures = checked["signatures"]
    if not isinstance(signatures, Mapping):
        raise ConsensusError("INVALID_CERTIFICATE", "certificate signatures must be an object")
    if not (context.quorum <= len(signatures) <= len(context.validators)):
        raise ConsensusError(
            "INVALID_CERTIFICATE",
            (
                f"certificate signature count {len(signatures)} "
                f"outside [{context.quorum}, {len(context.validators)}]"
            ),
        )

    # Every present signature must be valid, even after quorum count is reached.
    for sender_id, signature in signatures.items():
        if sender_id not in context.validators:
            raise ConsensusError(
                "UNAUTHORIZED_VALIDATOR",
                f"certificate contains unknown signer {sender_id!r}",
            )
        if not is_hex128(signature):
            raise ConsensusError(
                "INVALID_CERTIFICATE",
                f"invalid signature format for {sender_id}",
            )
        reconstructed_vote = {
            "protocol_version": checked["protocol_version"],
            "chain_id": checked["chain_id"],
            "height": checked["height"],
            "view": checked["view"],
            "phase": phase,
            "block_hash": checked["block_hash"],
            "sender_id": sender_id,
        }
        payload = context_signing_bytes(reconstructed_vote)
        if not verify_signature(context.validators[sender_id], payload, signature):
            raise ConsensusError(
                "INVALID_CERTIFICATE",
                f"invalid {phase} signature in certificate for {sender_id}",
            )

    return dict(checked)


def make_signed_vote(
    *,
    context: ConsensusChainContext,
    height: int,
    phase: VotePhase,
    block_hash: str,
    sender_id: str,
    private_key_hex: str,
) -> dict[str, Any]:
    """Create and sign a domain-separated Vote message."""
    vote: dict[str, Any] = {
        "protocol_version": context.protocol_version,
        "chain_id": context.chain_id,
        "height": height,
        "view": VIEW_FIXED,
        "phase": phase,
        "block_hash": block_hash,
        "sender_id": sender_id,
    }
    vote["signature"] = sign_message(private_key_hex, context_signing_bytes(vote))
    return vote


def make_signed_proposal(
    *,
    context: ConsensusChainContext,
    block: Mapping[str, Any],
    private_key_hex: str,
) -> dict[str, Any]:
    """Create and sign a leader Proposal envelope over SignedContext."""
    header = block["header"]
    envelope: dict[str, Any] = {
        "protocol_version": context.protocol_version,
        "chain_id": context.chain_id,
        "height": header["height"],
        "view": VIEW_FIXED,
        "phase": "PROPOSE",
        "block_hash": block["block_hash"],
        "sender_id": context.leader_id,
    }
    envelope["signature"] = sign_message(private_key_hex, context_signing_bytes(envelope))
    envelope["block"] = dict(block)
    return envelope
