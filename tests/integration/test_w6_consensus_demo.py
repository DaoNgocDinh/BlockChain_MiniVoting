"""Integration tests for the reproducible TV2-W6 quorum & fault demo runner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from src.consensus import ConsensusChainContext, verify_certificate


def test_w6_consensus_demo_runner_proves_quorum_duplicates_and_leader_faults() -> None:
    from scripts.w6_consensus_demo import run_w6_demo

    report = run_w6_demo(seed=6101)

    assert report["seed"] == 6101
    assert report["protocol_version"] == 1
    assert report["quorum"] == 3
    assert report["leader_id"] == "node1"
    assert report["public_only"] is True

    # 1. 2 votes wait -> 3 votes commit with real verified CommitCertificate & log reconciliation.
    q_demo = report["scenarios"]["quorum_wait_then_commit"]
    assert q_demo["before_quorum"]["committed_height"] == 0
    assert q_demo["before_quorum"]["consensus_state"] == "PREPARING"
    assert q_demo["before_quorum"]["prepare_count"] == 2
    assert q_demo["before_quorum"]["commit_count"] == 0
    assert q_demo["before_quorum"]["alice_balance"] == 100_000

    assert q_demo["after_quorum"]["committed_heights"] == {"node1": 1, "node2": 1, "node3": 1}
    assert len(q_demo["after_quorum"]["block_hashes"]) == 1
    assert len(q_demo["after_quorum"]["state_hashes"]) == 1
    assert q_demo["after_quorum"]["alice_balance"] == 99_975
    assert q_demo["after_quorum"]["bob_balance"] == 25
    assert len(q_demo["after_quorum"]["certificate_signers"]) == 3
    assert q_demo["after_quorum"]["metrics_reconciled"] is True
    assert q_demo["after_quorum"]["raw_trace_count"] > 0
    assert q_demo["after_quorum"]["raw_dispatch_count"] > 0

    ctx = ConsensusChainContext.from_genesis_record(q_demo["genesis_record"])
    verified_cert = verify_certificate(
        q_demo["after_quorum"]["certificate"],
        ctx,
        height=1,
        phase="COMMIT",
        block_hash=q_demo["after_quorum"]["block_hash"],
    )
    assert len(verified_cert["signatures"]) == 3

    # 2. Duplicate (100x), forged/unauthorized votes, and follower equivocation (T12/T13/T17).
    dup_demo = report["scenarios"]["duplicate_and_forged_votes"]
    assert dup_demo["forged_signature_status"] == 422
    assert dup_demo["forged_signature_code"] == "INVALID_SIGNATURE"
    assert dup_demo["unauthorized_sender_status"] == 422
    assert dup_demo["duplicate_requests_sent"] == 100
    assert dup_demo["duplicate_responses_ok"] == 100
    assert dup_demo["prepare_count_after_100_duplicates"] == 2
    assert dup_demo["equivocation_conflict_status"] == 409
    assert dup_demo["equivocation_conflict_code"] == "VOTE_CONFLICT"
    assert dup_demo["equivocation_reverse_order_status"] == 409
    assert dup_demo["equivocation_persisted_nodes"] == ["node1", "node2"]
    assert "node4" not in dup_demo["honest_commit_signers"]
    assert len(dup_demo["honest_commit_signers"]) == 3
    assert dup_demo["honest_committed_heights"] == {"node1": 1, "node2": 1, "node3": 1}

    # 3. Fixed leader offline -> LEADER_UNAVAILABLE + unauthorized proposal rejected (T19).
    offline_demo = report["scenarios"]["leader_offline_stall"]
    assert offline_demo["follower_states"] == {
        "node2": "LEADER_UNAVAILABLE",
        "node3": "LEADER_UNAVAILABLE",
        "node4": "LEADER_UNAVAILABLE",
    }
    assert offline_demo["unauthorized_proposal_status"] == 422
    assert offline_demo["unauthorized_proposal_code"] == "UNAUTHORIZED_VALIDATOR"
    assert offline_demo["committed_heights"] == {
        "node1": 0,
        "node2": 0,
        "node3": 0,
        "node4": 0,
    }
    assert offline_demo["req_proposal_trace_count"] >= 3

    # 4. Leader equivocation -> 2-2 lock split, ProposalEquivocationEvidence, STALLED (T16).
    split_demo = report["scenarios"]["leader_equivocation_split"]
    assert split_demo["conflict_status_codes"] == [409, 409]
    assert split_demo["proposal_equivocation_nodes"] == ["node2", "node3"]
    assert len(set(split_demo["locked_hashes"].values())) == 2
    assert split_demo["final_states"] == {
        "node1": "STALLED",
        "node2": "STALLED",
        "node3": "STALLED",
        "node4": "STALLED",
    }
    assert split_demo["committed_heights"] == {
        "node1": 0,
        "node2": 0,
        "node3": 0,
        "node4": 0,
    }
    assert split_demo["fork_count"] == 0
    assert split_demo["unexpected_commits"] == 0


def test_w6_consensus_demo_cli_writes_clean_json(tmp_path: Path) -> None:
    out_path = tmp_path / "w6-demo.json"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/w6_consensus_demo.py",
            "--seed",
            "6102",
            "--output",
            str(out_path),
            "--quiet",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_path.exists()
    raw = out_path.read_text(encoding="utf-8")
    payload: dict[str, Any] = json.loads(raw)
    assert payload["seed"] == 6102
    assert payload["public_only"] is True
    assert "private_key" not in raw.lower()
