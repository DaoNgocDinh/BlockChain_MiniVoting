"""Consensus message-count analysis, raw-log reconciliation, and W5 scenarios (TV2-W5).

Runs both deterministic `SimulationCluster` experiments and real 4-node SQLite +
FastAPI/HTTPX consensus scenarios, capturing Python `logging` output from
`src.consensus.engine` and `src.consensus.network_adapter` and reconciling every
`GET /metrics` (`PeerCounters`) counter against raw logs and theoretical formulas.

Usage (repository root):
    .\\.venv\\Scripts\\python.exe experiments/consensus_analysis.py
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import platform
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api.app import create_app  # noqa: E402
from src.api.runtime import NodeRuntime  # noqa: E402
from src.api.schemas import NodeId  # noqa: E402
from src.consensus import (  # noqa: E402
    ConsensusNodeService,
    ConsensusRuntimeConfig,
    ConsensusState,
    make_signed_vote,
)
from src.consensus._wire import (  # noqa: E402
    NODE_IDS,
    PROTOCOL_VERSION,
    canonical_bytes,
    public_key_from_private_hex,
    sha256_hex,
    sign_message,
    signing_bytes,
)
from src.network import ClusterConfig, HttpPeerTransport, load_cluster_config  # noqa: E402
from src.storage import NodeStorage  # noqa: E402
from tests.simulation.transport import SimulationCluster, build_sample_block  # noqa: E402

MESSAGE_KINDS: tuple[str, ...] = ("propose", "prepare", "commit", "finalized")


def theoretical_round_messages(
    n_total: int = 4,
    n_online: int = 4,
    *,
    leader_online: bool = True,
    commit_senders: int | None = None,
) -> dict[str, int]:
    """Return expected 1-round message counts without retries for an n_total-node cluster."""
    if not leader_online or n_online < 1:
        return {
            "propose_broadcasts": 0,
            "propose_http_sent": 0,
            "propose_http_delivered": 0,
            "prepare_broadcasts": 0,
            "prepare_http_sent": 0,
            "prepare_http_delivered": 0,
            "commit_broadcasts": 0,
            "commit_http_sent": 0,
            "commit_http_delivered": 0,
            "finalized_broadcasts": 0,
            "finalized_http_sent": 0,
            "finalized_http_delivered": 0,
        }

    peers_per_node = n_total - 1
    online_peer_targets = n_online - 1
    effective_commit_senders = n_online if commit_senders is None else commit_senders
    return {
        "propose_broadcasts": 1,
        "propose_http_sent": peers_per_node,
        "propose_http_delivered": online_peer_targets,
        "prepare_broadcasts": n_online,
        "prepare_http_sent": n_online * peers_per_node,
        "prepare_http_delivered": n_online * online_peer_targets,
        "commit_broadcasts": effective_commit_senders,
        "commit_http_sent": effective_commit_senders * peers_per_node,
        "commit_http_delivered": effective_commit_senders * online_peer_targets,
        "finalized_broadcasts": n_online,
        "finalized_http_sent": n_online * peers_per_node,
        "finalized_http_delivered": n_online * online_peer_targets,
    }


class _RawConsensusLogCapture(logging.Handler):
    """Captures structured `consensus_trace` and `consensus_dispatch` raw log lines."""

    def __init__(self, scenario: str) -> None:
        super().__init__(level=logging.INFO)
        self.scenario = scenario
        self.traces: list[dict[str, Any]] = []
        self.dispatches: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if record.name == "src.consensus.engine" and msg.startswith("consensus_trace "):
            payload = json.loads(msg.removeprefix("consensus_trace "))
            payload["scenario"] = self.scenario
            payload["logger"] = record.name
            self.traces.append(payload)
        elif record.name == "src.consensus.network_adapter" and msg.startswith(
            "consensus_dispatch "
        ):
            payload = json.loads(msg.removeprefix("consensus_dispatch "))
            payload["scenario"] = self.scenario
            payload["logger"] = record.name
            self.dispatches.append(payload)


def _attach_log_capture(scenario: str) -> tuple[_RawConsensusLogCapture, Callable[[], None]]:
    capture = _RawConsensusLogCapture(scenario)
    engine_logger = logging.getLogger("src.consensus.engine")
    adapter_logger = logging.getLogger("src.consensus.network_adapter")
    prev_engine_level = engine_logger.level
    prev_adapter_level = adapter_logger.level
    engine_logger.setLevel(logging.INFO)
    adapter_logger.setLevel(logging.INFO)
    engine_logger.addHandler(capture)
    adapter_logger.addHandler(capture)

    def _detach() -> None:
        engine_logger.removeHandler(capture)
        adapter_logger.removeHandler(capture)
        engine_logger.setLevel(prev_engine_level)
        adapter_logger.setLevel(prev_adapter_level)

    return capture, _detach


def reconcile_live_metrics_with_raw_logs(
    metrics_by_node: dict[str, dict[str, Any]],
    traces: list[dict[str, Any]],
    dispatches: list[dict[str, Any]],
) -> dict[str, Any]:
    """Reconcile `GET /metrics` PeerCounters against raw engine/dispatch log records."""
    mismatches: list[dict[str, Any]] = []
    per_node: dict[str, dict[str, dict[str, int | bool]]] = {}

    for nid in NODE_IDS:
        node_metrics = metrics_by_node[nid]["peer"]
        node_traces = [item for item in traces if item["node_id"] == nid]
        node_dispatches = [item for item in dispatches if item["node_id"] == nid]
        per_node[nid] = {}

        for kind in MESSAGE_KINDS:
            kind_upper = kind.upper()
            m_kind = node_metrics[kind]

            raw_out_broadcasts = sum(
                1
                for item in node_traces
                if item["direction"] == "OUT" and item["kind"] == kind_upper
            )
            raw_out_retries = sum(
                1
                for item in node_traces
                if item["direction"] == "OUT" and item["kind"] == kind_upper and item["is_retry"]
            )
            raw_dispatch_sent = sum(1 for item in node_dispatches if item["action"] == kind)
            raw_dispatch_retry = sum(
                1 for item in node_dispatches if item["action"] == kind and item["is_retry"]
            )
            raw_dispatch_sent_bytes = sum(
                int(item["sent_bytes"]) for item in node_dispatches if item["action"] == kind
            )
            # Direct HTTP `/peer/*` deliveries invoke ConsensusPeerIngress with peer_id=None.
            raw_in_http = sum(
                1
                for item in node_traces
                if item["direction"] == "IN"
                and item["kind"] == kind_upper
                and item["peer_id"] is None
            )

            matched = (
                int(m_kind["sent"]) == raw_dispatch_sent == raw_out_broadcasts * 3
                and int(m_kind["retry_sent"]) == raw_dispatch_retry == raw_out_retries * 3
                and int(m_kind["sent_bytes"]) == raw_dispatch_sent_bytes
                and int(m_kind["received"]) == raw_in_http
            )
            if not matched:
                mismatches.append(
                    {
                        "node_id": nid,
                        "kind": kind,
                        "metrics": dict(m_kind),
                        "raw_out_broadcasts": raw_out_broadcasts,
                        "raw_out_retries": raw_out_retries,
                        "raw_dispatch_sent": raw_dispatch_sent,
                        "raw_dispatch_retry": raw_dispatch_retry,
                        "raw_dispatch_sent_bytes": raw_dispatch_sent_bytes,
                        "raw_in_http": raw_in_http,
                    }
                )
            per_node[nid][kind] = {
                "metrics_sent": int(m_kind["sent"]),
                "metrics_received": int(m_kind["received"]),
                "metrics_retry_sent": int(m_kind["retry_sent"]),
                "metrics_sent_bytes": int(m_kind["sent_bytes"]),
                "metrics_received_bytes": int(m_kind["received_bytes"]),
                "raw_out_broadcasts": raw_out_broadcasts,
                "raw_dispatch_sent": raw_dispatch_sent,
                "raw_dispatch_retry": raw_dispatch_retry,
                "raw_in_http": raw_in_http,
                "reconciled": matched,
            }

    return {
        "reconciled": len(mismatches) == 0,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "req_proposal_engine_out": sum(
            1 for item in traces if item["direction"] == "OUT" and item["kind"] == "REQ_PROPOSAL"
        ),
        "req_proposal_dispatched": sum(
            1 for item in dispatches if item["action"] == "req_proposal"
        ),
        "per_node": per_node,
    }


def _make_signed_tx(
    *,
    chain_id: str,
    sender_private_key_hex: str,
    recipient: str,
    amount: int,
    nonce: int,
) -> dict[str, Any]:
    sender_pub = public_key_from_private_hex(sender_private_key_hex)
    sender = sha256_hex(bytes.fromhex(sender_pub))
    fields: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": chain_id,
        "sender_public_key": sender_pub,
        "sender": sender,
        "recipient": recipient,
        "amount": amount,
        "nonce": nonce,
    }
    tx_id = sha256_hex(canonical_bytes(fields))
    sig = sign_message(sender_private_key_hex, signing_bytes("TX", fields))
    return {**fields, "tx_id": tx_id, "signature": sig}


def _build_genesis(
    chain_id: str,
    validator_keys: dict[str, str],
    accounts: list[dict[str, Any]],
) -> dict[str, Any]:
    ordered_accounts = sorted(accounts, key=lambda item: item["address"])
    genesis: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": chain_id,
        "height": 0,
        "prev_hash": "0" * 64,
        "validators": [
            {"node_id": nid, "public_key": public_key_from_private_hex(validator_keys[nid])}
            for nid in NODE_IDS
        ],
        "leader_id": "node1",
        "quorum": 3,
        "accounts": ordered_accounts,
        "max_block_bytes": 262144,
        "max_transactions_per_block": 128,
    }
    return {"genesis": genesis, "genesis_hash": sha256_hex(canonical_bytes(genesis))}


class _DelayFaultRouter(httpx.AsyncBaseTransport):
    """In-process multi-node ASGI router with deterministic seeded link delay & fault controls."""

    def __init__(self, port_to_node: dict[int, NodeId], *, seed: int) -> None:
        self._port_to_app: dict[int, httpx.ASGITransport] = {}
        self._port_to_node = port_to_node
        self._rng = random.Random(seed)
        self.offline_nodes: set[NodeId] = set()
        self.blocked_links: set[tuple[NodeId, NodeId]] = set()
        self.delay_range_s: tuple[float, float] = (0.0, 0.0)

    def register_app(self, port: int, app: Any) -> None:
        self._port_to_app[port] = httpx.ASGITransport(app=app)

    def transport_for(self, src_node: NodeId) -> httpx.AsyncBaseTransport:
        router = self

        class _Bound(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                return await router.dispatch(src_node, request)

        return _Bound()

    def set_partition(self, group_a: set[NodeId], group_b: set[NodeId]) -> None:
        for a in group_a:
            for b in group_b:
                self.blocked_links.add((a, b))
                self.blocked_links.add((b, a))

    def heal_partition(self) -> None:
        self.blocked_links.clear()

    async def dispatch(self, src_node: NodeId | None, request: httpx.Request) -> httpx.Response:
        port = request.url.port
        assert port is not None
        dst_node = self._port_to_node[port]
        if (
            (src_node is not None and src_node in self.offline_nodes)
            or dst_node in self.offline_nodes
            or port not in self._port_to_app
        ):
            raise httpx.ConnectError(f"Node {dst_node} offline", request=request)
        if src_node is not None and (src_node, dst_node) in self.blocked_links:
            raise httpx.ConnectError(f"Partitioned {src_node}->{dst_node}", request=request)
        lo, hi = self.delay_range_s
        if hi > 0:
            await asyncio.sleep(self._rng.uniform(lo, hi))
        return await self._port_to_app[port].handle_async_request(request)


@dataclass
class _LiveCluster:
    cluster_cfg: ClusterConfig
    genesis_record: dict[str, Any]
    validator_keys: dict[str, str]
    router: _DelayFaultRouter
    storages: dict[NodeId, NodeStorage]
    transports: dict[NodeId, HttpPeerTransport]
    runtimes: dict[NodeId, NodeRuntime]
    services: dict[NodeId, ConsensusNodeService]
    apps: dict[NodeId, Any]

    def start_all(self, *, only: tuple[NodeId, ...] = NODE_IDS) -> None:
        loop = asyncio.get_running_loop()
        for nid in only:
            self.runtimes[nid].start(loop)

    async def fetch_metrics_all(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for nid in NODE_IDS:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.apps[nid]),
                base_url=self.cluster_cfg.get_node(nid).base_url,
            ) as client:
                resp = await client.get("/metrics")
                resp.raise_for_status()
                out[nid] = resp.json()
        return out

    async def aclose(self) -> None:
        for rt in self.runtimes.values():
            await rt.aclose()


def _build_live_cluster(
    root: Path,
    *,
    chain_id: str,
    seed: int,
    runtime: ConsensusRuntimeConfig,
    base_port: int = 8301,
) -> tuple[_LiveCluster, str, str, str]:
    validator_keys = {f"node{i}": f"{100 + i:064x}" for i in range(1, 5)}
    alice_priv = f"{201:064x}"
    bob_priv = f"{202:064x}"
    alice_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(alice_priv)))
    bob_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(bob_priv)))
    genesis_record = _build_genesis(
        chain_id,
        validator_keys,
        [
            {"address": alice_addr, "balance": 100_000, "nonce": 0},
            {"address": bob_addr, "balance": 0, "nonce": 0},
        ],
    )
    cfg_path = root / "config" / "nodes.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_payload = {
        "chain_id": chain_id,
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "generated",
        "runtime": {
            "peer_request_timeout_s": 0.5,
            "proposal_timeout_s": runtime.proposal_timeout_s,
            "prepare_timeout_s": runtime.prepare_timeout_s,
            "commit_timeout_s": runtime.commit_timeout_s,
            "stalled_probe_interval_s": runtime.stalled_probe_interval_s,
            "stalled_probe_jitter_s": runtime.stalled_probe_jitter_s,
        },
        "nodes": [
            {
                "id": f"node{i}",
                "host": "127.0.0.1",
                "port": base_port + i - 1,
                "data_dir": f"data/node{i}",
                "key_path": f"keys/node{i}.key",
            }
            for i in range(1, 5)
        ],
    }
    cfg_path.write_text(json.dumps(cfg_payload), encoding="utf-8")
    cluster_cfg = load_cluster_config(cfg_path)
    port_to_node: dict[int, NodeId] = {
        cluster_cfg.get_node(nid).port: nid  # type: ignore[misc]
        for nid in NODE_IDS
    }
    router = _DelayFaultRouter(port_to_node, seed=seed)

    storages: dict[NodeId, NodeStorage] = {}
    transports: dict[NodeId, HttpPeerTransport] = {}
    runtimes: dict[NodeId, NodeRuntime] = {}
    services: dict[NodeId, ConsensusNodeService] = {}
    apps: dict[NodeId, Any] = {}
    for nid in NODE_IDS:
        node_cfg = cluster_cfg.get_node(nid)
        storage = NodeStorage(node_cfg.db_path, chain_id=chain_id, busy_timeout_ms=2000)
        http_transport = HttpPeerTransport(
            nid,  # type: ignore[arg-type]
            cluster_cfg,
            transport=router.transport_for(nid),  # type: ignore[arg-type]
        )
        node_rt = NodeRuntime.create(
            node_id=nid,  # type: ignore[arg-type]
            private_key_hex=validator_keys[nid],
            genesis_record=genesis_record,
            cluster_config=cluster_cfg,
            storage=storage,
            http_transport=http_transport,
        )
        node_rt.consensus.engine.runtime = runtime
        app = create_app(
            node_id=nid,
            config_path=cfg_path,
            runtime=node_rt,
        )
        storages[nid] = storage  # type: ignore[index]
        transports[nid] = http_transport  # type: ignore[index]
        runtimes[nid] = node_rt  # type: ignore[index]
        services[nid] = node_rt.consensus  # type: ignore[index]
        apps[nid] = app  # type: ignore[index]
        router.register_app(node_cfg.port, app)

    return (
        _LiveCluster(
            cluster_cfg=cluster_cfg,
            genesis_record=genesis_record,
            validator_keys=validator_keys,
            router=router,
            storages=storages,
            transports=transports,
            runtimes=runtimes,
            services=services,
            apps=apps,
        ),
        alice_priv,
        bob_addr,
        chain_id,
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out after {timeout_s:.2f}s waiting for condition")


def _check_safety_invariants(
    snaps: dict[str, Any],
    storages: dict[str, NodeStorage],
    *,
    expected_nodes: tuple[NodeId, ...],
) -> tuple[int, int]:
    """Count (fork_violations, state_divergence) across honest online nodes at common heights."""
    min_h = min(snaps[nid].committed_height for nid in expected_nodes)
    forks = 0
    divergences = 0
    for h in range(1, min_h + 1):
        hashes = {
            storages[nid].get_block_record(h).proposal.block_hash  # type: ignore[union-attr]
            for nid in expected_nodes
        }
        state_hashes = {
            storages[nid].get_block_record(h).proposal.block.header.state_hash  # type: ignore[union-attr]
            for nid in expected_nodes
        }
        if len(hashes) > 1:
            forks += 1
        if len(state_hashes) > 1:
            divergences += 1
    return forks, divergences


def run_simulation_scenarios() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run deterministic SimulationCluster W5 scenarios and return (summaries, traces)."""
    summaries: list[dict[str, Any]] = []
    all_traces: list[dict[str, Any]] = []

    configs: list[tuple[str, int, dict[str, Any]]] = [
        ("S1_normal_1block", 4101, {"heights": 1, "delay_range_s": (0.01, 0.03), "mode": "normal"}),
        (
            "S2_normal_5blocks",
            4102,
            {"heights": 5, "delay_range_s": (0.01, 0.03), "mode": "normal"},
        ),
        (
            "S3_delay_100_300ms",
            4103,
            {"heights": 1, "delay_range_s": (0.10, 0.30), "mode": "normal"},
        ),
        (
            "S4_follower_offline",
            4104,
            {"heights": 1, "delay_range_s": (0.01, 0.03), "mode": "follower_offline"},
        ),
        (
            "S5_partition_2_2_heal",
            4105,
            {"heights": 1, "delay_range_s": (0.01, 0.03), "mode": "partition_2_2_heal"},
        ),
        (
            "S6_follower_equivocation",
            4106,
            {"heights": 1, "delay_range_s": (0.01, 0.03), "mode": "follower_equivocation"},
        ),
        (
            "S7_leader_offline_stall",
            4107,
            {"heights": 1, "delay_range_s": (0.01, 0.03), "mode": "leader_offline"},
        ),
        (
            "S8_leader_equivocation_split",
            4108,
            {"heights": 1, "delay_range_s": (0.01, 0.03), "mode": "leader_equivocation"},
        ),
    ]

    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=5.0,
        prepare_timeout_s=2.0,
        commit_timeout_s=2.0,
        stalled_probe_interval_s=10.0,
        stalled_probe_jitter_s=2.0,
        max_fast_retries=5,
    )

    for scenario, seed, params in configs:
        capture, detach = _attach_log_capture(scenario)
        try:
            cluster = SimulationCluster(
                seed=seed,
                delay_range_s=params["delay_range_s"],
                runtime=runtime,
            )
            mode = params["mode"]
            if mode == "follower_offline":
                cluster.offline_nodes.add("node4")
            elif mode == "leader_offline":
                cluster.offline_nodes.add("node1")
            cluster.start_all()

            t_start = cluster.clock.monotonic_s()
            if mode in ("normal", "follower_offline"):
                for h in range(1, params["heights"] + 1):
                    prev_hash = (
                        cluster.context.genesis_hash
                        if h == 1
                        else cluster.engines["node1"].tip_hash
                    )
                    blk = build_sample_block(
                        chain_id=cluster.context.chain_id,
                        height=h,
                        prev_hash=prev_hash,
                        nonce=h,
                    )
                    cluster.engines["node1"].propose_block(blk)
                    cluster.run_messages_only()
            elif mode == "partition_2_2_heal":
                blk = build_sample_block(
                    chain_id=cluster.context.chain_id,
                    height=1,
                    prev_hash=cluster.context.genesis_hash,
                )
                cluster.hold_predicate = lambda ev: ev.kind == "PREPARE"
                cluster.engines["node1"].propose_block(blk)
                cluster.run_messages_only()
                cluster.hold_predicate = None
                cluster.set_partition({"node1", "node2"}, {"node3", "node4"})
                cluster.release_held()
                cluster.run_until(16.0)
                cluster.heal_partition()
                cluster.run_until(48.0)
            elif mode == "follower_equivocation":
                blk_a = build_sample_block(
                    chain_id=cluster.context.chain_id,
                    height=1,
                    prev_hash=cluster.context.genesis_hash,
                    nonce=1,
                )
                blk_b = build_sample_block(
                    chain_id=cluster.context.chain_id,
                    height=1,
                    prev_hash=cluster.context.genesis_hash,
                    nonce=2,
                )
                cluster.engines["node1"].propose_block(blk_a)
                for dst in ("node1", "node2", "node3"):
                    bad_vote = make_signed_vote(
                        context=cluster.context,
                        height=1,
                        phase="PREPARE",
                        block_hash=blk_b["block_hash"],
                        sender_id="node4",
                        private_key_hex=cluster.private_keys["node4"],
                    )
                    cluster.enqueue_message("PREPARE", "node4", dst, bad_vote, delay_s=0.005)
                cluster.run_messages_only()
            elif mode == "leader_offline":
                cluster.run_until(12.0)
            elif mode == "leader_equivocation":
                blk_a = build_sample_block(
                    chain_id=cluster.context.chain_id,
                    height=1,
                    prev_hash=cluster.context.genesis_hash,
                    nonce=1,
                )
                blk_b = build_sample_block(
                    chain_id=cluster.context.chain_id,
                    height=1,
                    prev_hash=cluster.context.genesis_hash,
                    nonce=2,
                )
                from src.consensus.verification import make_signed_proposal

                prop_a = make_signed_proposal(
                    context=cluster.context,
                    block=blk_a,
                    private_key_hex=cluster.private_keys["node1"],
                )
                prop_b = make_signed_proposal(
                    context=cluster.context,
                    block=blk_b,
                    private_key_hex=cluster.private_keys["node1"],
                )
                for dst in ("node1", "node2"):
                    cluster.enqueue_message("PROPOSE", "node1", dst, prop_a, delay_s=0.01)
                for dst in ("node3", "node4"):
                    cluster.enqueue_message("PROPOSE", "node1", dst, prop_b, delay_s=0.01)
                cluster.run_until(15.0)
            t_end = cluster.clock.monotonic_s()
        finally:
            detach()

        decided_times = [
            item["monotonic_s"]
            for item in capture.traces
            if item["kind"] == "STATE" and item["state"] == "DECIDED"
        ]
        first_commit_ms = (
            round((min(decided_times) - t_start) * 1000.0, 3) if decided_times else None
        )
        all_commit_ms = round((max(decided_times) - t_start) * 1000.0, 3) if decided_times else None
        honest_online = [nid for nid in NODE_IDS if nid not in cluster.offline_nodes]
        heights = {nid: cluster.engines[nid].committed_height for nid in NODE_IDS}
        tips = {nid: cluster.engines[nid].tip_hash for nid in honest_online}
        min_common = min(heights[nid] for nid in honest_online)
        fork_violations = 0
        for h in range(1, min_common + 1):
            h_hashes = {
                finalized["proposal"]["block_hash"]
                for nid in honest_online
                if (finalized := cluster.storages[nid].get_finalized(h)) is not None
            }
            if len(h_hashes) > 1:
                fork_violations += 1

        raw_out_counts = {
            kind: sum(
                1 for item in capture.traces if item["direction"] == "OUT" and item["kind"] == kind
            )
            for kind in ("PROPOSE", "PREPARE", "COMMIT", "FINALIZED", "REQ_PROPOSAL")
        }
        raw_in_counts = {
            kind: sum(
                1 for item in capture.traces if item["direction"] == "IN" and item["kind"] == kind
            )
            for kind in ("PROPOSE", "PREPARE", "COMMIT", "FINALIZED")
        }
        summaries.append(
            {
                "scenario": scenario,
                "layer": "simulation",
                "seed": seed,
                "mode": mode,
                "committed_heights": heights,
                "tip_hashes_equal": len(set(tips.values())) == 1,
                "fork_violations": fork_violations,
                "first_commit_latency_ms": first_commit_ms,
                "all_nodes_commit_latency_ms": all_commit_ms,
                "sim_window_s": round(t_end - t_start, 3),
                "delivered_count": dict(cluster.delivered_count),
                "retry_sent_count": dict(cluster.retry_sent_count),
                "raw_log_out_counts": raw_out_counts,
                "raw_log_in_counts": raw_in_counts,
                "final_states": {nid: cluster.engines[nid].state.value for nid in NODE_IDS},
            }
        )
        all_traces.extend(capture.traces)
    return summaries, all_traces


