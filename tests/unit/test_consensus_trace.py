"""Unit and simulation tests for ConsensusTraceEvent, raw logging, and message counts (TV2-W5)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from src.consensus import (
    AsyncConsensusTransportAdapter,
    ConsensusChainContext,
    ConsensusRuntimeConfig,
    ConsensusState,
    ConsensusTraceEvent,
)
from src.network.config import ClusterConfig, NodeConfig, RuntimeTimeouts
from src.network.transport import HttpPeerTransport
from tests.simulation.transport import SimulationCluster, build_sample_block


def _parse_trace_logs(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    parsed: list[dict[str, object]] = []
    for record in caplog.records:
        if record.name != "src.consensus.engine":
            continue
        msg = record.getMessage()
        if msg.startswith("consensus_trace "):
            parsed.append(json.loads(msg.removeprefix("consensus_trace ")))
    return parsed


def test_consensus_trace_and_message_counts_reconcile_with_raw_logs_across_heights(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="src.consensus.engine")
    cluster = SimulationCluster(seed=501)
    traces: dict[str, list[ConsensusTraceEvent]] = {nid: [] for nid in cluster.engines}
    for nid, eng in cluster.engines.items():
        eng.set_trace_callback(traces[nid].append)

    cluster.start_all()

    for height in (1, 2):
        prev_hash = (
            cluster.context.genesis_hash if height == 1 else cluster.engines["node1"].tip_hash
        )
        block = build_sample_block(
            chain_id=cluster.context.chain_id,
            height=height,
            prev_hash=prev_hash,
            nonce=height,
        )
        cluster.engines["node1"].propose_block(block)
        cluster.run_messages_only()

    for nid, eng in cluster.engines.items():
        assert eng.committed_height == 2
        # VoteEventRecord is per-round and cleared on height advance, whereas
        # message_counts and raw trace logs preserve totals across all heights.
        assert eng.get_events() == []
        counts = eng.get_message_counts()
        assert counts["out_prepare"] == 2
        assert counts["out_commit"] == 2
        assert counts["out_finalized"] == 2
        assert counts["out_retry_prepare"] == 0
        assert counts["out_retry_commit"] == 0
        if nid == "node1":
            assert counts["out_propose"] == 2
        else:
            assert counts["out_propose"] == 0

    raw_logs = _parse_trace_logs(caplog)
    assert raw_logs, "Expected structured consensus_trace lines in src.consensus.engine logger"

    for nid, eng in cluster.engines.items():
        node_logs = [entry for entry in raw_logs if entry["node_id"] == nid]
        assert len(node_logs) == len(traces[nid])
        counts = eng.get_message_counts()
        for kind_upper, count_key in (
            ("PROPOSE", "out_propose"),
            ("PREPARE", "out_prepare"),
            ("COMMIT", "out_commit"),
            ("FINALIZED", "out_finalized"),
            ("REQ_PROPOSAL", "out_req_proposal"),
        ):
            out_events = [
                e for e in node_logs if e["direction"] == "OUT" and e["kind"] == kind_upper
            ]
            assert len(out_events) == counts[count_key]


def test_consensus_trace_records_retries_req_proposal_and_stalled_transitions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="src.consensus.engine")
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=1.0,
        prepare_timeout_s=0.5,
        commit_timeout_s=0.5,
        stalled_probe_interval_s=2.0,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    cluster = SimulationCluster(seed=502, runtime=runtime)
    cluster.offline_nodes.add("node1")
    cluster.start_all()

    cluster.run_until(1.2)
    assert cluster.engines["node2"].state == ConsensusState.LEADER_UNAVAILABLE
    assert cluster.engines["node2"].get_message_counts()["out_req_proposal"] >= 1

    raw_logs = _parse_trace_logs(caplog)
    assert any(
        e["node_id"] == "node2" and e["direction"] == "OUT" and e["kind"] == "REQ_PROPOSAL"
        for e in raw_logs
    )
    assert any(
        e["node_id"] == "node2"
        and e["direction"] == "INTERNAL"
        and e["state"] == "LEADER_UNAVAILABLE"
        for e in raw_logs
    )


def _make_test_cluster_config(cluster_sim: SimulationCluster, tmp_path: Path) -> ClusterConfig:
    return ClusterConfig(
        chain_id=cluster_sim.context.chain_id,
        leader_id="node1",
        quorum=3,
        genesis_status="generated",
        nodes={
            nid: NodeConfig(
                id=nid,
                host="127.0.0.1",
                port=8001 + idx,
                data_dir=tmp_path / "data" / nid,
                key_path=tmp_path / "keys" / f"{nid}.key",
                db_path=tmp_path / "data" / nid / "ledger.sqlite",
            )
            for idx, nid in enumerate(("node1", "node2", "node3", "node4"))
        },
        runtime=RuntimeTimeouts(),
    )


def test_network_adapter_tracks_outbound_dispatch_counts(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="src.consensus.network_adapter")
    cluster_sim = SimulationCluster(seed=503)
    cluster_cfg = _make_test_cluster_config(cluster_sim, tmp_path)

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/consensus/proposal":
            return httpx.Response(
                404,
                json={"detail": {"code": "PROPOSAL_NOT_FOUND", "message": "none"}},
            )
        port_to_nid = {8001 + i: f"node{i + 1}" for i in range(4)}
        peer_id = port_to_nid.get(request.url.port or 8002, "node2")
        return httpx.Response(
            200,
            json={"node_id": peer_id, "height": 1, "outcome": "accepted"},
        )

    async def _run() -> dict[str, int]:
        transport = httpx.MockTransport(_mock_handler)
        http = HttpPeerTransport("node2", cluster_cfg, transport=transport)
        adapter = AsyncConsensusTransportAdapter(
            node_id="node2",
            cluster_config=cluster_cfg,
            context=ConsensusChainContext.from_genesis_record(cluster_sim.genesis_record),
            http_transport=http,
        )
        block = build_sample_block(
            chain_id=cluster_sim.context.chain_id,
            height=1,
            prev_hash=cluster_sim.context.genesis_hash,
        )
        from src.consensus.verification import make_signed_proposal, make_signed_vote

        prop = make_signed_proposal(
            context=cluster_sim.context,
            block=block,
            private_key_hex=cluster_sim.private_keys["node1"],
        )
        vote = make_signed_vote(
            context=cluster_sim.context,
            height=1,
            phase="PREPARE",
            block_hash=block["block_hash"],
            sender_id="node2",
            private_key_hex=cluster_sim.private_keys["node2"],
        )
        adapter.broadcast_proposal(prop)
        adapter.broadcast_vote(vote, is_retry=True)
        adapter.request_proposal(1)
        await adapter.wait_idle(timeout_s=2.0)
        counts = adapter.get_dispatch_counts()
        await adapter.aclose()
        await http.aclose()
        return counts

    counts = asyncio.run(_run())
    assert counts["propose"] == 3
    assert counts["prepare"] == 3
    assert counts["retry_prepare"] == 3
    assert counts["req_proposal"] == 1
    assert any("consensus_dispatch" in rec.getMessage() for rec in caplog.records)


def test_network_adapter_skips_dispatch_counts_when_closed_or_without_loop(
    tmp_path: Path,
) -> None:
    from src.consensus.verification import build_certificate, make_signed_proposal, make_signed_vote

    cluster_sim = SimulationCluster(seed=504)
    cluster_cfg = _make_test_cluster_config(cluster_sim, tmp_path)
    context = ConsensusChainContext.from_genesis_record(cluster_sim.genesis_record)
    block = build_sample_block(
        chain_id=cluster_sim.context.chain_id,
        height=1,
        prev_hash=cluster_sim.context.genesis_hash,
    )
    prop = make_signed_proposal(
        context=cluster_sim.context,
        block=block,
        private_key_hex=cluster_sim.private_keys["node1"],
    )
    prepare_vote = make_signed_vote(
        context=cluster_sim.context,
        height=1,
        phase="PREPARE",
        block_hash=block["block_hash"],
        sender_id="node2",
        private_key_hex=cluster_sim.private_keys["node2"],
    )
    commit_votes = [
        make_signed_vote(
            context=cluster_sim.context,
            height=1,
            phase="COMMIT",
            block_hash=block["block_hash"],
            sender_id=nid,
            private_key_hex=cluster_sim.private_keys[nid],
        )
        for nid in ("node1", "node2", "node3")
    ]
    finalized = {
        "proposal": prop,
        "certificate": build_certificate(
            commit_votes,
            cluster_sim.context,
            height=1,
            phase="COMMIT",
            block_hash=block["block_hash"],
        ),
    }

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"node_id": "node1", "height": 1, "outcome": "accepted"})

    http = HttpPeerTransport("node2", cluster_cfg, transport=httpx.MockTransport(_ok_handler))
    adapter_no_loop = AsyncConsensusTransportAdapter(
        node_id="node2",
        cluster_config=cluster_cfg,
        context=context,
        http_transport=http,
    )
    # No running or attached event loop: dispatches are skipped and counts stay at 0.
    adapter_no_loop.broadcast_proposal(prop, is_retry=True)
    adapter_no_loop.broadcast_vote(prepare_vote, is_retry=True)
    adapter_no_loop.broadcast_finalized(finalized)
    adapter_no_loop.request_proposal(1)
    assert all(val == 0 for val in adapter_no_loop.get_dispatch_counts().values())

    async def _run_closed() -> dict[str, int]:
        try:
            adapter = AsyncConsensusTransportAdapter(
                node_id="node2",
                cluster_config=cluster_cfg,
                context=context,
                http_transport=http,
            )
            await adapter.aclose()
            adapter.broadcast_proposal(prop, is_retry=True)
            adapter.broadcast_vote(prepare_vote, is_retry=True)
            adapter.broadcast_finalized(finalized)
            adapter.request_proposal(1)
            return adapter.get_dispatch_counts()
        finally:
            await http.aclose()

    closed_counts = asyncio.run(_run_closed())
    assert all(val == 0 for val in closed_counts.values())


def test_consensus_trace_callback_exception_does_not_interrupt_consensus(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="src.consensus.engine")
    cluster = SimulationCluster(seed=505)

    def _boom(_event: ConsensusTraceEvent) -> None:
        raise RuntimeError("observer callback crashed")

    cluster.engines["node1"].set_trace_callback(_boom)
    cluster.start_all()

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=1,
    )
    cluster.engines["node1"].propose_block(block)
    cluster.run_messages_only()

    for eng in cluster.engines.values():
        assert eng.committed_height == 1

    counts = cluster.engines["node1"].get_message_counts()
    assert counts["out_propose"] == 1
    assert counts["out_prepare"] == 1
    assert counts["out_commit"] == 1
    assert counts["out_finalized"] == 1
    assert any("Consensus trace callback failed" in rec.getMessage() for rec in caplog.records)


def test_on_vote_in_safety_halt_emits_rejected_trace_and_halt_guards_sync() -> None:
    from src.consensus.errors import ConsensusError
    from src.consensus.verification import make_signed_vote

    cluster = SimulationCluster(seed=506)
    traces: list[ConsensusTraceEvent] = []
    eng2 = cluster.engines["node2"]
    eng2.set_trace_callback(traces.append)
    cluster.start_all()

    eng2.enter_safety_halt("CORRUPTED_LEDGER")
    assert eng2.state == ConsensusState.SAFETY_HALT
    # Entering or exiting syncing must never override SAFETY_HALT.
    assert eng2.enter_syncing(reason="BLOCK_SYNC") == ConsensusState.SAFETY_HALT
    assert eng2.state == ConsensusState.SAFETY_HALT
    eng2.exit_syncing(ConsensusState.WAIT_PROPOSAL, rearm_timer=True)
    assert eng2.state == ConsensusState.SAFETY_HALT

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=1,
    )
    vote = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="PREPARE",
        block_hash=block["block_hash"],
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )
    with pytest.raises(ConsensusError) as exc_info:
        eng2.on_vote(vote, expected_phase="PREPARE", peer_id="node3")
    assert exc_info.value.code == "NODE_HALTED"

    assert any(
        ev.kind == "STATE"
        and ev.direction == "INTERNAL"
        and ev.state == "SAFETY_HALT"
        and ev.reason == "CORRUPTED_LEDGER"
        for ev in traces
    )
    assert any(
        ev.kind == "PREPARE"
        and ev.direction == "IN"
        and ev.peer_id == "node3"
        and ev.sender_id == "node3"
        and ev.outcome == "rejected"
        and ev.reason == "NODE_HALTED"
        for ev in traces
    )


def test_sync_transitions_trace_and_rearm_aborted_round_timer() -> None:
    from src.consensus.verification import make_signed_proposal

    cluster = SimulationCluster(seed=507)
    traces: list[ConsensusTraceEvent] = []
    eng2 = cluster.engines["node2"]
    eng2.set_trace_callback(traces.append)
    cluster.start_all()

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=1,
    )
    prop = make_signed_proposal(
        context=cluster.context,
        block=block,
        private_key_hex=cluster.private_keys["node1"],
    )
    eng2.on_proposal(prop, peer_id="node1")
    assert eng2.state == ConsensusState.PREPARING

    prior = eng2.enter_syncing(reason="BLOCK_SYNC")
    assert prior == ConsensusState.PREPARING
    assert eng2.state == ConsensusState.SYNCING

    # Simulate round timer firing and getting discarded while SYNCING.
    cluster._queue.clear()
    eng2.exit_syncing(prior, reason="STORAGE_BUSY", rearm_timer=True)

    assert eng2.state == ConsensusState.PREPARING
    assert any(
        ev.kind == "TIMER"
        and ev.dst == "node2"
        and ev.payload.kind == "PREPARE"
        and ev.payload.height == 1
        for ev in cluster._queue
    )
    assert [ev.state for ev in traces if ev.kind == "STATE"][-2:] == ["SYNCING", "PREPARING"]


def test_start_preserves_safety_halt_once_halted() -> None:
    from src.consensus.errors import ConsensusError

    cluster = SimulationCluster(seed=508)
    eng2 = cluster.engines["node2"]
    cluster.start_all()

    eng2.enter_safety_halt("CONFLICTING_FINALIZED")
    with pytest.raises(ConsensusError) as exc_info:
        eng2.start()
    assert exc_info.value.code == "NODE_HALTED"
    assert eng2.state == ConsensusState.SAFETY_HALT


def test_rearm_active_timer_invalidates_stale_proposal_tokens() -> None:
    cluster = SimulationCluster(seed=509)
    eng2 = cluster.engines["node2"]
    cluster.start_all()

    initial_timers = [
        ev.payload for ev in cluster._queue if ev.kind == "TIMER" and ev.dst == "node2"
    ]
    assert len(initial_timers) == 1
    stale_token = initial_timers[0]

    prior = eng2.enter_syncing(reason="BLOCK_SYNC")
    eng2.exit_syncing(prior, reason="STORAGE_BUSY", rearm_timer=True)

    rearmed_timers = [
        ev.payload
        for ev in cluster._queue
        if ev.kind == "TIMER" and ev.dst == "node2" and ev.payload != stale_token
    ]
    assert len(rearmed_timers) == 1
    fresh_token = rearmed_timers[0]

    # Firing the pre-sync stale token must be ignored cleanly.
    eng2.on_timer(stale_token)
    assert eng2.state == ConsensusState.WAIT_PROPOSAL
    assert eng2.get_message_counts()["out_req_proposal"] == 0

    # Firing the re-armed token drives the round timeout normally.
    eng2.on_timer(fresh_token)
    assert eng2.state == ConsensusState.LEADER_UNAVAILABLE
    assert eng2.get_message_counts()["out_req_proposal"] == 1
