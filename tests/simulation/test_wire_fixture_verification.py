"""Verification tests against public docs/fixtures/wire-v1.json (T10, T13, T14)."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

from src.consensus import (
    ConsensusChainContext,
    ConsensusEngine,
    ConsensusError,
    ConsensusRuntimeConfig,
    InMemoryConsensusStorage,
    build_certificate,
    validate_structural_block,
    verify_certificate,
    verify_proposal,
    verify_vote,
)
from src.consensus.types import TimerToken
from tests.simulation.transport import SimulationClock

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"


@pytest.fixture(scope="module")
def wire_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def wire_context(wire_fixture: dict) -> ConsensusChainContext:
    return ConsensusChainContext.from_genesis_record(wire_fixture["genesis_record"])


def test_wire_v1_fixture_verifies_proposal_votes_and_certificates(
    wire_fixture: dict, wire_context: ConsensusChainContext
) -> None:
    proposal = wire_fixture["finalized_block"]["proposal"]
    block_hash = proposal["block_hash"]

    verify_proposal(proposal, wire_context)

    for vote in wire_fixture["prepare_votes"]:
        verify_vote(vote, wire_context, expected_height=1, expected_phase="PREPARE")

    for vote in wire_fixture["commit_votes"]:
        verify_vote(vote, wire_context, expected_height=1, expected_phase="COMMIT")

    built_prep = build_certificate(
        wire_fixture["prepare_votes"],
        wire_context,
        height=1,
        phase="PREPARE",
        block_hash=block_hash,
    )
    assert built_prep == wire_fixture["prepared_certificate"]
    verify_certificate(built_prep, wire_context, height=1, phase="PREPARE", block_hash=block_hash)

    built_commit = build_certificate(
        wire_fixture["commit_votes"],
        wire_context,
        height=1,
        phase="COMMIT",
        block_hash=block_hash,
    )
    assert built_commit == wire_fixture["finalized_block"]["certificate"]
    verify_certificate(built_commit, wire_context, height=1, phase="COMMIT", block_hash=block_hash)


def test_t10_certificate_requires_at_least_three_distinct_validators(
    wire_fixture: dict, wire_context: ConsensusChainContext
) -> None:
    block_hash = wire_fixture["finalized_block"]["proposal"]["block_hash"]
    two_votes = wire_fixture["commit_votes"][:2]
    with pytest.raises(ConsensusError) as exc_info:
        build_certificate(two_votes, wire_context, height=1, phase="COMMIT", block_hash=block_hash)
    assert exc_info.value.code == "INVALID_CERTIFICATE"

    bad_cert = copy.deepcopy(wire_fixture["finalized_block"]["certificate"])
    del bad_cert["signatures"]["node3"]
    with pytest.raises(ConsensusError) as exc_info:
        verify_certificate(bad_cert, wire_context, height=1, phase="COMMIT", block_hash=block_hash)
    assert exc_info.value.code == "INVALID_CERTIFICATE"


def test_t13_rejects_unknown_sender_and_invalid_signature(
    wire_fixture: dict, wire_context: ConsensusChainContext
) -> None:
    block_hash = wire_fixture["finalized_block"]["proposal"]["block_hash"]

    unknown_sender_vote = copy.deepcopy(wire_fixture["prepare_votes"][1])
    unknown_sender_vote["sender_id"] = "node5"
    with pytest.raises(ConsensusError) as exc_info:
        verify_vote(unknown_sender_vote, wire_context, expected_height=1, expected_phase="PREPARE")
    assert exc_info.value.code == "UNAUTHORIZED_VALIDATOR"

    bad_sig_vote = copy.deepcopy(wire_fixture["prepare_votes"][1])
    bad_sig_vote["signature"] = "0" * 128
    with pytest.raises(ConsensusError) as exc_info:
        verify_vote(bad_sig_vote, wire_context, expected_height=1, expected_phase="PREPARE")
    assert exc_info.value.code == "INVALID_SIGNATURE"

    # Non-leader proposal sender must be rejected even if sender is in genesis.
    follower_proposal = copy.deepcopy(wire_fixture["finalized_block"]["proposal"])
    follower_proposal["sender_id"] = "node2"
    with pytest.raises(ConsensusError) as exc_info:
        verify_proposal(follower_proposal, wire_context)
    assert exc_info.value.code == "UNAUTHORIZED_VALIDATOR"

    # 4th signature invalid inside certificate must fail even though 3 others are valid.
    cert_4_bad = copy.deepcopy(wire_fixture["finalized_block"]["certificate"])
    cert_4_bad["signatures"]["node4"] = "0" * 128
    with pytest.raises(ConsensusError) as exc_info:
        verify_certificate(
            cert_4_bad, wire_context, height=1, phase="COMMIT", block_hash=block_hash
        )
    assert exc_info.value.code == "INVALID_CERTIFICATE"


def test_t14_rejects_cross_phase_chain_height_view_and_version_confusion(
    wire_fixture: dict, wire_context: ConsensusChainContext
) -> None:
    block_hash = wire_fixture["finalized_block"]["proposal"]["block_hash"]
    prepare_vote = wire_fixture["prepare_votes"][1]

    # Using a valid PREPARE vote in COMMIT phase must fail.
    with pytest.raises(ConsensusError) as exc_info:
        verify_vote(prepare_vote, wire_context, expected_height=1, expected_phase="COMMIT")
    assert exc_info.value.code == "CONTEXT_MISMATCH"

    # Using PreparedCertificate as CommitCertificate must fail domain verification.
    with pytest.raises(ConsensusError) as exc_info:
        verify_certificate(
            wire_fixture["prepared_certificate"],
            wire_context,
            height=1,
            phase="COMMIT",
            block_hash=block_hash,
        )
    assert exc_info.value.code == "INVALID_CERTIFICATE"

    # Mutating chain_id, view, protocol_version, or height must fail.
    for field, bad_val, expected_code in (
        ("chain_id", "other-chain", "CONTEXT_MISMATCH"),
        ("view", 1, "CONTEXT_MISMATCH"),
        ("protocol_version", 2, "CONTEXT_MISMATCH"),
        ("height", 2, "HEIGHT_AHEAD"),
    ):
        mutated = copy.deepcopy(prepare_vote)
        mutated[field] = bad_val
        with pytest.raises(ConsensusError) as exc_info:
            verify_vote(mutated, wire_context, expected_height=1, expected_phase="PREPARE")
        assert exc_info.value.code == expected_code


def test_proposal_tampered_attachment_fails_hash_check(
    wire_fixture: dict, wire_context: ConsensusChainContext
) -> None:
    tampered = copy.deepcopy(wire_fixture["finalized_block"]["proposal"])
    tampered["block"]["header"]["timestamp_ms"] += 1
    with pytest.raises(ConsensusError) as exc_info:
        verify_proposal(tampered, wire_context)
    assert exc_info.value.code == "INVALID_BLOCK"


def test_wire_v1_valid_transaction_and_accounts_commit_through_consensus_engine(
    wire_fixture: dict, wire_context: ConsensusChainContext
) -> None:
    """Verify ConsensusEngine handles real wire-v1 genesis accounts and signed tx block."""

    class NullTransport:
        def broadcast_proposal(self, proposal, *, is_retry: bool = False) -> None:
            pass

        def broadcast_vote(self, vote, *, is_retry: bool = False) -> None:
            pass

        def broadcast_finalized(self, finalized) -> None:
            pass

        def request_proposal(self, height: int) -> None:
            pass

        def schedule_timer(self, delay_s: float, token: TimerToken) -> None:
            pass

    storage = InMemoryConsensusStorage(wire_context)
    initial_snap = storage.load_snapshot()
    assert [dict(a) for a in initial_snap.accounts] == wire_fixture["genesis_record"]["genesis"][
        "accounts"
    ]

    if importlib.util.find_spec("src.core.execution") is not None:
        from src.core.execution import validate_block as core_validate_block

        validator = core_validate_block
    else:
        validator = validate_structural_block

    eng = ConsensusEngine(
        node_id="node1",
        private_key_hex=None,
        context=wire_context,
        storage=storage,
        transport=NullTransport(),
        clock=SimulationClock(),
        block_validator=validator,
        runtime=ConsensusRuntimeConfig(),
    )
    eng.start()

    finalized = wire_fixture["finalized_block"]
    res = eng.on_finalized(finalized, peer_id="node2")
    assert res.outcome == "applied"
    assert eng.committed_height == 1
    assert eng.tip_hash == finalized["proposal"]["block_hash"]
    assert (
        storage.load_snapshot().state_hash == finalized["proposal"]["block"]["header"]["state_hash"]
    )