async def _run_single_live_scenario(
    scenario: str,
    *,
    seed: int,
    mode: str,
    tx_count: int = 1,
    delay_range_s: tuple[float, float] = (0.0, 0.0),
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.18 if mode in ("leader_offline", "partition_2_2_heal") else 2.0,
        prepare_timeout_s=0.12 if mode == "partition_2_2_heal" else 1.0,
        commit_timeout_s=0.12 if mode == "partition_2_2_heal" else 1.0,
        stalled_probe_interval_s=0.25 if mode == "partition_2_2_heal" else 2.0,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    capture, detach = _attach_log_capture(scenario)
    try:
        with tempfile.TemporaryDirectory(prefix=f"mv_{scenario}_") as tmp_dir:
            cluster, alice_priv, bob_addr, chain_id = _build_live_cluster(
                Path(tmp_dir),
                chain_id=f"mv-{scenario.lower().replace('_', '-')}",
                seed=seed,
                runtime=runtime,
                base_port=8401,
            )
            cluster.router.delay_range_s = delay_range_s
            if mode == "follower_offline":
                cluster.router.offline_nodes.add("node4")
                cluster.start_all(only=("node1", "node2", "node3"))
            elif mode == "leader_offline":
                cluster.router.offline_nodes.add("node1")
                cluster.start_all(only=("node2", "node3", "node4"))
            else:
                cluster.start_all()

            txs = [
                _make_signed_tx(
                    chain_id=chain_id,
                    sender_private_key_hex=alice_priv,
                    recipient=bob_addr,
                    amount=5,
                    nonce=i,
                )
                for i in range(1, tx_count + 1)
            ]

            t0 = asyncio.get_running_loop().time()
            if mode in ("normal", "delay"):
                cluster.services["node1"].propose_transactions(txs)
                await _wait_until(
                    lambda: all(
                        cluster.storages[nid].load_snapshot().committed_height == 1
                        for nid in NODE_IDS
                    ),
                    timeout_s=5.0,
                )
            elif mode == "follower_offline":
                cluster.services["node1"].propose_transactions(txs)
                await _wait_until(
                    lambda: all(
                        cluster.storages[nid].load_snapshot().committed_height == 1
                        for nid in ("node1", "node2", "node3")
                    ),
                    timeout_s=5.0,
                )
            elif mode == "follower_equivocation":
                from src.consensus import build_v1_block

                snap = cluster.storages["node1"].load_snapshot()
                blk_a = build_v1_block(
                    cluster.services["node1"].storage_adapter.load_snapshot(),
                    txs,
                    cluster.services["node1"].context,
                    timestamp_ms=1_763_784_000_001,
                )
                alt_tx = _make_signed_tx(
                    chain_id=chain_id,
                    sender_private_key_hex=alice_priv,
                    recipient=bob_addr,
                    amount=9,
                    nonce=1,
                )
                blk_b = build_v1_block(
                    cluster.services["node1"].storage_adapter.load_snapshot(),
                    [alt_tx],
                    cluster.services["node1"].context,
                    timestamp_ms=1_763_784_000_002,
                )
                # Have node4 inject a conflicting PREPARE first via HTTP `/peer/prepare`
                # before leader proposes blk_a so order-independent equivocation triggers.
                bad_vote = make_signed_vote(
                    context=cluster.services["node4"].context,
                    height=1,
                    phase="PREPARE",
                    block_hash=blk_b["block_hash"],
                    sender_id="node4",
                    private_key_hex=cluster.validator_keys["node4"],
                )
                for target in ("node1", "node2", "node3"):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=cluster.apps[target]),
                        base_url=cluster.cluster_cfg.get_node(target).base_url,
                    ) as client:
                        resp = await client.post("/peer/prepare", json=bad_vote)
                        assert resp.status_code == 202
                cluster.services["node1"].propose_block(blk_a)
                await _wait_until(
                    lambda: all(
                        cluster.storages[nid].load_snapshot().committed_height == 1
                        for nid in ("node1", "node2", "node3")
                    ),
                    timeout_s=5.0,
                )
                _ = snap
            elif mode == "leader_offline":
                await _wait_until(
                    lambda: all(
                        cluster.services[nid].engine.state == ConsensusState.LEADER_UNAVAILABLE
                        for nid in ("node2", "node3", "node4")
                    ),
                    timeout_s=3.0,
                )
                await asyncio.sleep(0.25)
            elif mode == "partition_2_2_heal":
                cluster.router.set_partition({"node1", "node2"}, {"node3", "node4"})
                cluster.services["node1"].propose_transactions(txs)
                await _wait_until(
                    lambda: all(
                        cluster.services[nid].engine.state == ConsensusState.STALLED
                        for nid in ("node1", "node2")
                    ),
                    timeout_s=3.0,
                )
                cluster.router.heal_partition()
                await _wait_until(
                    lambda: all(
                        cluster.storages[nid].load_snapshot().committed_height == 1
                        for nid in NODE_IDS
                    ),
                    timeout_s=5.0,
                )

            for nid in NODE_IDS:
                await cluster.services[nid].wait_idle(timeout_s=3.0)
            t1 = asyncio.get_running_loop().time()

            metrics_by_node = await cluster.fetch_metrics_all()
            expected_online: tuple[NodeId, ...] = (
                ("node1", "node2", "node3")
                if mode == "follower_offline"
                else (("node2", "node3", "node4") if mode == "leader_offline" else NODE_IDS)
            )
            snaps = {nid: cluster.storages[nid].load_snapshot() for nid in NODE_IDS}
            forks, divergences = _check_safety_invariants(
                snaps, cluster.storages, expected_nodes=expected_online
            )
            reconcile = reconcile_live_metrics_with_raw_logs(
                metrics_by_node, capture.traces, capture.dispatches
            )
            committed_heights = {nid: snaps[nid].committed_height for nid in NODE_IDS}
            final_states = {nid: cluster.services[nid].engine.state.value for nid in NODE_IDS}
            genesis_hash = cluster.genesis_record["genesis_hash"]
            await cluster.aclose()
    finally:
        detach()

    total_sent = sum(
        metrics_by_node[nid]["peer"][kind]["sent"] for nid in NODE_IDS for kind in MESSAGE_KINDS
    )
    total_received = sum(
        metrics_by_node[nid]["peer"][kind]["received"] for nid in NODE_IDS for kind in MESSAGE_KINDS
    )
    total_retries = sum(
        metrics_by_node[nid]["peer"][kind]["retry_sent"]
        for nid in NODE_IDS
        for kind in MESSAGE_KINDS
    )
    total_sent_bytes = sum(
        metrics_by_node[nid]["peer"][kind]["sent_bytes"]
        for nid in NODE_IDS
        for kind in MESSAGE_KINDS
    )
    decided_times = [
        item["monotonic_s"]
        for item in capture.traces
        if item["kind"] == "STATE" and item["state"] == "DECIDED"
    ]
    propose_times = [
        item["monotonic_s"]
        for item in capture.traces
        if item["direction"] == "OUT" and item["kind"] == "PROPOSE"
    ]
    consensus_latency_ms = (
        round((max(decided_times) - min(propose_times)) * 1000.0, 3)
        if decided_times and propose_times
        else None
    )

    summary = {
        "scenario": scenario,
        "layer": "live_sqlite_httpx",
        "seed": seed,
        "mode": mode,
        "tx_count": tx_count,
        "delay_range_ms": [round(delay_range_s[0] * 1000, 1), round(delay_range_s[1] * 1000, 1)],
        "genesis_hash": genesis_hash,
        "committed_heights": committed_heights,
        "final_states": final_states,
        "fork_violations": forks,
        "state_divergence": divergences,
        "wall_elapsed_ms": round((t1 - t0) * 1000.0, 3),
        "consensus_latency_ms": consensus_latency_ms,
        "total_peer_sent": total_sent,
        "total_peer_received": total_received,
        "total_peer_retry_sent": total_retries,
        "total_peer_sent_bytes": total_sent_bytes,
        "req_proposal_engine_out": reconcile["req_proposal_engine_out"],
        "req_proposal_dispatched": reconcile["req_proposal_dispatched"],
        "reconciled": reconcile["reconciled"],
        "mismatch_count": reconcile["mismatch_count"],
        "reconciliation_detail": reconcile["per_node"],
        "runtime": {
            "proposal_timeout_s": runtime.proposal_timeout_s,
            "prepare_timeout_s": runtime.prepare_timeout_s,
            "commit_timeout_s": runtime.commit_timeout_s,
            "stalled_probe_interval_s": runtime.stalled_probe_interval_s,
            "max_fast_retries": runtime.max_fast_retries,
        },
    }
    return summary, capture.traces, capture.dispatches


