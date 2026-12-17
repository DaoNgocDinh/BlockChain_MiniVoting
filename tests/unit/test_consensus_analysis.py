"""Tests verifying W5 consensus message-count analysis & raw-log reconciliation."""

from __future__ import annotations

from pathlib import Path

from experiments.consensus_analysis import (
    theoretical_round_messages,
    write_consensus_analysis_artifacts,
)


def test_theoretical_round_messages_baseline_and_follower_offline() -> None:
    full = theoretical_round_messages(n_total=4, n_online=4)
    assert full["propose_http_sent"] == 3
    assert full["prepare_http_sent"] == 12
    assert full["commit_http_sent"] == 12
    assert full["finalized_http_sent"] == 12

    three = theoretical_round_messages(n_total=4, n_online=3)
    assert three["propose_http_sent"] == 3
    assert three["propose_http_delivered"] == 2
    assert three["prepare_http_sent"] == 9
    assert three["prepare_http_delivered"] == 6

    down = theoretical_round_messages(n_total=4, n_online=3, leader_online=False)
    assert down["propose_http_sent"] == 0


def test_consensus_analysis_pipeline_reconciles_all_scenarios_with_raw_logs(
    tmp_path: Path,
) -> None:
    summary = write_consensus_analysis_artifacts(tmp_path / "w5-analysis")
    assert summary["all_reconciled"] is True
    assert summary["zero_fork_violations"] is True
    assert len(summary["simulation_scenarios"]) == 8
    assert len(summary["live_scenarios"]) == 7

    sim_by_name = {item["scenario"]: item for item in summary["simulation_scenarios"]}
    live_by_name = {item["scenario"]: item for item in summary["live_scenarios"]}
    assert sim_by_name["S5_partition_2_2_heal"]["committed_heights"] == {
        "node1": 1,
        "node2": 1,
        "node3": 1,
        "node4": 1,
    }
    assert sim_by_name["S7_leader_offline_stall"]["committed_heights"] == {
        "node1": 0,
        "node2": 0,
        "node3": 0,
        "node4": 0,
    }
    assert live_by_name["L7_partition_2_2_heal"]["committed_heights"] == {
        "node1": 1,
        "node2": 1,
        "node3": 1,
        "node4": 1,
    }
    assert live_by_name["L6_leader_offline_stall"]["committed_heights"] == {
        "node1": 0,
        "node2": 0,
        "node3": 0,
        "node4": 0,
    }

    for name in (
        "metadata.json",
        "summary.json",
        "message_counts.csv",
        "timeline.csv",
        "raw_events.jsonl",
    ):
        assert (tmp_path / "w5-analysis" / name).is_file()