async def run_live_scenarios() -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]
]:
    scenarios = [
        ("L1_normal_1tx", 5101, "normal", 1, (0.0, 0.0)),
        ("L2_normal_batch10", 5102, "normal", 10, (0.0, 0.0)),
        ("L3_delay_100ms", 5103, "delay", 1, (0.08, 0.12)),
        ("L4_follower_offline", 5104, "follower_offline", 1, (0.0, 0.0)),
        ("L5_follower_equivocation", 5105, "follower_equivocation", 1, (0.0, 0.0)),
        ("L6_leader_offline_stall", 5106, "leader_offline", 1, (0.0, 0.0)),
        ("L7_partition_2_2_heal", 5107, "partition_2_2_heal", 1, (0.0, 0.0)),
    ]
    summaries: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    dispatches: list[dict[str, Any]] = []
    for scenario, seed, mode, tx_count, delay in scenarios:
        summary, sc_traces, sc_dispatches = await _run_single_live_scenario(
            scenario,
            seed=seed,
            mode=mode,
            tx_count=tx_count,
            delay_range_s=delay,
        )
        summaries.append(summary)
        traces.extend(sc_traces)
        dispatches.extend(sc_dispatches)
    return summaries, traces, dispatches


def _git_commit_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except Exception:
        return "unknown"


def write_consensus_analysis_artifacts(output_dir: Path) -> dict[str, Any]:
    """Run all W5 consensus scenarios, reconcile logs vs metrics, and write CSV/JSONL/JSON."""
    output_dir.mkdir(parents=True, exist_ok=True)
    sim_summaries, sim_traces = run_simulation_scenarios()
    live_summaries, live_traces, live_dispatches = asyncio.run(run_live_scenarios())

    all_traces = sim_traces + live_traces
    raw_events_path = output_dir / "raw_events.jsonl"
    with raw_events_path.open("w", encoding="utf-8") as fh:
        for item in all_traces:
            fh.write(json.dumps({"stream": "consensus_trace", **item}, sort_keys=True) + "\n")
        for item in live_dispatches:
            fh.write(json.dumps({"stream": "consensus_dispatch", **item}, sort_keys=True) + "\n")

    message_counts_path = output_dir / "message_counts.csv"
    with message_counts_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "scenario",
                "node_id",
                "kind",
                "metrics_sent",
                "metrics_received",
                "metrics_retry_sent",
                "metrics_sent_bytes",
                "metrics_received_bytes",
                "raw_out_broadcasts",
                "raw_dispatch_sent",
                "raw_dispatch_retry",
                "raw_in_http",
                "reconciled",
            ]
        )
        for item in live_summaries:
            for nid in NODE_IDS:
                for kind in MESSAGE_KINDS:
                    row = item["reconciliation_detail"][nid][kind]
                    writer.writerow(
                        [
                            item["scenario"],
                            nid,
                            kind,
                            row["metrics_sent"],
                            row["metrics_received"],
                            row["metrics_retry_sent"],
                            row["metrics_sent_bytes"],
                            row["metrics_received_bytes"],
                            row["raw_out_broadcasts"],
                            row["raw_dispatch_sent"],
                            row["raw_dispatch_retry"],
                            row["raw_in_http"],
                            row["reconciled"],
                        ]
                    )

    timeline_path = output_dir / "timeline.csv"
    with timeline_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "scenario",
                "seq",
                "node_id",
                "height",
                "kind",
                "direction",
                "sender_id",
                "peer_id",
                "is_retry",
                "outcome",
                "state",
                "reason",
                "monotonic_s",
            ]
        )
        for ev in all_traces:
            writer.writerow(
                [
                    ev["scenario"],
                    ev["seq"],
                    ev["node_id"],
                    ev["height"],
                    ev["kind"],
                    ev["direction"],
                    ev["sender_id"] or "",
                    ev["peer_id"] or "",
                    ev["is_retry"],
                    ev["outcome"] or "",
                    ev["state"] or "",
                    ev["reason"] or "",
                    f"{ev['monotonic_s']:.6f}",
                ]
            )

    metadata = {
        "run_id": output_dir.name,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "base_commit_sha": _git_commit_sha(),
        "python_version": sys.version.split()[0],
        "os": platform.platform(),
        "cpu_count": os.cpu_count(),
        "theoretical_baseline_4nodes": theoretical_round_messages(n_total=4, n_online=4),
        "theoretical_3nodes_online": theoretical_round_messages(n_total=4, n_online=3),
        "limitations": [
            (
                "Single-machine in-process ASGI + SQLite WAL benchmark; "
                "does not measure physical LAN NIC latency."
            ),
            ("Fixed leader node1 in core MVP; L6/S7 confirm safe stall without auto view change."),
            (
                "L1-L7 use fast test timeouts to demonstrate "
                "retry/stall transitions deterministically."
            ),
        ],
    }
    (output_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    compact_live = [
        {k: v for k, v in item.items() if k != "reconciliation_detail"} for item in live_summaries
    ]
    summary_payload = {
        "metadata": metadata,
        "all_reconciled": all(item["reconciled"] for item in live_summaries),
        "zero_fork_violations": all(
            item["fork_violations"] == 0 for item in sim_summaries + live_summaries
        ),
        "simulation_scenarios": sim_summaries,
        "live_scenarios": compact_live,
    }
    (output_dir / "summary.json").write_text(
        json.dumps(summary_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return summary_payload


def main() -> int:
    target = PROJECT_ROOT / "experiments" / "runs" / "w5-consensus-analysis"
    summary = write_consensus_analysis_artifacts(target)
    print(
        json.dumps(
            {
                "output_dir": str(target),
                "all_reconciled": summary["all_reconciled"],
                "zero_fork_violations": summary["zero_fork_violations"],
                "simulation_count": len(summary["simulation_scenarios"]),
                "live_count": len(summary["live_scenarios"]),
            },
            indent=2,
        )
    )
    return 0 if (summary["all_reconciled"] and summary["zero_fork_violations"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
