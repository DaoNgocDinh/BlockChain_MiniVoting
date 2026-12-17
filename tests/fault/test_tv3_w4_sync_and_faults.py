"""W4 Sync, Recovery, and Fault Injection test suite for MiniVoting Issue #15 ([TV3][W4]).

Covers reproducible fault, partition, recovery, and security tests against real SQLite
(`journal_mode=WAL`, `synchronous=FULL`), real Ed25519 signing/verification, real FastAPI
apps + wire middleware, `HttpPeerTransport`, `FaultInjector` (OFF by default),
`BlockSyncManager`, and `NodeRuntime`:

- Fault Injector unit/transport checks (default OFF, opt-in env, drop, delay, duplicate, partition)
- T18: 1 follower offline -> 3/4 quorum commits cleanly
- T19: Fixed leader offline -> stalls at LEADER_UNAVAILABLE, no view change / quorum drop
- T20: 2-2 network partition -> neither side commits; after heal -> recovers and commits (E4)
- T21: 3-1 partition -> majority of 3 commits heights 1..2; after heal -> isolated follower
       automatically syncs sequentially and converges on exact block_hash/state_hash/balances
- T22: Restart mid-round preserves durable height lock and rebroadcasts exact signed vote bytes
- T23: Mid-commit SQLite rollback + restart recovery and duplicate finalized idempotency
- T24: Lagging follower catches up across 3 committed blocks on real multi-process Uvicorn nodes
- T25: Malicious peer serving longer chain with forged/2-signer/tampered certificate rejected
- T26: Local SQLite tampering detected on NodeRuntime startup -> SAFETY_HALT (503 NODE_HALTED),
       refuses to vote/sign, blocks tampered ledger reads, keeps GET /metrics readable
- T30: Body size limits (4 KiB / 512 KiB), future height rejection (409 HEIGHT_AHEAD),
       early-vote buffer cap (429 EARLY_BUFFER_FULL + Retry-After: 2), and middleware TxCounters
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.runtime import NodeRuntime
from src.api.schemas import FinalizedBlock, NodeId, NodeStatus, Proposal, Transaction, Vote
from src.consensus import (
    ConsensusChainContext,
    ConsensusError,
    ConsensusState,
    make_signed_proposal,
    make_signed_vote,
)
from src.core.canonical import canonical_bytes
from src.core.dev_genesis import generate_dev_genesis
from src.core.execution import ChainContext, LedgerSnapshot, build_block
from src.core.keys import public_key_hex
from src.core.models import address_from_public_key
from src.core.primitives import PROTOCOL_VERSION, VIEW
from src.core.signing import build_signed_transaction, context_signing_bytes, sign_message
from src.network.config import ClusterConfig, load_cluster_config
from src.network.faults import (
    FAULT_CONFIG_ENV_VAR,
    FaultConfig,
    FaultInjector,
    load_fault_injector_from_env,
)
from src.network.peer_ingress import PeerIngressError
from src.network.sync import BlockSyncManager
from src.network.transport import HttpPeerTransport
from src.storage import NodeStorage, StorageBusyError, StorageUnavailableError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NODE_IDS: tuple[NodeId, ...] = ("node1", "node2", "node3", "node4")


# -----------------------------------------------------------------------------
# Shared Cluster Helpers (In-Process ASGI HTTP Cluster + Multi-Process Uvicorn)
# -----------------------------------------------------------------------------


def _reserve_free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    return ports


def _setup_cluster_files(
    tmp_path: Path,
    *,
    chain_id: str = "minivoting-w4-fault",
    ports: dict[NodeId, int] | None = None,
) -> dict[str, Any]:
    effective_ports = ports or dict(zip(NODE_IDS, _reserve_free_ports(4), strict=True))
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    nodes_json = {
        "chain_id": chain_id,
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "generated",
        "nodes": [
            {
                "id": nid,
                "host": "127.0.0.1",
                "port": effective_ports[nid],
                "data_dir": f"data/{nid}",
                "key_path": f"keys/{nid}.key",
            }
            for nid in NODE_IDS
        ],
    }
    config_path = config_dir / "nodes.json"
    config_path.write_text(json.dumps(nodes_json, indent=2) + "\n", encoding="utf-8")

    genesis_record = generate_dev_genesis(tmp_path)
    genesis_path = config_dir / "genesis.json"

    val_priv: dict[NodeId, str] = {}
    for nid in NODE_IDS:
        val_priv[nid] = (tmp_path / "keys" / f"{nid}.key").read_text(encoding="utf-8").strip()

    wallets: dict[str, tuple[str, str]] = {}
    for name in ("alice", "bob", "carol"):
        priv = (tmp_path / "keys" / "wallets" / f"{name}.key").read_text(encoding="utf-8").strip()
        addr = address_from_public_key(public_key_hex(priv))
        wallets[name] = (priv, addr)

    return {
        "chain_id": chain_id,
        "ports": effective_ports,
        "urls": {nid: f"http://127.0.0.1:{effective_ports[nid]}" for nid in NODE_IDS},
        "config_path": config_path,
        "genesis_path": genesis_path,
        "genesis_record": genesis_record,
        "validator_priv": val_priv,
        "wallets": wallets,
    }


def _fast_cluster_config(
    config_path: Path,
    *,
    peer_timeout_s: float = 0.8,
    proposal_timeout_s: float = 0.5,
    prepare_timeout_s: float = 0.12,
    commit_timeout_s: float = 0.12,
    stalled_probe_interval_s: float = 0.35,
    stalled_probe_jitter_s: float = 0.05,
) -> ClusterConfig:
    env = {
        "MINIVOTING_PEER_REQUEST_TIMEOUT_S": str(peer_timeout_s),
        "MINIVOTING_PROPOSAL_TIMEOUT_S": str(proposal_timeout_s),
        "MINIVOTING_PREPARE_TIMEOUT_S": str(prepare_timeout_s),
        "MINIVOTING_COMMIT_TIMEOUT_S": str(commit_timeout_s),
        "MINIVOTING_STALLED_PROBE_INTERVAL_S": str(stalled_probe_interval_s),
        "MINIVOTING_STALLED_PROBE_JITTER_S": str(stalled_probe_jitter_s),
    }
    return load_cluster_config(config_path, environ=env)


class _ClusterAsgiRouter(httpx.AsyncBaseTransport):
    """In-process ASGI router forwarding peer HTTP requests to live FastAPI node apps."""

    def __init__(self, cluster_config: ClusterConfig) -> None:
        self._port_to_node: dict[int, NodeId] = {
            cfg.port: nid  # type: ignore[misc]
            for nid, cfg in cluster_config.nodes.items()
        }
        self._transports: dict[NodeId, httpx.ASGITransport] = {}
        self.offline_nodes: set[NodeId] = set()
        self.request_observer: Callable[[NodeId, httpx.Request], None] | None = None

    def register_app(self, node_id: NodeId, app: FastAPI) -> None:
        self._transports[node_id] = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port
        if port is None or port not in self._port_to_node:
            raise httpx.ConnectError(f"Unknown cluster port {port}", request=request)
        target = self._port_to_node[port]
        if target in self.offline_nodes or target not in self._transports:
            raise httpx.ConnectError(f"Simulated offline validator {target}", request=request)
        if self.request_observer is not None:
            self.request_observer(target, request)
        return await self._transports[target].handle_async_request(request)

    async def aclose(self) -> None:
        for transport in self._transports.values():
            await transport.aclose()


class _InProcessCluster:
    """Four real NodeRuntime + FastAPI instances wired through real HttpPeerTransport + SQLite."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        chain_id: str,
        fault_injector: FaultInjector | None = None,
        start_nodes: tuple[NodeId, ...] = NODE_IDS,
        proposal_timeout_s: float = 0.5,
        prepare_timeout_s: float = 0.12,
        commit_timeout_s: float = 0.12,
        stalled_probe_interval_s: float = 0.35,
    ) -> None:
        self.env_cfg = _setup_cluster_files(tmp_path, chain_id=chain_id)
        self.cluster_config = _fast_cluster_config(
            self.env_cfg["config_path"],
            proposal_timeout_s=proposal_timeout_s,
            prepare_timeout_s=prepare_timeout_s,
            commit_timeout_s=commit_timeout_s,
            stalled_probe_interval_s=stalled_probe_interval_s,
        )
        self.fault_injector = fault_injector
        self.router = _ClusterAsgiRouter(self.cluster_config)
        self.start_nodes = start_nodes
        self.runtimes: dict[NodeId, NodeRuntime] = {}
        self.apps: dict[NodeId, FastAPI] = {}

    def _build_node(self, node_id: NodeId) -> tuple[NodeRuntime, FastAPI]:
        transport = HttpPeerTransport(
            node_id,
            self.cluster_config,
            transport=self.router,
            fault_injector=self.fault_injector,
        )
        runtime = NodeRuntime.create(
            node_id=node_id,
            private_key_hex=self.env_cfg["validator_priv"][node_id],
            genesis_record=self.env_cfg["genesis_record"],
            cluster_config=self.cluster_config,
            http_transport=transport,
        )
        app = create_app(runtime=runtime)
        self.router.register_app(node_id, app)
        self.runtimes[node_id] = runtime
        self.apps[node_id] = app
        return runtime, app

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        for nid in NODE_IDS:
            if nid in self.start_nodes:
                runtime, _app = self._build_node(nid)
                runtime.start(loop)
            else:
                self.router.offline_nodes.add(nid)

    async def stop_node(self, node_id: NodeId) -> None:
        self.router.offline_nodes.add(node_id)
        runtime = self.runtimes.pop(node_id, None)
        self.apps.pop(node_id, None)
        if runtime is not None:
            await runtime.aclose()

    async def start_node(self, node_id: NodeId) -> NodeRuntime:
        loop = asyncio.get_running_loop()
        runtime, _app = self._build_node(node_id)
        self.router.offline_nodes.discard(node_id)
        runtime.start(loop)
        return runtime

    async def aclose(self) -> None:
        for nid in list(self.runtimes.keys()):
            await self.stop_node(nid)
        await self.router.aclose()

    async def wait_height(
        self,
        node_ids: tuple[NodeId, ...],
        target_height: int,
        *,
        timeout_s: float = 8.0,
    ) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            heights = {
                nid: self.runtimes[nid].storage.load_snapshot().committed_height for nid in node_ids
            }
            if all(h >= target_height for h in heights.values()):
                return
            await asyncio.sleep(0.04)
        heights = {
            nid: self.runtimes[nid].storage.load_snapshot().committed_height for nid in node_ids
        }
        raise AssertionError(
            f"Nodes {node_ids} did not reach height {target_height} within {timeout_s}s: {heights}"
        )


async def _wait_condition(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 6.0,
    desc: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.04)
    raise AssertionError(f"Timed out waiting for {desc} after {timeout_s}s")


def _make_signed_finalized_block(
    *,
    block: dict[str, Any],
    validator_priv: dict[NodeId, str],
    signers: tuple[NodeId, ...] = ("node1", "node2", "node3"),
    consensus_ctx: ConsensusChainContext,
    corrupt_sig_for: NodeId | None = None,
) -> dict[str, Any]:
    header = block["header"]
    prop = make_signed_proposal(
        context=consensus_ctx,
        block=block,
        private_key_hex=validator_priv["node1"],
    )
    signatures: dict[str, str] = {}
    for nid in signers:
        vote_ctx = {
            "protocol_version": PROTOCOL_VERSION,
            "chain_id": header["chain_id"],
            "height": header["height"],
            "view": VIEW,
            "phase": "COMMIT",
            "block_hash": block["block_hash"],
            "sender_id": nid,
        }
        sig = sign_message(validator_priv[nid], context_signing_bytes(vote_ctx))
        if corrupt_sig_for == nid:
            sig = ("0" if sig[0] != "0" else "1") + sig[1:]
        signatures[nid] = sig
    cert = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": header["chain_id"],
        "height": header["height"],
        "view": VIEW,
        "block_hash": block["block_hash"],
        "signatures": signatures,
    }
    return {"proposal": prop, "certificate": cert}


# =============================================================================
# 1. Fault Injection Transport Unit & Default-OFF Checks
# =============================================================================


def test_fault_injector_disabled_by_default_and_env_opt_in(tmp_path: Path) -> None:
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-fault-default")
    cluster_cfg = load_cluster_config(env_cfg["config_path"])

    # Default HttpPeerTransport has no active fault injector.
    default_transport = HttpPeerTransport("node1", cluster_cfg)
    assert default_transport.fault_injector is None

    # FaultConfig defaults strictly to enabled=False; even aggressive parameters stay inert.
    inert_cfg = FaultConfig(
        enabled=False,
        drop_rate=1.0,
        delay_ms=500,
        duplicate_rate=1.0,
        partitions=(frozenset({"node1"}), frozenset({"node2", "node3", "node4"})),
        blocked_links=frozenset({("node1", "node2")}),
    )
    inert = FaultInjector(inert_cfg)
    assert inert.is_enabled is False
    assert inert.is_partitioned("node1", "node2") is False
    decision = inert.evaluate("node1", "node2", "prepare")
    assert decision.blocked is False
    assert decision.delay_s == 0.0
    assert decision.duplicate is False
    assert inert.snapshot_stats().evaluated == 0

    # Env loading is strictly opt-in (None when unset or enabled=false).
    assert load_fault_injector_from_env({}) is None
    assert (
        load_fault_injector_from_env(
            {FAULT_CONFIG_ENV_VAR: json.dumps({"enabled": False, "drop_rate": 1.0})}
        )
        is None
    )

    # Opt-in JSON file with enabled=true loads cleanly and deterministically.
    cfg_file = tmp_path / "faults.json"
    cfg_file.write_text(
        json.dumps(
            {
                "enabled": True,
                "drop_rate": 0.5,
                "delay_ms": 25,
                "duplicate_rate": 0.25,
                "partitions": [["node1", "node2"], ["node3", "node4"]],
                "seed": 42,
            }
        ),
        encoding="utf-8",
    )
    loaded = load_fault_injector_from_env({FAULT_CONFIG_ENV_VAR: str(cfg_file)})
    assert loaded is not None
    assert loaded.is_enabled is True
    assert loaded.is_partitioned("node1", "node3") is True
    assert loaded.is_partitioned("node1", "node2") is False

    # Reject unknown keys and invalid bounds.
    with pytest.raises(ValueError, match="Unknown key"):
        load_fault_injector_from_env(
            {FAULT_CONFIG_ENV_VAR: json.dumps({"enabled": True, "foo": 1})}
        )
    with pytest.raises(ValueError, match="drop_rate"):
        FaultConfig(enabled=True, drop_rate=1.5)
    with pytest.raises(ValueError, match="delay_ms"):
        FaultConfig(enabled=True, delay_ms=-1)


@pytest.mark.anyio
async def test_fault_injector_drop_delay_duplicate_and_partition_on_http_transport(
    tmp_path: Path,
) -> None:
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-fault-transport")
    cluster_cfg = _fast_cluster_config(env_cfg["config_path"])
    ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])

    received_paths: list[str] = []
    recorded_sleeps: list[float] = []

    async def _fake_sleep(delay_s: float) -> None:
        recorded_sleeps.append(delay_s)

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        received_paths.append(request.url.path)
        if request.url.path == "/transactions":
            data = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                202,
                json={
                    "tx_id": data["tx_id"],
                    "admission": "accepted",
                    "status": "pending",
                    "observed_node_id": "node1",
                },
            )
        return httpx.Response(
            200,
            json={"node_id": "node2", "height": 1, "outcome": "accepted"},
        )

    vote = Vote.model_validate(
        make_signed_vote(
            context=ctx,
            height=1,
            phase="PREPARE",
            block_hash="a" * 64,
            sender_id="node1",
            private_key_hex=env_cfg["validator_priv"]["node1"],
        )
    )
    injector = FaultInjector(FaultConfig(enabled=True, drop_rate=1.0, seed=1))

    async with HttpPeerTransport(
        "node1",
        cluster_cfg,
        transport=httpx.MockTransport(_mock_handler),
        sleep_fn=_fake_sleep,
        fault_injector=injector,
    ) as t1:
        # 1. Drop rate 1.0 returns structured retryable FAULT_DROPPED without hitting peer.
        res_drop = await t1.send_vote("node2", vote)
        assert res_drop.ok is False
        assert res_drop.retryable is True
        assert res_drop.error_code == "FAULT_DROPPED"
        assert received_paths == []

        # 2. Delay + Duplicate delivers exact bytes twice and invokes sleep_fn.
        injector.update(drop_rate=0.0, delay_ms=40, duplicate_rate=1.0)
        res_dup = await t1.send_vote("node2", vote)
        assert res_dup.ok is True
        assert recorded_sleeps == [pytest.approx(0.04)]
        assert received_paths == ["/peer/prepare", "/peer/prepare"]
        assert injector.snapshot_stats().duplicated == 1

        # 3. Partition blocks cross-partition calls and heal_partitions() restores them.
        received_paths.clear()
        injector.update(delay_ms=0, duplicate_rate=0.0)
        injector.set_partitions([{"node1", "node2"}, {"node3", "node4"}])
        res_part = await t1.send_vote("node3", vote)
        assert res_part.ok is False
        assert res_part.retryable is True
        assert res_part.error_code == "FAULT_PARTITIONED"
        assert await t1.fetch_finalized("node3", 1) is None

        res_same_side = await t1.send_vote("node2", vote)
        assert res_same_side.ok is True

        injector.heal_partitions()
        res_healed = await t1.send_vote("node3", vote)
        assert res_healed.ok is True

    # 4. Forward transaction handles partition cleanly via bounded retries without crashing.
    alice_priv, _ = env_cfg["wallets"]["alice"]
    _, bob_addr = env_cfg["wallets"]["bob"]
    tx = Transaction.model_validate(
        build_signed_transaction(
            alice_priv,
            chain_id=env_cfg["chain_id"],
            recipient=bob_addr,
            amount=10,
            nonce=1,
        )
    )
    injector.set_partitions([{"node1"}, {"node2", "node3", "node4"}])
    recorded_sleeps.clear()
    async with HttpPeerTransport(
        "node2",
        cluster_cfg,
        transport=httpx.MockTransport(_mock_handler),
        sleep_fn=_fake_sleep,
        fault_injector=injector,
    ) as t2:
        fwd_res = await t2.forward_transaction(tx, max_retries=2, base_backoff_s=0.1)
        assert fwd_res.ok is False
        assert fwd_res.retryable is True
        assert fwd_res.error_code == "FAULT_PARTITIONED"
        assert fwd_res.attempts == 3
        assert len(recorded_sleeps) == 2


# =============================================================================
# 2. T18, T19, T20, T21 — Crash-Fault & Partition Scenarios
# =============================================================================


@pytest.mark.anyio
async def test_t18_one_follower_offline_quorum_three_of_four_commits(tmp_path: Path) -> None:
    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-t18",
        start_nodes=("node1", "node2", "node3"),
    )
    alice_priv, alice_addr = cluster.env_cfg["wallets"]["alice"]
    _, bob_addr = cluster.env_cfg["wallets"]["bob"]
    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv,
            chain_id=cluster.env_cfg["chain_id"],
            recipient=bob_addr,
            amount=25,
            nonce=1,
        )
    )

    await cluster.start()
    try:
        status_code, submission = cluster.runtimes["node2"].submit_transaction(tx1)
        assert status_code == 202
        assert submission.admission == "accepted"

        await cluster.wait_height(("node1", "node2", "node3"), 1, timeout_s=8.0)

        snaps = [
            cluster.runtimes[nid].storage.load_snapshot() for nid in ("node1", "node2", "node3")
        ]
        assert len({s.tip_hash for s in snaps}) == 1
        assert len({s.state_hash for s in snaps}) == 1
        for snap in snaps:
            assert snap.committed_height == 1
            assert snap.accounts[alice_addr].balance == 975
            assert snap.accounts[alice_addr].nonce == 1
            assert snap.accounts[bob_addr].balance == 1025
    finally:
        await cluster.aclose()


@pytest.mark.anyio
async def test_t19_fixed_leader_offline_stalls_without_leader_election(tmp_path: Path) -> None:
    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-t19",
        start_nodes=("node2", "node3", "node4"),
        proposal_timeout_s=0.25,
    )
    alice_priv, _ = cluster.env_cfg["wallets"]["alice"]
    _, bob_addr = cluster.env_cfg["wallets"]["bob"]
    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv,
            chain_id=cluster.env_cfg["chain_id"],
            recipient=bob_addr,
            amount=15,
            nonce=1,
        )
    )

    await cluster.start()
    try:
        code, sub = cluster.runtimes["node2"].submit_transaction(tx1)
        assert code == 202
        assert sub.status == "pending"

        # Wait for proposal timer to expire on all 3 followers.
        await _wait_condition(
            lambda: all(
                cluster.runtimes[nid].get_status().consensus_state == "LEADER_UNAVAILABLE"
                for nid in ("node2", "node3", "node4")
            ),
            timeout_s=5.0,
            desc="followers reaching LEADER_UNAVAILABLE",
        )

        # Hold observation window: no leader election, no quorum drop, height remains 0.
        await asyncio.sleep(0.5)
        for nid in ("node2", "node3", "node4"):
            st = cluster.runtimes[nid].get_status()
            assert st.leader_id == "node1"
            assert st.committed_height == 0
            assert st.consensus_state == "LEADER_UNAVAILABLE"
        assert cluster.runtimes["node2"].lookup_transaction(tx1.tx_id).status == "pending"
    finally:
        await cluster.aclose()


@pytest.mark.anyio
async def test_t20_two_two_partition_blocks_commits_then_heals_and_commits(tmp_path: Path) -> None:
    injector = FaultInjector()
    injector.set_partitions([{"node1", "node2"}, {"node3", "node4"}])

    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-t20",
        fault_injector=injector,
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.08,
        commit_timeout_s=0.08,
        stalled_probe_interval_s=0.25,
    )
    alice_priv, alice_addr = cluster.env_cfg["wallets"]["alice"]
    _, bob_addr = cluster.env_cfg["wallets"]["bob"]
    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv,
            chain_id=cluster.env_cfg["chain_id"],
            recipient=bob_addr,
            amount=40,
            nonce=1,
        )
    )

    await cluster.start()
    try:
        code, _sub = cluster.runtimes["node1"].submit_transaction(tx1)
        assert code == 202

        # Under 2-2 split, node1 & node2 collect only 2/4 PREPARE votes and stall.
        await _wait_condition(
            lambda: (
                cluster.runtimes["node1"].get_status().consensus_state == "STALLED"
                and cluster.runtimes["node2"].get_status().consensus_state == "STALLED"
            ),
            timeout_s=6.0,
            desc="leader partition reaching STALLED under 2-2 split",
        )

        # Observe stability: neither side commits any block under 2-2 partition.
        await asyncio.sleep(0.4)
        for nid in NODE_IDS:
            assert cluster.runtimes[nid].storage.load_snapshot().committed_height == 0
        assert injector.snapshot_stats().partitioned > 0

        # Heal the 2-2 partition -> STALLED_PROBE + proposal fetch recover quorum & commit!
        injector.heal_partitions()
        await cluster.wait_height(NODE_IDS, 1, timeout_s=8.0)

        snaps = [cluster.runtimes[nid].storage.load_snapshot() for nid in NODE_IDS]
        assert len({s.tip_hash for s in snaps}) == 1
        assert len({s.state_hash for s in snaps}) == 1
        assert snaps[0].accounts[alice_addr].balance == 960
        assert snaps[0].accounts[bob_addr].balance == 1040
    finally:
        await cluster.aclose()


@pytest.mark.anyio
async def test_t21_three_one_partition_commits_and_isolated_follower_syncs_after_heal(
    tmp_path: Path,
) -> None:
    injector = FaultInjector()
    injector.set_partitions([{"node1", "node2", "node3"}, {"node4"}])

    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-t21",
        fault_injector=injector,
        proposal_timeout_s=0.35,
        prepare_timeout_s=0.1,
        commit_timeout_s=0.1,
        stalled_probe_interval_s=0.3,
    )
    alice_priv, alice_addr = cluster.env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = cluster.env_cfg["wallets"]["bob"]
    _, carol_addr = cluster.env_cfg["wallets"]["carol"]

    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv,
            chain_id=cluster.env_cfg["chain_id"],
            recipient=bob_addr,
            amount=30,
            nonce=1,
        )
    )
    tx2 = Transaction.model_validate(
        build_signed_transaction(
            bob_priv,
            chain_id=cluster.env_cfg["chain_id"],
            recipient=carol_addr,
            amount=20,
            nonce=1,
        )
    )

    await cluster.start()
    try:
        # Group of 3 ({node1, node2, node3}) commits heights 1 and 2 while node4 is isolated.
        assert cluster.runtimes["node1"].submit_transaction(tx1)[0] == 202
        await cluster.wait_height(("node1", "node2", "node3"), 1, timeout_s=8.0)

        assert cluster.runtimes["node1"].submit_transaction(tx2)[0] == 202
        await cluster.wait_height(("node1", "node2", "node3"), 2, timeout_s=8.0)

        assert cluster.runtimes["node4"].storage.load_snapshot().committed_height == 0

        # Heal partition without submitting any new transaction: node4 syncs sequentially!
        injector.heal_partitions()
        await cluster.wait_height(NODE_IDS, 2, timeout_s=8.0)

        snaps = {nid: cluster.runtimes[nid].storage.load_snapshot() for nid in NODE_IDS}
        assert len({s.tip_hash for s in snaps.values()}) == 1
        assert len({s.state_hash for s in snaps.values()}) == 1
        assert snaps["node4"].committed_height == 2
        assert snaps["node4"].accounts[alice_addr].balance == 970
        assert snaps["node4"].accounts[alice_addr].nonce == 1
        assert snaps["node4"].accounts[bob_addr].balance == 1010
        assert snaps["node4"].accounts[bob_addr].nonce == 1
        assert snaps["node4"].accounts[carol_addr].balance == 20

        # Verify node4's synced blocks and metrics match node1 verbatim.
        for h in (1, 2):
            b1 = cluster.runtimes["node1"].storage.get_finalized(h)
            b4 = cluster.runtimes["node4"].storage.get_finalized(h)
            assert b1 is not None and b4 is not None
            assert b4.proposal.block_hash == b1.proposal.block_hash
        assert cluster.runtimes["node4"].get_metrics().transactions.committed == 2
    finally:
        await cluster.aclose()


@pytest.mark.anyio
async def test_finalized_202_sync_required_triggers_automatic_catch_up(tmp_path: Path) -> None:
    """Height-2 FinalizedBlock at height 0 returns 202 sync-required & triggers sync."""
    injector = FaultInjector()
    injector.set_partitions([{"node1", "node2", "node3"}, {"node4"}])

    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-sync-hint",
        fault_injector=injector,
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    alice_priv, _ = cluster.env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = cluster.env_cfg["wallets"]["bob"]
    _, carol_addr = cluster.env_cfg["wallets"]["carol"]

    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv, chain_id=cluster.env_cfg["chain_id"], recipient=bob_addr, amount=10, nonce=1
        )
    )
    tx2 = Transaction.model_validate(
        build_signed_transaction(
            bob_priv, chain_id=cluster.env_cfg["chain_id"], recipient=carol_addr, amount=5, nonce=1
        )
    )

    await cluster.start()
    try:
        assert cluster.runtimes["node1"].submit_transaction(tx1)[0] == 202
        await cluster.wait_height(("node1", "node2", "node3"), 1, timeout_s=8.0)
        assert cluster.runtimes["node1"].submit_transaction(tx2)[0] == 202
        await cluster.wait_height(("node1", "node2", "node3"), 2, timeout_s=8.0)

        finalized2 = cluster.runtimes["node1"].storage.get_finalized(2)
        assert finalized2 is not None
        assert cluster.runtimes["node4"].storage.load_snapshot().committed_height == 0

        # Heal links and push height 2 directly to node4 (monitor interval is 5s, so sync
        # must be triggered immediately by the 202 sync-required receipt!).
        injector.heal_partitions()
        resp = cluster.runtimes["node4"].peer_ingress.handle_finalized(finalized2)
        assert resp.status_code == 202
        assert resp.receipt.outcome == "sync-required"

        await cluster.wait_height(("node4",), 2, timeout_s=3.0)
        assert (
            cluster.runtimes["node4"].storage.load_snapshot().state_hash
            == cluster.runtimes["node1"].storage.load_snapshot().state_hash
        )
    finally:
        await cluster.aclose()


# =============================================================================
# 3. T22 & T23 — Restart Durable Lock Replay & Mid-Commit SQLite Crash Recovery
# =============================================================================


@pytest.mark.anyio
async def test_t22_restart_preserves_lock_and_rebroadcasts_exact_signed_vote_bytes(
    tmp_path: Path,
) -> None:
    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-t22",
        start_nodes=("node1", "node2"),
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.2,
        commit_timeout_s=0.2,
        stalled_probe_interval_s=0.4,
    )
    alice_priv, _ = cluster.env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = cluster.env_cfg["wallets"]["bob"]
    _, carol_addr = cluster.env_cfg["wallets"]["carol"]
    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv, chain_id=cluster.env_cfg["chain_id"], recipient=bob_addr, amount=20, nonce=1
        )
    )

    await cluster.start()
    try:
        assert cluster.runtimes["node1"].submit_transaction(tx1)[0] == 202

        # Wait until node2 durably locks & saves its own signed PREPARE vote (quorum cannot form).
        await _wait_condition(
            lambda: cluster.runtimes["node2"].storage.get_own_signed_vote(1, "PREPARE") is not None,
            timeout_s=5.0,
            desc="node2 persisting durable lock and own PREPARE",
        )
        saved_vote_before = cluster.runtimes["node2"].storage.get_own_signed_vote(1, "PREPARE")
        assert saved_vote_before is not None
        saved_bytes_before = canonical_bytes(saved_vote_before.model_dump())

        # Shut down node2 and spy on outbound /peer/prepare bytes upon restart.
        await cluster.stop_node("node2")

        rebroadcast_payloads: list[bytes] = []

        def _spy(target: NodeId, request: httpx.Request) -> None:
            if target == "node1" and request.url.path == "/peer/prepare":
                rebroadcast_payloads.append(request.content)

        cluster.router.request_observer = _spy

        restarted_node2 = await cluster.start_node("node2")
        await _wait_condition(
            lambda: len(rebroadcast_payloads) >= 1,
            timeout_s=4.0,
            desc="restarted node2 rebroadcasting saved PREPARE vote",
        )

        # Must rebroadcast exact byte-identical signed PREPARE vote and preserve durable lock.
        assert saved_bytes_before in rebroadcast_payloads
        with restarted_node2.consensus.lock:
            assert (
                restarted_node2.consensus.engine.locked_block_hash == saved_vote_before.block_hash
            )

        # Conflicting proposal at height 1 must be rejected with 409 PROPOSAL_CONFLICT.
        core_ctx = restarted_node2.core_context
        snap_core = LedgerSnapshot.genesis(core_ctx)
        tx_conflict = build_signed_transaction(
            bob_priv, chain_id=cluster.env_cfg["chain_id"], recipient=carol_addr, amount=5, nonce=1
        )
        alt_block = build_block(snap_core, [tx_conflict], core_ctx, timestamp_ms=1_763_784_001_000)
        alt_prop = Proposal.model_validate(
            make_signed_proposal(
                context=restarted_node2.consensus.context,
                block=alt_block,
                private_key_hex=cluster.env_cfg["validator_priv"]["node1"],
            )
        )
        with pytest.raises(Exception) as exc_info:
            restarted_node2.peer_ingress.handle_propose(alt_prop)
        assert getattr(exc_info.value, "status_code", None) == 409
        assert getattr(exc_info.value, "code", None) == "PROPOSAL_CONFLICT"

        # Bring node3 online -> quorum 3/4 completes and commits height 1.
        cluster.router.request_observer = None
        await cluster.start_node("node3")
        await cluster.wait_height(("node1", "node2", "node3"), 1, timeout_s=8.0)
    finally:
        await cluster.aclose()


@pytest.mark.anyio
async def test_t23_runtime_restart_after_mid_commit_rollback_and_post_commit_redelivery(
    tmp_path: Path,
) -> None:
    cluster = _InProcessCluster(
        tmp_path,
        chain_id="minivoting-w4-t23",
        start_nodes=("node1", "node2", "node3"),
    )
    alice_priv, alice_addr = cluster.env_cfg["wallets"]["alice"]
    _, bob_addr = cluster.env_cfg["wallets"]["bob"]
    tx1 = Transaction.model_validate(
        build_signed_transaction(
            alice_priv, chain_id=cluster.env_cfg["chain_id"], recipient=bob_addr, amount=35, nonce=1
        )
    )

    await cluster.start()
    try:
        assert cluster.runtimes["node1"].submit_transaction(tx1)[0] == 202
        await cluster.wait_height(("node1", "node2", "node3"), 1, timeout_s=8.0)
        finalized1 = cluster.runtimes["node1"].storage.get_finalized(1)
        assert finalized1 is not None

        # Prepare node4 DB at genesis, then inject a SQLite trigger to fail mid-commit.
        node4_db = cluster.cluster_config.get_node("node4").db_path
        node4_storage = NodeStorage(node4_db, chain_id=cluster.env_cfg["chain_id"])
        node4_storage.initialize_genesis(cluster.runtimes["node1"].genesis_record)
        with sqlite3.connect(node4_db) as conn:
            conn.execute(
                """
                CREATE TRIGGER fail_mid_commit BEFORE UPDATE ON accounts
                BEGIN
                    SELECT RAISE(ABORT, 'simulated_mid_tx_crash');
                END;
                """
            )

        # Start node4 isolated from sync while testing direct finalized rollback.
        injector = FaultInjector()
        injector.set_partitions([{"node1", "node2", "node3"}, {"node4"}])
        rt4 = NodeRuntime.create(
            node_id="node4",
            private_key_hex=cluster.env_cfg["validator_priv"]["node4"],
            genesis_record=cluster.env_cfg["genesis_record"],
            cluster_config=cluster.cluster_config,
            http_transport=HttpPeerTransport(
                "node4",
                cluster.cluster_config,
                transport=cluster.router,
                fault_injector=injector,
            ),
        )
        rt4.start(asyncio.get_running_loop())
        try:
            with pytest.raises(Exception):
                rt4.peer_ingress.handle_finalized(finalized1)

            # Atomic rollback: height stays 0 and balances are untouched.
            snap_mid = rt4.storage.load_snapshot()
            assert snap_mid.committed_height == 0
            assert snap_mid.accounts[alice_addr].balance == 1000
            assert snap_mid.accounts[bob_addr].balance == 1000
        finally:
            await rt4.aclose()

        # Remove crash fault, restart node4 cleanly -> integrity passes & syncs height 1.
        with sqlite3.connect(node4_db) as conn:
            conn.execute("DROP TRIGGER fail_mid_commit")

        node4 = await cluster.start_node("node4")
        await cluster.wait_height(("node4",), 1, timeout_s=6.0)
        assert node4.storage.load_snapshot().accounts[alice_addr].balance == 965
        assert node4.storage.load_snapshot().accounts[bob_addr].balance == 1035

        # Redelivering the same FinalizedBlock after restart is idempotent (200 duplicate).
        dup = node4.peer_ingress.handle_finalized(finalized1)
        assert dup.status_code == 200
        assert dup.receipt.outcome == "duplicate"
        assert node4.storage.load_snapshot().accounts[alice_addr].balance == 965
    finally:
        await cluster.aclose()


# =============================================================================
# 4. T24 — Lagging Follower Multi-Block Catch-Up (Real Multi-Process Uvicorn!)
# =============================================================================


def _spawn_real_nodes(
    env_cfg: dict[str, Any],
    node_ids: tuple[NodeId, ...],
) -> list[subprocess.Popen[str]]:
    procs: list[subprocess.Popen[str]] = []
    for nid in node_ids:
        child_env = os.environ.copy()
        child_env["NODE_ID"] = nid
        child_env["MINIVOTING_LIVE_MODE"] = "1"
        child_env["MINIVOTING_CONFIG_PATH"] = str(env_cfg["config_path"])
        child_env["MINIVOTING_GENESIS_PATH"] = str(env_cfg["genesis_path"])
        child_env["MINIVOTING_PEER_REQUEST_TIMEOUT_S"] = "1.0"
        child_env["MINIVOTING_PROPOSAL_TIMEOUT_S"] = "0.8"
        child_env["MINIVOTING_PREPARE_TIMEOUT_S"] = "0.3"
        child_env["MINIVOTING_COMMIT_TIMEOUT_S"] = "0.3"
        child_env["MINIVOTING_STALLED_PROBE_INTERVAL_S"] = "0.8"
        child_env["MINIVOTING_STALLED_PROBE_JITTER_S"] = "0.1"
        child_env["PYTHONPATH"] = str(PROJECT_ROOT)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "src.api.app:app",
                "--app-dir",
                str(PROJECT_ROOT),
                "--host",
                "127.0.0.1",
                "--port",
                str(env_cfg["ports"][nid]),
                "--log-level",
                "warning",
            ],
            cwd=str(PROJECT_ROOT),
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        procs.append(proc)
    return procs


def _terminate_procs(procs: list[subprocess.Popen[str]]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)


def _wait_http_ready(
    client: httpx.Client,
    urls: dict[str, str],
    node_ids: tuple[NodeId, ...],
    procs: list[subprocess.Popen[str]],
    *,
    timeout_s: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for nid, proc in zip(node_ids, procs, strict=True):
            rc = proc.poll()
            if rc is not None:
                out, err = proc.communicate(timeout=2.0)
                raise AssertionError(f"Node {nid} exited early ({rc})\n{out}\n{err}")
        ready = True
        for nid in node_ids:
            try:
                resp = client.get(f"{urls[nid]}/health")
                if resp.status_code != 200 or resp.json().get("consensus_ready") is not True:
                    ready = False
                    break
            except httpx.HTTPError:
                ready = False
                break
        if ready:
            return
        time.sleep(0.15)
    raise AssertionError(f"Nodes {node_ids} did not become ready within {timeout_s}s")


def _wait_http_height(
    client: httpx.Client,
    urls: dict[str, str],
    node_ids: tuple[NodeId, ...],
    target_height: int,
    *,
    timeout_s: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = {}
        ok = True
        for nid in node_ids:
            try:
                r = client.get(f"{urls[nid]}/status")
                if r.status_code != 200:
                    ok = False
                    last[nid] = r.status_code
                    continue
                h = r.json()["committed_height"]
                last[nid] = h
                if h < target_height:
                    ok = False
            except httpx.HTTPError as exc:
                ok = False
                last[nid] = str(exc)
        if ok:
            return
        time.sleep(0.15)
    raise AssertionError(
        f"Nodes {node_ids} did not reach height {target_height} within {timeout_s}s: {last}"
    )


def test_t24_lagging_follower_catches_up_multi_block_real_processes(tmp_path: Path) -> None:
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-t24-live")
    urls = env_cfg["urls"]
    alice_priv, alice_addr = env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = env_cfg["wallets"]["bob"]
    carol_priv, carol_addr = env_cfg["wallets"]["carol"]

    procs_123 = _spawn_real_nodes(env_cfg, ("node1", "node2", "node3"))
    procs_4: list[subprocess.Popen[str]] = []
    try:
        with httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
            _wait_http_ready(client, urls, ("node1", "node2", "node3"), procs_123)

            # Commit 3 sequential blocks while node4 is completely offline.
            txs = [
                build_signed_transaction(
                    alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=10, nonce=1
                ),
                build_signed_transaction(
                    bob_priv, chain_id=env_cfg["chain_id"], recipient=carol_addr, amount=5, nonce=1
                ),
                build_signed_transaction(
                    carol_priv,
                    chain_id=env_cfg["chain_id"],
                    recipient=alice_addr,
                    amount=3,
                    nonce=1,
                ),
            ]
            for expected_height, tx in enumerate(txs, start=1):
                sub = client.post(
                    f"{urls['node1']}/transactions",
                    content=canonical_bytes(tx),
                    headers={"Content-Type": "application/json"},
                )
                assert sub.status_code == 202
                _wait_http_height(client, urls, ("node1", "node2", "node3"), expected_height)

            # Start lagging follower node4 -> must catch up blocks 1, 2, 3 automatically!
            procs_4 = _spawn_real_nodes(env_cfg, ("node4",))
            _wait_http_height(client, urls, ("node4",), 3, timeout_s=15.0)
            _wait_http_ready(client, urls, ("node4",), procs_4, timeout_s=10.0)

            st1 = client.get(f"{urls['node1']}/status").json()
            st4 = client.get(f"{urls['node4']}/status").json()
            assert st4["committed_height"] == 3
            assert st4["tip_hash"] == st1["tip_hash"]
            assert st4["sync_state"] == "SYNCED"

            # Verify every synced block & account state matches node1 verbatim.
            for h in (1, 2, 3):
                b1 = client.get(f"{urls['node1']}/blocks/{h}").json()
                b4 = client.get(f"{urls['node4']}/blocks/{h}").json()
                assert b4["proposal"]["block_hash"] == b1["proposal"]["block_hash"]
                assert (
                    b4["proposal"]["block"]["header"]["state_hash"]
                    == (b1["proposal"]["block"]["header"]["state_hash"])
                )

            for addr in (alice_addr, bob_addr, carol_addr):
                a1 = client.get(f"{urls['node1']}/accounts/{addr}").json()
                a4 = client.get(f"{urls['node4']}/accounts/{addr}").json()
                assert a4["account"] == a1["account"]
                assert a4["tip_hash"] == a1["tip_hash"]

            m4 = client.get(f"{urls['node4']}/metrics").json()
            assert m4["transactions"]["committed"] == 3
    finally:
        _terminate_procs(procs_4)
        _terminate_procs(procs_123)


# =============================================================================
# 5. T25 — Fake / Insufficient Certificate Rejected Even on Longer Claimed Chain
# =============================================================================


@pytest.mark.anyio
async def test_t25_rejects_longer_chain_with_forged_or_insufficient_certificate(
    tmp_path: Path,
) -> None:
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-t25")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    core_ctx = ChainContext.from_genesis_record(env_cfg["genesis_record"])
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])
    alice_priv, _ = env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = env_cfg["wallets"]["bob"]
    _, carol_addr = env_cfg["wallets"]["carol"]

    tx1 = build_signed_transaction(
        alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=20, nonce=1
    )
    valid_b1 = build_block(
        LedgerSnapshot.genesis(core_ctx),
        [tx1],
        core_ctx,
        timestamp_ms=1_763_784_000_000,
    )

    # Three distinct Byzantine/invalid payloads served by a malicious peer claiming height 5:
    # A) Only 2 signatures (insufficient 3/4 quorum)
    bad_two_sigs = _make_signed_finalized_block(
        block=valid_b1,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2"),
        consensus_ctx=consensus_ctx,
    )
    # B) 3 signers but 1 forged/corrupted Ed25519 signature
    bad_forged_sig = _make_signed_finalized_block(
        block=valid_b1,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2", "node3"),
        consensus_ctx=consensus_ctx,
        corrupt_sig_for="node3",
    )
    # C) Tampered block payload after signing (header/state_hash mismatch)
    tampered_block = json.loads(json.dumps(valid_b1))
    tampered_block["header"]["state_hash"] = "f" * 64
    bad_tampered = _make_signed_finalized_block(
        block=tampered_block,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2", "node3"),
        consensus_ctx=consensus_ctx,
    )

    served_payload: dict[str, Any] = {"block": bad_two_sigs}

    def _malicious_peer_handler(request: httpx.Request) -> httpx.Response:
        # Only node2 responds, falsely advertising committed_height = 5!
        if request.url.port != env_cfg["ports"]["node2"]:
            raise httpx.ConnectError("peer offline", request=request)
        if request.url.path == "/consensus/status":
            return httpx.Response(
                200,
                json={
                    "node_id": "node2",
                    "height": 1,
                    "committed_height": 5,
                    "target_height": 6,
                    "consensus_state": "DECIDED",
                    "phase": "COMMIT",
                    "proposal_hash": valid_b1["block_hash"],
                    "prepare_count": 0,
                    "commit_count": 3,
                    "is_locked": False,
                    "observed_at_ms": 1_763_784_000_000,
                },
            )
        if request.url.path == "/blocks/1":
            return httpx.Response(200, json=served_payload["block"])
        return httpx.Response(404, json={"detail": {"code": "BLOCK_NOT_FOUND", "message": "none"}})

    transport = HttpPeerTransport(
        "node4",
        cluster_cfg,
        transport=httpx.MockTransport(_malicious_peer_handler),
    )
    rt4 = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        http_transport=transport,
    )
    rt4.start(asyncio.get_running_loop())
    try:
        for label, bad_payload in (
            ("2-signer-cert", bad_two_sigs),
            ("forged-sig", bad_forged_sig),
            ("tampered-block", bad_tampered),
        ):
            served_payload["block"] = bad_payload
            res = await rt4.sync_from_peers(hint_height=5)
            assert res.synced_blocks == 0, f"{label} should not sync"
            assert "node2" in res.rejected_peers, f"{label} should reject node2"
            assert rt4.storage.load_snapshot().committed_height == 0
            assert rt4.storage.load_snapshot().tip_hash == env_cfg["genesis_record"]["genesis_hash"]
            assert rt4.get_status().consensus_state != "SYNCING"
            assert rt4.get_status().consensus_state != "SAFETY_HALT"

        # Now commit legitimate height 1, then deliver a conflicting *valid* 3/4 proof at height 1
        # -> must trigger SAFETY_HALT (503 NODE_HALTED) per api-contract.md §3!
        valid_fin1 = FinalizedBlock.model_validate(
            _make_signed_finalized_block(
                block=valid_b1,
                validator_priv=env_cfg["validator_priv"],
                signers=("node1", "node2", "node3"),
                consensus_ctx=consensus_ctx,
            )
        )
        applied = rt4.peer_ingress.handle_finalized(valid_fin1)
        assert applied.status_code == 200
        assert applied.receipt.outcome == "applied"

        tx_alt = build_signed_transaction(
            bob_priv, chain_id=env_cfg["chain_id"], recipient=carol_addr, amount=5, nonce=1
        )
        alt_b1 = build_block(
            LedgerSnapshot.genesis(core_ctx),
            [tx_alt],
            core_ctx,
            timestamp_ms=1_763_784_001_000,
        )
        conflicting_valid_fin1 = FinalizedBlock.model_validate(
            _make_signed_finalized_block(
                block=alt_b1,
                validator_priv=env_cfg["validator_priv"],
                signers=("node1", "node2", "node3"),
                consensus_ctx=consensus_ctx,
            )
        )
        with pytest.raises(Exception) as exc_info:
            rt4.peer_ingress.handle_finalized(conflicting_valid_fin1)
        assert getattr(exc_info.value, "status_code", None) == 503
        assert getattr(exc_info.value, "code", None) == "NODE_HALTED"
        assert rt4.is_consensus_ready() is False
    finally:
        await rt4.aclose()


# =============================================================================
# 6. T26 — Local SQLite Corruption Detected on NodeRuntime Startup -> SAFETY_HALT
# =============================================================================


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "inflate_account_balance",
        "tamper_metadata_state_hash",
        "strip_certificate_signature",
        "delete_committed_tx_index",
    ],
)
def test_t26_local_sqlite_tampering_halts_node_runtime_on_startup(
    tmp_path: Path,
    tamper_kind: str,
) -> None:
    env_cfg = _setup_cluster_files(tmp_path, chain_id=f"minivoting-w4-t26-{tamper_kind[:8]}")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    core_ctx = ChainContext.from_genesis_record(env_cfg["genesis_record"])
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])
    alice_priv, alice_addr = env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = env_cfg["wallets"]["bob"]
    _, carol_addr = env_cfg["wallets"]["carol"]

    # Seed node1 SQLite with 2 legitimately committed blocks.
    base_rt = NodeRuntime.create(
        node_id="node1",
        private_key_hex=env_cfg["validator_priv"]["node1"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    app_seed = create_app(runtime=base_rt)
    with TestClient(app_seed) as client:
        assert client.get("/health").json()["consensus_ready"] is True
        tx1 = build_signed_transaction(
            alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=20, nonce=1
        )
        b1 = build_block(
            LedgerSnapshot.genesis(core_ctx), [tx1], core_ctx, timestamp_ms=1_763_784_000_000
        )
        fin1 = FinalizedBlock.model_validate(
            _make_signed_finalized_block(
                block=b1, validator_priv=env_cfg["validator_priv"], consensus_ctx=consensus_ctx
            )
        )
        assert base_rt.peer_ingress.handle_finalized(fin1).receipt.outcome == "applied"

        snap1 = base_rt.storage.load_snapshot()
        core_snap1 = LedgerSnapshot.from_accounts(
            snap1.committed_height,
            snap1.tip_hash,
            [
                {"address": a.address, "balance": a.balance, "nonce": a.nonce}
                for a in sorted(snap1.accounts.values(), key=lambda x: x.address)
            ],
        )
        tx2 = build_signed_transaction(
            bob_priv, chain_id=env_cfg["chain_id"], recipient=carol_addr, amount=10, nonce=1
        )
        b2 = build_block(core_snap1, [tx2], core_ctx, timestamp_ms=1_763_784_001_000)
        fin2 = FinalizedBlock.model_validate(
            _make_signed_finalized_block(
                block=b2, validator_priv=env_cfg["validator_priv"], consensus_ctx=consensus_ctx
            )
        )
        assert base_rt.peer_ingress.handle_finalized(fin2).receipt.outcome == "applied"

    # Directly tamper SQLite on disk while node1 is offline.
    db_path = cluster_cfg.get_node("node1").db_path
    with sqlite3.connect(db_path) as conn:
        if tamper_kind == "inflate_account_balance":
            conn.execute(
                "UPDATE accounts SET balance = 999999 WHERE chain_id = ? AND address = ?",
                (env_cfg["chain_id"], alice_addr),
            )
        elif tamper_kind == "tamper_metadata_state_hash":
            conn.execute(
                "UPDATE node_metadata SET value = ? WHERE key = 'state_hash'",
                ("e" * 64,),
            )
        elif tamper_kind == "strip_certificate_signature":
            raw_cert = conn.execute(
                "SELECT certificate_json FROM blocks WHERE chain_id = ? AND height = 1",
                (env_cfg["chain_id"],),
            ).fetchone()[0]
            cert_obj = json.loads(raw_cert)
            cert_obj["signatures"].pop("node3")
            conn.execute(
                "UPDATE blocks SET certificate_json = ? WHERE chain_id = ? AND height = 1",
                (json.dumps(cert_obj), env_cfg["chain_id"]),
            )
        elif tamper_kind == "delete_committed_tx_index":
            conn.execute(
                "DELETE FROM committed_transactions WHERE chain_id = ? AND height = 2",
                (env_cfg["chain_id"],),
            )

    # Restart node1: startup integrity verification MUST enter SAFETY_HALT before voting!
    restarted_rt = NodeRuntime.create(
        node_id="node1",
        private_key_hex=env_cfg["validator_priv"]["node1"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    app_restarted = create_app(runtime=restarted_rt)

    tx3 = build_signed_transaction(
        alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=5, nonce=2
    )
    with TestClient(app_restarted) as client:
        assert restarted_rt.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert restarted_rt.halt_reason is not None
        assert "CORRUPTED_LEDGER" in restarted_rt.halt_reason

        # /health is 200 with consensus_ready=False
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["consensus_ready"] is False

        # /status and POST /transactions must return 503 NODE_HALTED
        st = client.get("/status")
        assert st.status_code == 503
        assert st.json()["detail"]["code"] == "NODE_HALTED"

        sub = client.post(
            "/transactions",
            content=canonical_bytes(tx3),
            headers={"Content-Type": "application/json"},
        )
        assert sub.status_code == 503
        assert sub.json()["detail"]["code"] == "NODE_HALTED"

        # Tampered ledger reads must also refuse with 503 NODE_HALTED (api-contract.md §2)
        assert client.get(f"/accounts/{alice_addr}").status_code == 503
        assert client.get("/blocks").status_code == 503
        assert client.get("/blocks/1").status_code == 503

        # Peer vote ingress must refuse with 503 NODE_HALTED (zero blind voting!)
        vote3 = make_signed_vote(
            context=consensus_ctx,
            height=3,
            phase="PREPARE",
            block_hash="b" * 64,
            sender_id="node2",
            private_key_hex=env_cfg["validator_priv"]["node2"],
        )
        peer_resp = client.post(
            "/peer/prepare",
            content=canonical_bytes(vote3),
            headers={"Content-Type": "application/json"},
        )
        assert peer_resp.status_code == 503
        assert peer_resp.json()["detail"]["code"] == "NODE_HALTED"

        # GET /metrics remains 200 readable and shows zero outbound consensus messages!
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        m = metrics.json()
        assert m["peer"]["propose"]["sent"] == 0
        assert m["peer"]["prepare"]["sent"] == 0
        assert m["peer"]["commit"]["sent"] == 0


# =============================================================================
# 7. T30 — Wire Limits, Future Height, Early Buffer Cap & Middleware TxCounters
# =============================================================================


def test_t30_wire_limits_future_height_early_buffer_cap_and_middleware_tx_counters(
    tmp_path: Path,
) -> None:
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-t30")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])

    runtime = NodeRuntime.create(
        node_id="node2",
        private_key_hex=env_cfg["validator_priv"]["node2"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    app = create_app(runtime=runtime)

    with TestClient(app) as client:
        # 1. Oversized POST /transactions (> 4 KiB) -> 413 PAYLOAD_TOO_LARGE + counted in TxCounters
        oversized_tx = b'{"pad":"' + (b"x" * 5000) + b'"}'
        r_big_tx = client.post(
            "/transactions",
            content=oversized_tx,
            headers={"Content-Type": "application/json"},
        )
        assert r_big_tx.status_code == 413
        assert r_big_tx.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

        # 2. Malformed JSON & wrong Content-Type on POST /transactions -> counted in TxCounters
        r_bad_json = client.post(
            "/transactions",
            content=b'{"broken":',
            headers={"Content-Type": "application/json"},
        )
        assert r_bad_json.status_code == 400
        assert r_bad_json.json()["detail"]["code"] == "MALFORMED_JSON"

        r_bad_ct = client.post(
            "/transactions",
            content=b"{}",
            headers={"Content-Type": "text/plain"},
        )
        assert r_bad_ct.status_code == 415
        assert r_bad_ct.json()["detail"]["code"] == "UNSUPPORTED_MEDIA_TYPE"

        tx_metrics = client.get("/metrics").json()["transactions"]
        assert tx_metrics["submitted"] == 3
        assert tx_metrics["rejected"] == 3
        assert tx_metrics["admitted"] == 0

        # 3. Oversized POST /peer/propose (> 512 KiB) -> 413 PAYLOAD_TOO_LARGE
        oversized_prop = b'{"pad":"' + (b"y" * (512 * 1024 + 64)) + b'"}'
        r_big_prop = client.post(
            "/peer/propose",
            content=oversized_prop,
            headers={"Content-Type": "application/json"},
        )
        assert r_big_prop.status_code == 413
        assert r_big_prop.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

        # 4. Future-height vote (height = 3 while target_height = 1) -> 409 HEIGHT_AHEAD
        future_vote = make_signed_vote(
            context=consensus_ctx,
            height=3,
            phase="PREPARE",
            block_hash="1" * 64,
            sender_id="node1",
            private_key_hex=env_cfg["validator_priv"]["node1"],
        )
        r_future = client.post(
            "/peer/prepare",
            content=canonical_bytes(future_vote),
            headers={"Content-Type": "application/json"},
        )
        assert r_future.status_code == 409
        assert r_future.json()["detail"]["code"] == "HEIGHT_AHEAD"

        # 5. Early-vote buffer cap at target_height (max 2 hashes per sender/phase -> 3rd is 429)
        for fill_char in ("a", "b"):
            early_v = make_signed_vote(
                context=consensus_ctx,
                height=1,
                phase="PREPARE",
                block_hash=fill_char * 64,
                sender_id="node3",
                private_key_hex=env_cfg["validator_priv"]["node3"],
            )
            resp = client.post(
                "/peer/prepare",
                content=canonical_bytes(early_v),
                headers={"Content-Type": "application/json"},
            )
            assert resp.status_code == 202
            assert resp.json()["outcome"] == "buffered"

        third_hash_vote = make_signed_vote(
            context=consensus_ctx,
            height=1,
            phase="PREPARE",
            block_hash="c" * 64,
            sender_id="node3",
            private_key_hex=env_cfg["validator_priv"]["node3"],
        )
        r_full = client.post(
            "/peer/prepare",
            content=canonical_bytes(third_hash_vote),
            headers={"Content-Type": "application/json"},
        )
        assert r_full.status_code == 429
        assert r_full.json()["detail"]["code"] == "EARLY_BUFFER_FULL"
        assert r_full.headers.get("retry-after") == "2"


# =============================================================================
# 8. P2 Regression Tests — Transient STORAGE_BUSY vs SAFETY_HALT Recovery
# =============================================================================


@pytest.mark.anyio
async def test_p2_startup_integrity_reraises_storage_busy_without_halting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient SQLITE_BUSY during startup integrity check must NOT trigger SAFETY_HALT."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p2-busy")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    runtime = NodeRuntime.create(
        node_id="node1",
        private_key_hex=env_cfg["validator_priv"]["node1"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )

    real_load_bundle = runtime.storage.load_integrity_bundle

    def _busy_load_bundle() -> Any:
        raise StorageBusyError("simulated transient SQLITE_BUSY during startup")

    monkeypatch.setattr(runtime.storage, "load_integrity_bundle", _busy_load_bundle)

    # verify_startup_integrity() and start() must re-raise StorageBusyError without halting.
    with pytest.raises(StorageBusyError):
        runtime.verify_startup_integrity()
    assert runtime.consensus.engine.state != ConsensusState.SAFETY_HALT
    assert runtime.halt_reason is None
    runtime.ensure_ledger_readable()

    with pytest.raises(StorageBusyError):
        runtime.start(asyncio.get_running_loop())
    assert runtime.consensus.engine.state != ConsensusState.SAFETY_HALT
    assert runtime.halt_reason is None

    # Once SQLite lock contention clears, startup succeeds normally.
    monkeypatch.setattr(runtime.storage, "load_integrity_bundle", real_load_bundle)
    runtime.start(asyncio.get_running_loop())
    try:
        assert runtime.is_consensus_ready() is True
        assert runtime.get_status().consensus_state == "WAIT_PROPOSAL"
    finally:
        await runtime.aclose()


@pytest.mark.anyio
async def test_p2_sync_finally_recovers_from_storage_busy_and_reports_node_halted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BlockSyncManager finally block handles STORAGE_BUSY (no stuck SYNCING) and NODE_HALTED."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p2-sync-exit")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    core_ctx = ChainContext.from_genesis_record(env_cfg["genesis_record"])
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])
    alice_priv, _ = env_cfg["wallets"]["alice"]
    _, bob_addr = env_cfg["wallets"]["bob"]

    tx1 = build_signed_transaction(
        alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=15, nonce=1
    )
    b1 = build_block(
        LedgerSnapshot.genesis(core_ctx),
        [tx1],
        core_ctx,
        timestamp_ms=1_763_784_000_000,
    )
    fin1 = _make_signed_finalized_block(
        block=b1,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2", "node3"),
        consensus_ctx=consensus_ctx,
    )

    # Peer advertises height 2 and serves block 1, but height 2 returns 404 so sync exits
    # mid-run while engine.state == ConsensusState.SYNCING and synced_blocks == 1.
    def _partial_peer_handler(request: httpx.Request) -> httpx.Response:
        if request.url.port != env_cfg["ports"]["node2"]:
            raise httpx.ConnectError("peer offline", request=request)
        if request.url.path == "/consensus/status":
            return httpx.Response(
                200,
                json={
                    "node_id": "node2",
                    "height": 1,
                    "committed_height": 2,
                    "target_height": 3,
                    "consensus_state": "DECIDED",
                    "phase": "COMMIT",
                    "proposal_hash": b1["block_hash"],
                    "prepare_count": 0,
                    "commit_count": 3,
                    "is_locked": False,
                    "observed_at_ms": 1_763_784_000_000,
                },
            )
        if request.url.path == "/blocks/1":
            return httpx.Response(200, json=fin1)
        return httpx.Response(404, json={"detail": {"code": "BLOCK_NOT_FOUND", "message": "none"}})

    # Case 1: engine.start() raises STORAGE_BUSY in finally -> must exit SYNCING to WAIT_PROPOSAL.
    rt_busy = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        http_transport=HttpPeerTransport(
            "node4",
            cluster_cfg,
            transport=httpx.MockTransport(_partial_peer_handler),
        ),
    )
    rt_busy.start(asyncio.get_running_loop())
    await _stop_sync_monitor(rt_busy)
    try:

        def _start_busy() -> None:
            raise ConsensusError("STORAGE_BUSY", "simulated db busy in finally", status_code=503)

        monkeypatch.setattr(rt_busy.consensus.engine, "start", _start_busy)
        res_busy = await rt_busy.sync_from_peers(hint_height=2)
        assert res_busy.status == "SYNCED"
        assert res_busy.committed_height == 1
        assert res_busy.synced_blocks == 1
        assert res_busy.error_code == "STORAGE_BUSY"
        assert rt_busy.consensus.engine.state == ConsensusState.WAIT_PROPOSAL
        assert rt_busy.is_consensus_ready() is True
    finally:
        await rt_busy.aclose()

    # Case 2: engine.start() raises NODE_HALTED in finally -> must return SyncResult(HALTED).
    db_path_halted = tmp_path / "data" / "node4_halted" / "ledger.sqlite"
    storage_halted = NodeStorage(db_path_halted, chain_id=env_cfg["chain_id"])
    rt_halted = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        storage=storage_halted,
        http_transport=HttpPeerTransport(
            "node4",
            cluster_cfg,
            transport=httpx.MockTransport(_partial_peer_handler),
        ),
    )
    rt_halted.start(asyncio.get_running_loop())
    try:

        def _start_halted() -> None:
            rt_halted.consensus.engine.state = ConsensusState.SAFETY_HALT
            raise ConsensusError("NODE_HALTED", "simulated recovery corruption", status_code=503)

        monkeypatch.setattr(rt_halted.consensus.engine, "start", _start_halted)
        res_halted = await rt_halted.sync_from_peers(hint_height=2)
        assert res_halted.status == "HALTED"
        assert res_halted.committed_height == 1
        assert res_halted.synced_blocks == 1
        assert res_halted.error_code == "NODE_HALTED"
        assert rt_halted.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert rt_halted.is_consensus_ready() is False
    finally:
        await rt_halted.aclose()


# =============================================================================
# 9. Review Regression Tests (P1 Halt/Sync-Lock & P2 Verified Gap/Budget/Timestamp)
# =============================================================================


def _build_two_finalized_blocks(
    env_cfg: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build two sequential signed FinalizedBlocks (heights 1 and 2) from dev genesis."""
    core_ctx = ChainContext.from_genesis_record(env_cfg["genesis_record"])
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])
    alice_priv, _ = env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = env_cfg["wallets"]["bob"]
    _, carol_addr = env_cfg["wallets"]["carol"]

    snap0 = LedgerSnapshot.genesis(core_ctx)
    tx1 = build_signed_transaction(
        alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=15, nonce=1
    )
    b1 = build_block(snap0, [tx1], core_ctx, timestamp_ms=1_763_784_000_000)
    fin1 = _make_signed_finalized_block(
        block=b1,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2", "node3"),
        consensus_ctx=consensus_ctx,
    )

    from src.core.execution import execute_block

    exec1 = execute_block(snap0, [tx1], core_ctx)
    snap1 = LedgerSnapshot(
        committed_height=1,
        tip_hash=b1["block_hash"],
        state_hash=exec1.state_hash,
        accounts=tuple(exec1.accounts),
    )
    tx2 = build_signed_transaction(
        bob_priv, chain_id=env_cfg["chain_id"], recipient=carol_addr, amount=10, nonce=1
    )
    b2 = build_block(snap1, [tx2], core_ctx, timestamp_ms=1_763_784_002_000)
    fin2 = _make_signed_finalized_block(
        block=b2,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2", "node3"),
        consensus_ctx=consensus_ctx,
    )
    return b1, fin1, b2, fin2


async def _stop_sync_monitor(runtime: NodeRuntime) -> None:
    """Stop periodic background sync monitor so tests drive exact single sync runs."""
    task = runtime._sync_monitor_task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    runtime._sync_monitor_task = None


@pytest.mark.anyio
async def test_p1_sync_storage_unavailable_keeps_safety_halt_and_storage_busy_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1: Severe StorageUnavailableError during sync keeps SAFETY_HALT; STORAGE_BUSY retries."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p1-halt")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    b1, fin1, b2, fin2 = _build_two_finalized_blocks(env_cfg)
    prop1 = Proposal.model_validate(fin1["proposal"])
    prop2 = Proposal.model_validate(fin2["proposal"])

    def _peer_handler(request: httpx.Request) -> httpx.Response:
        if request.url.port != env_cfg["ports"]["node2"]:
            raise httpx.ConnectError("peer offline", request=request)
        if request.url.path == "/consensus/status":
            return httpx.Response(
                200,
                json={
                    "node_id": "node2",
                    "height": 1,
                    "committed_height": 2,
                    "target_height": 3,
                    "consensus_state": "DECIDED",
                    "phase": "COMMIT",
                    "proposal_hash": b2["block_hash"],
                    "prepare_count": 0,
                    "commit_count": 3,
                    "is_locked": False,
                    "observed_at_ms": 1_763_784_002_000,
                },
            )
        if request.url.path == "/blocks/1":
            return httpx.Response(200, json=fin1)
        if request.url.path == "/blocks/2":
            return httpx.Response(200, json=fin2)
        return httpx.Response(404, json={"detail": {"code": "BLOCK_NOT_FOUND", "message": "none"}})

    # Case A: StorageUnavailableError on first block (height 1) must keep SAFETY_HALT.
    rt_first = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        storage=NodeStorage(
            tmp_path / "data" / "n4_first" / "ledger.sqlite", chain_id=env_cfg["chain_id"]
        ),
        http_transport=HttpPeerTransport(
            "node4", cluster_cfg, transport=httpx.MockTransport(_peer_handler)
        ),
    )
    rt_first.start(asyncio.get_running_loop())
    await _stop_sync_monitor(rt_first)
    try:
        real_apply = rt_first.storage.apply_committed_block

        def _fail_unavailable(*_args: Any, **_kwargs: Any) -> Any:
            raise StorageUnavailableError("simulated disk I/O error on height 1")

        monkeypatch.setattr(rt_first.storage, "apply_committed_block", _fail_unavailable)
        res = await rt_first.sync_from_peers()
        assert res.status == "HALTED"
        assert res.error_code == "NODE_HALTED"
        assert res.committed_height == 0

        # Restore write function: node MUST stay halted and refuse to sign PREPARE.
        monkeypatch.setattr(rt_first.storage, "apply_committed_block", real_apply)
        assert rt_first.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert rt_first.halt_reason is not None
        assert rt_first.is_consensus_ready() is False
        assert rt_first.get_health().consensus_ready is False
        with pytest.raises(ConsensusError) as status_exc:
            rt_first.get_status()
        assert status_exc.value.status_code == 503
        assert status_exc.value.code == "NODE_HALTED"

        with pytest.raises(PeerIngressError) as prop_exc:
            rt_first.peer_ingress.handle_propose(prop1)
        assert prop_exc.value.status_code == 503
        assert prop_exc.value.code == "NODE_HALTED"
        rt_first._handle_fetched_proposal(fin1["proposal"], "node1")
        assert rt_first.storage.get_own_signed_vote(1, "PREPARE") is None
    finally:
        await rt_first.aclose()

    # Case B: StorageUnavailableError on height 2 after committing height 1 must keep SAFETY_HALT.
    rt_second = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        storage=NodeStorage(
            tmp_path / "data" / "n4_second" / "ledger.sqlite", chain_id=env_cfg["chain_id"]
        ),
        http_transport=HttpPeerTransport(
            "node4", cluster_cfg, transport=httpx.MockTransport(_peer_handler)
        ),
    )
    rt_second.start(asyncio.get_running_loop())
    await _stop_sync_monitor(rt_second)
    try:
        real_apply2 = rt_second.storage.apply_committed_block

        def _fail_on_h2(finalized: FinalizedBlock, base: Any, result: Any) -> Any:
            if finalized.proposal.height == 2:
                raise StorageUnavailableError("simulated disk I/O error on height 2")
            return real_apply2(finalized, base, result)

        monkeypatch.setattr(rt_second.storage, "apply_committed_block", _fail_on_h2)
        res2 = await rt_second.sync_from_peers()
        assert res2.status == "HALTED"
        assert res2.error_code == "NODE_HALTED"
        assert res2.committed_height == 1
        assert res2.synced_blocks == 1

        monkeypatch.setattr(rt_second.storage, "apply_committed_block", real_apply2)
        assert rt_second.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert rt_second.is_consensus_ready() is False
        with pytest.raises(ConsensusError) as status_exc2:
            rt_second.get_status()
        assert status_exc2.value.status_code == 503
        assert status_exc2.value.code == "NODE_HALTED"

        with pytest.raises(PeerIngressError) as prop_exc2:
            rt_second.peer_ingress.handle_propose(prop2)
        assert prop_exc2.value.status_code == 503
        assert prop_exc2.value.code == "NODE_HALTED"
        assert rt_second.storage.get_own_signed_vote(2, "PREPARE") is None
    finally:
        await rt_second.aclose()

    # Case C (contrast): Transient StorageBusyError must NOT halt and must recover on retry.
    rt_busy = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        storage=NodeStorage(
            tmp_path / "data" / "n4_busy" / "ledger.sqlite", chain_id=env_cfg["chain_id"]
        ),
        http_transport=HttpPeerTransport(
            "node4", cluster_cfg, transport=httpx.MockTransport(_peer_handler)
        ),
    )
    rt_busy.start(asyncio.get_running_loop())
    await _stop_sync_monitor(rt_busy)
    try:
        real_apply_busy = rt_busy.storage.apply_committed_block

        def _raise_busy(*_args: Any, **_kwargs: Any) -> Any:
            raise StorageBusyError("simulated SQLITE_BUSY during sync commit")

        monkeypatch.setattr(rt_busy.storage, "apply_committed_block", _raise_busy)
        res_busy = await rt_busy.sync_from_peers()
        assert res_busy.status == "FAILED"
        assert res_busy.error_code == "STORAGE_BUSY"
        assert res_busy.committed_height == 0
        assert rt_busy.consensus.engine.state == ConsensusState.WAIT_PROPOSAL
        assert rt_busy.is_consensus_ready() is True

        # Once DB lock clears, next sync converges cleanly to height 2.
        monkeypatch.setattr(rt_busy.storage, "apply_committed_block", real_apply_busy)
        res_ok = await rt_busy.sync_from_peers()
        assert res_ok.status == "SYNCED"
        assert res_ok.committed_height == 2
        assert res_ok.synced_blocks == 2
        assert rt_busy.get_status().sync_state == "SYNCED"
    finally:
        await rt_busy.aclose()


@pytest.mark.anyio
async def test_p1_concurrent_propose_vote_and_fetched_proposal_blocked_during_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #2: Concurrent handle_propose/handle_vote/fetched_proposal cannot sign during SYNCING."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p1-race")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])
    _b1, fin1, b2, fin2 = _build_two_finalized_blocks(env_cfg)
    prop2 = Proposal.model_validate(fin2["proposal"])
    vote2 = Vote.model_validate(
        make_signed_vote(
            context=consensus_ctx,
            height=2,
            phase="PREPARE",
            block_hash=b2["block_hash"],
            sender_id="node1",
            private_key_hex=env_cfg["validator_priv"]["node1"],
        )
    )

    def _peer_handler(request: httpx.Request) -> httpx.Response:
        if request.url.port != env_cfg["ports"]["node2"]:
            raise httpx.ConnectError("peer offline", request=request)
        if request.url.path == "/consensus/status":
            return httpx.Response(
                200,
                json={
                    "node_id": "node2",
                    "height": 1,
                    "committed_height": 2,
                    "target_height": 3,
                    "consensus_state": "DECIDED",
                    "phase": "COMMIT",
                    "proposal_hash": b2["block_hash"],
                    "prepare_count": 0,
                    "commit_count": 3,
                    "is_locked": False,
                    "observed_at_ms": 1_763_784_002_000,
                },
            )
        if request.url.path == "/blocks/1":
            return httpx.Response(200, json=fin1)
        if request.url.path == "/blocks/2":
            return httpx.Response(200, json=fin2)
        return httpx.Response(404, json={"detail": {"code": "BLOCK_NOT_FOUND", "message": "none"}})

    runtime = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        http_transport=HttpPeerTransport(
            "node4", cluster_cfg, transport=httpx.MockTransport(_peer_handler)
        ),
    )

    # Coordinate sync pausing inside fetch_finalized(height=2) while engine.state == SYNCING,
    # AND test a worker thread racing against consensus.lock right as height 1 commits.
    h2_fetch_entered = asyncio.Event()
    allow_h2_fetch = asyncio.Event()
    real_fetch_finalized = runtime.transport.fetch_finalized
    real_apply = runtime.storage.apply_committed_block
    commit1_entered = threading.Event()
    race_thread_entered = threading.Event()

    async def _gated_fetch_finalized(peer_id: NodeId, height: int) -> FinalizedBlock | None:
        if height == 2:
            h2_fetch_entered.set()
            await allow_h2_fetch.wait()
        return await real_fetch_finalized(peer_id, height)

    def _apply_with_race_window(finalized: FinalizedBlock, base: Any, result: Any) -> Any:
        res = real_apply(finalized, base, result)
        if finalized.proposal.height == 1:
            commit1_entered.set()
            race_thread_entered.wait(timeout=3.0)
            time.sleep(0.03)
        return res

    monkeypatch.setattr(runtime.transport, "fetch_finalized", _gated_fetch_finalized)
    monkeypatch.setattr(runtime.storage, "apply_committed_block", _apply_with_race_window)
    runtime.start(asyncio.get_running_loop())
    await _stop_sync_monitor(runtime)
    try:
        # Thread 1 races directly on consensus.lock during height-1 commit -> SYNCING transition.
        race_outcome: dict[str, Any] = {}

        def _lock_race_propose_worker() -> None:
            assert commit1_entered.wait(timeout=5.0)
            race_thread_entered.set()
            try:
                race_outcome["resp"] = runtime.peer_ingress.handle_propose(prop2)
            except PeerIngressError as exc:
                race_outcome["err"] = exc

        # Threads 2 & 3 fire once height-2 fetch is actively awaiting while engine.state == SYNCING.
        thread_ready = threading.Event()
        release_thread = threading.Event()
        propose_outcome: dict[str, Any] = {}
        vote_outcome: dict[str, Any] = {}

        def _propose_worker() -> None:
            thread_ready.set()
            release_thread.wait(timeout=5.0)
            try:
                propose_outcome["resp"] = runtime.peer_ingress.handle_propose(prop2)
            except PeerIngressError as exc:
                propose_outcome["err"] = exc

        def _vote_worker() -> None:
            release_thread.wait(timeout=5.0)
            try:
                vote_outcome["resp"] = runtime.peer_ingress.handle_vote(
                    vote2, expected_phase="PREPARE"
                )
            except PeerIngressError as exc:
                vote_outcome["err"] = exc

        t_race = threading.Thread(target=_lock_race_propose_worker, daemon=True)
        t_prop = threading.Thread(target=_propose_worker, daemon=True)
        t_vote = threading.Thread(target=_vote_worker, daemon=True)
        t_race.start()
        t_prop.start()
        t_vote.start()
        assert thread_ready.wait(timeout=3.0)

        sync_task = asyncio.create_task(runtime.sync_from_peers())
        await asyncio.wait_for(h2_fetch_entered.wait(), timeout=3.0)
        assert runtime.consensus.engine.state == ConsensusState.SYNCING
        assert runtime.storage.load_snapshot().committed_height == 1

        # Fire concurrent handle_propose, handle_vote, and fetched_proposal callback while SYNCING.
        release_thread.set()
        await asyncio.to_thread(t_race.join, 5.0)
        await asyncio.to_thread(t_prop.join, 5.0)
        await asyncio.to_thread(t_vote.join, 5.0)
        runtime._handle_fetched_proposal(fin2["proposal"], "node1")

        assert isinstance(race_outcome.get("err"), PeerIngressError)
        assert race_outcome["err"].status_code == 503
        assert race_outcome["err"].code == "NODE_SYNCING"
        assert isinstance(propose_outcome.get("err"), PeerIngressError)
        assert propose_outcome["err"].status_code == 503
        assert propose_outcome["err"].code == "NODE_SYNCING"
        assert isinstance(vote_outcome.get("err"), PeerIngressError)
        assert vote_outcome["err"].status_code == 503
        assert vote_outcome["err"].code == "NODE_SYNCING"
        assert runtime.consensus.engine.state == ConsensusState.SYNCING
        assert runtime.storage.get_own_signed_vote(2, "PREPARE") is None

        # Resume height 2 fetch; sync completes and node returns to normal consensus.
        allow_h2_fetch.set()
        sync_res = await asyncio.wait_for(sync_task, timeout=5.0)
        assert sync_res.status == "SYNCED"
        assert sync_res.committed_height == 2
        assert runtime.consensus.engine.state == ConsensusState.WAIT_PROPOSAL
        assert runtime.is_consensus_ready() is True
    finally:
        commit1_entered.set()
        race_thread_entered.set()
        release_thread.set()
        allow_h2_fetch.set()
        await runtime.aclose()


@pytest.mark.anyio
async def test_p2_verified_gap_never_reports_synced_until_missing_block_commits(
    tmp_path: Path,
) -> None:
    """P2 #3: Verified 202 proof blocks SYNCED until missing height commits."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p2-gap")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    _b1, fin1, b2, fin2 = _build_two_finalized_blocks(env_cfg)
    fin2_model = FinalizedBlock.model_validate(fin2)
    serve_block_2 = {"enabled": False}

    def _peer_handler(request: httpx.Request) -> httpx.Response:
        if request.url.port != env_cfg["ports"]["node2"]:
            raise httpx.ConnectError("peer offline", request=request)
        if request.url.path == "/consensus/status":
            return httpx.Response(
                200,
                json={
                    "node_id": "node2",
                    "height": 1,
                    "committed_height": 2 if serve_block_2["enabled"] else 1,
                    "target_height": 3 if serve_block_2["enabled"] else 2,
                    "consensus_state": "DECIDED",
                    "phase": "COMMIT",
                    "proposal_hash": b2["block_hash"],
                    "prepare_count": 0,
                    "commit_count": 3,
                    "is_locked": False,
                    "observed_at_ms": 1_763_784_002_000,
                },
            )
        if request.url.path == "/blocks/1":
            return httpx.Response(200, json=fin1)
        if request.url.path == "/blocks/2" and serve_block_2["enabled"]:
            return httpx.Response(200, json=fin2)
        return httpx.Response(404, json={"detail": {"code": "BLOCK_NOT_FOUND", "message": "none"}})

    runtime = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        http_transport=HttpPeerTransport(
            "node4", cluster_cfg, transport=httpx.MockTransport(_peer_handler)
        ),
    )
    runtime.start(asyncio.get_running_loop())
    await _stop_sync_monitor(runtime)
    try:
        # Deliver cryptographically verified height-2 FinalizedBlock while node4 is at height 0.
        resp = runtime.peer_ingress.handle_finalized(fin2_model)
        assert resp.status_code == 202
        assert resp.receipt.outcome == "sync-required"
        assert runtime.sync_manager.verified_target_height == 2

        # Wait until the scheduled sync run finishes with block 1 committed and block 2 still 404.
        await _wait_condition(
            lambda: (
                runtime.sync_manager.last_result is not None
                and runtime.sync_manager.last_result.committed_height == 1
                and runtime.sync_manager._active_task is None
            ),
            timeout_s=5.0,
            desc="partial sync run completing at height 1",
        )
        partial_res = runtime.sync_manager.last_result
        assert partial_res is not None
        assert partial_res.committed_height == 1
        assert partial_res.status == "PARTIAL"
        assert partial_res.status != "SYNCED"

        status_while_missing = runtime.get_status()
        assert status_while_missing.committed_height == 1
        assert status_while_missing.sync_state == "SYNCING"

        # Once peer has block 2, sync reaches height 2 with exact tip/state hash & single apply.
        serve_block_2["enabled"] = True
        full_res = await runtime.sync_from_peers()
        assert full_res.status == "SYNCED"
        assert full_res.committed_height == 2
        assert full_res.synced_blocks == 1

        status_synced = runtime.get_status()
        assert status_synced.committed_height == 2
        assert status_synced.tip_hash == b2["block_hash"]
        assert status_synced.sync_state == "SYNCED"
        assert runtime.storage.load_snapshot().state_hash == b2["header"]["state_hash"]
        assert runtime.get_metrics().transactions.committed == 2
    finally:
        await runtime.aclose()

    # Contrast: unsigned /status claiming higher height must NOT set verified gap or pause voting.
    def _unsigned_only_peer(request: httpx.Request) -> httpx.Response:
        if request.url.port != env_cfg["ports"]["node2"]:
            raise httpx.ConnectError("peer offline", request=request)
        if request.url.path == "/consensus/status":
            return httpx.Response(
                200,
                json={
                    "node_id": "node2",
                    "height": 1,
                    "committed_height": 9,
                    "target_height": 10,
                    "consensus_state": "WAIT_PROPOSAL",
                    "phase": "PROPOSE",
                    "proposal_hash": None,
                    "prepare_count": 0,
                    "commit_count": 0,
                    "is_locked": False,
                    "observed_at_ms": 1_763_784_002_000,
                },
            )
        return httpx.Response(404, json={"detail": {"code": "BLOCK_NOT_FOUND", "message": "none"}})

    rt_unsigned = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
        storage=NodeStorage(
            tmp_path / "data" / "n4_unsigned" / "ledger.sqlite", chain_id=env_cfg["chain_id"]
        ),
        http_transport=HttpPeerTransport(
            "node4", cluster_cfg, transport=httpx.MockTransport(_unsigned_only_peer)
        ),
    )
    rt_unsigned.start(asyncio.get_running_loop())
    await _stop_sync_monitor(rt_unsigned)
    try:
        res_u = await rt_unsigned.sync_from_peers()
        assert res_u.status == "FAILED"
        assert rt_unsigned.sync_manager.verified_target_height == 0
        assert rt_unsigned.get_status().sync_state == "SYNCED"
        assert rt_unsigned.is_consensus_ready() is True
        # Voting is NOT paused solely because of an unsigned peer status claim.
        prop_resp = rt_unsigned.peer_ingress.handle_propose(
            Proposal.model_validate(fin1["proposal"])
        )
        assert prop_resp.receipt.outcome == "accepted"
    finally:
        await rt_unsigned.aclose()


@pytest.mark.anyio
async def test_p2_sync_request_budget_enforced_across_probe_fallback_and_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #4a: max_requests_per_run caps ALL transport calls including probe & fallback."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p2-budget")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    b1, fin1, _b2, _fin2 = _build_two_finalized_blocks(env_cfg)
    fin1_model = FinalizedBlock.model_validate(fin1)

    runtime = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    calls = {"peer_status": 0, "node_status": 0, "finalized": 0}

    async def _fake_peer_status(peer_id: NodeId, height: int) -> None:
        calls["peer_status"] += 1
        return None

    async def _fake_node_status(peer_id: NodeId) -> NodeStatus:
        calls["node_status"] += 1
        return NodeStatus(
            protocol_version=PROTOCOL_VERSION,
            chain_id=env_cfg["chain_id"],
            node_id=peer_id,
            leader_id="node1",
            committed_height=1,
            tip_hash=b1["block_hash"],
            target_height=2,
            consensus_state="WAIT_PROPOSAL",
            phase="PROPOSE",
            sync_state="SYNCED",
            observed_at_ms=1_763_784_000_000,
        )

    async def _fake_fetch_finalized(peer_id: NodeId, height: int) -> FinalizedBlock | None:
        calls["finalized"] += 1
        return fin1_model if height == 1 else None

    monkeypatch.setattr(runtime.transport, "fetch_peer_status", _fake_peer_status)
    monkeypatch.setattr(runtime.transport, "fetch_node_status", _fake_node_status)
    monkeypatch.setattr(runtime.transport, "fetch_finalized", _fake_fetch_finalized)

    sync_mgr = BlockSyncManager(
        node_id="node4",
        cluster_config=cluster_cfg,
        transport=runtime.transport,
        consensus=runtime.consensus,
        storage=runtime.storage,
        clock=runtime.clock,
        max_requests_per_run=4,
        run_deadline_s=5.0,
    )
    runtime.start(asyncio.get_running_loop())
    await _stop_sync_monitor(runtime)
    calls["peer_status"] = 0
    calls["node_status"] = 0
    calls["finalized"] = 0
    try:
        res = await sync_mgr.sync_to_height()
        actual_calls = calls["peer_status"] + calls["node_status"] + calls["finalized"]
        assert actual_calls == res.requests_made
        assert actual_calls <= 4
        assert calls["finalized"] == 0
        assert res.status == "FAILED"
        assert res.error_code == "SYNC_BUDGET_EXHAUSTED"
    finally:
        await sync_mgr.aclose()
        await runtime.aclose()


@pytest.mark.anyio
async def test_p2_sync_run_deadline_aborts_hung_probe_and_releases_sync_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #4b: run_deadline_s bounds peer probes, cancels hung tasks, and releases _sync_lock."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-p2-deadline")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    b1, fin1, _b2, _fin2 = _build_two_finalized_blocks(env_cfg)
    fin1_model = FinalizedBlock.model_validate(fin1)

    runtime = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    never_set = asyncio.Event()
    cancelled_probes = 0

    async def _hung_peer_status(peer_id: NodeId, height: int) -> None:
        nonlocal cancelled_probes
        try:
            await never_set.wait()
        except asyncio.CancelledError:
            cancelled_probes += 1
            raise
        return None

    monkeypatch.setattr(runtime.transport, "fetch_peer_status", _hung_peer_status)

    sync_mgr = BlockSyncManager(
        node_id="node4",
        cluster_config=cluster_cfg,
        transport=runtime.transport,
        consensus=runtime.consensus,
        storage=runtime.storage,
        clock=runtime.clock,
        max_requests_per_run=16,
        run_deadline_s=0.1,
    )
    runtime.start(asyncio.get_running_loop())
    await _stop_sync_monitor(runtime)
    cancelled_probes = 0
    try:
        t0 = time.monotonic()
        res_timeout = await sync_mgr.sync_to_height()
        elapsed = time.monotonic() - t0

        assert elapsed < 0.5, f"Hung probe was not aborted within deadline: elapsed={elapsed:.3f}s"
        assert res_timeout.status == "FAILED"
        assert res_timeout.error_code == "SYNC_TIMEOUT"
        assert res_timeout.requests_made == 3
        assert cancelled_probes == 3
        assert sync_mgr._sync_lock.locked() is False

        # Restore responsive transport: subsequent sync run must acquire lock and commit cleanly.
        async def _healthy_peer_status(peer_id: NodeId, height: int) -> None:
            return None

        async def _healthy_node_status(peer_id: NodeId) -> NodeStatus:
            return NodeStatus(
                protocol_version=PROTOCOL_VERSION,
                chain_id=env_cfg["chain_id"],
                node_id=peer_id,
                leader_id="node1",
                committed_height=1,
                tip_hash=b1["block_hash"],
                target_height=2,
                consensus_state="WAIT_PROPOSAL",
                phase="PROPOSE",
                sync_state="SYNCED",
                observed_at_ms=1_763_784_000_000,
            )

        async def _healthy_fetch_finalized(peer_id: NodeId, height: int) -> FinalizedBlock | None:
            return fin1_model if height == 1 else None

        monkeypatch.setattr(runtime.transport, "fetch_peer_status", _healthy_peer_status)
        monkeypatch.setattr(runtime.transport, "fetch_node_status", _healthy_node_status)
        monkeypatch.setattr(runtime.transport, "fetch_finalized", _healthy_fetch_finalized)
        sync_mgr.run_deadline_s = 5.0

        res_ok = await sync_mgr.sync_to_height()
        assert res_ok.status == "SYNCED"
        assert res_ok.committed_height == 1
        assert res_ok.synced_blocks == 1
    finally:
        await sync_mgr.aclose()
        await runtime.aclose()


def test_p2_t26_tampered_blocks_timestamp_ms_triggers_safety_halt(tmp_path: Path) -> None:
    """P2 #5: Tampering only blocks.timestamp_ms must be detected at startup (SAFETY_HALT)."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-t26-ts")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    b1, fin1, _b2, _fin2 = _build_two_finalized_blocks(env_cfg)
    fin1_model = FinalizedBlock.model_validate(fin1)

    # Commit valid block 1 on node1 and verify intact DB serves matching timestamps.
    rt_init = NodeRuntime.create(
        node_id="node1",
        private_key_hex=env_cfg["validator_priv"]["node1"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    app_init = create_app(runtime=rt_init)
    with TestClient(app_init) as client:
        resp_apply = rt_init.peer_ingress.handle_finalized(fin1_model)
        assert resp_apply.receipt.outcome == "applied"
        page = rt_init.storage.list_block_summaries(1, 1)
        assert len(page.items) == 1
        r_blk = client.get("/blocks/1")
        assert r_blk.status_code == 200
        assert (
            page.items[0].timestamp_ms
            == r_blk.json()["proposal"]["block"]["header"]["timestamp_ms"]
        )
        assert page.items[0].timestamp_ms == b1["header"]["timestamp_ms"]

    # Tamper ONLY blocks.timestamp_ms at height 1 and restart node1.
    db_path = cluster_cfg.get_node("node1").db_path
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE blocks SET timestamp_ms = timestamp_ms + 1000 WHERE height = 1")
        conn.commit()
    finally:
        conn.close()

    rt_tampered = NodeRuntime.create(
        node_id="node1",
        private_key_hex=env_cfg["validator_priv"]["node1"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    app_tampered = create_app(runtime=rt_tampered)
    with TestClient(app_tampered) as client:
        assert rt_tampered.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert rt_tampered.halt_reason is not None
        assert "CORRUPTED_LEDGER" in rt_tampered.halt_reason

        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["consensus_ready"] is False

        r_status = client.get("/status")
        assert r_status.status_code == 503
        assert r_status.json()["detail"]["code"] == "NODE_HALTED"

        r_blocks = client.get("/blocks")
        assert r_blocks.status_code == 503
        assert r_blocks.json()["detail"]["code"] == "NODE_HALTED"

        r_blk1 = client.get("/blocks/1")
        assert r_blk1.status_code == 503
        assert r_blk1.json()["detail"]["code"] == "NODE_HALTED"

    # Also verify tampering genesis row timestamp_ms (must be NULL) triggers SAFETY_HALT.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE blocks SET timestamp_ms = ? WHERE height = 1",
            (b1["header"]["timestamp_ms"],),
        )
        conn.execute("UPDATE blocks SET timestamp_ms = 1234567890 WHERE height = 0")
        conn.commit()
    finally:
        conn.close()

    rt_genesis_tampered = NodeRuntime.create(
        node_id="node1",
        private_key_hex=env_cfg["validator_priv"]["node1"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    app_gen = create_app(runtime=rt_genesis_tampered)
    with TestClient(app_gen) as client:
        assert rt_genesis_tampered.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert client.get("/health").json()["consensus_ready"] is False
        assert client.get("/status").status_code == 503


def test_p2_t26_tampered_genesis_state_hash_triggers_safety_halt(tmp_path: Path) -> None:
    """P2 T26: Tampering blocks.state_hash at height 0 must halt node4 even after height 1."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id="minivoting-w4-t26-gen-state")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    _b1, fin1, _b2, fin2 = _build_two_finalized_blocks(env_cfg)
    fin1_model = FinalizedBlock.model_validate(fin1)

    # Control 1: intact DB at height 0 starts cleanly.
    rt_h0 = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    with TestClient(create_app(runtime=rt_h0)) as client:
        assert rt_h0.consensus.engine.state == ConsensusState.WAIT_PROPOSAL
        assert client.get("/health").json()["consensus_ready"] is True
        r_st0 = client.get("/status")
        assert r_st0.status_code == 200
        assert r_st0.json()["committed_height"] == 0

        # Commit block 1 (mutating account balances/nonces at tip).
        resp_apply = rt_h0.peer_ingress.handle_finalized(fin1_model)
        assert resp_apply.receipt.outcome == "applied"

    # Control 2: intact DB at height 1 (after balances changed) restarts cleanly.
    rt_h1_ok = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    with TestClient(create_app(runtime=rt_h1_ok)) as client:
        assert rt_h1_ok.consensus.engine.state == ConsensusState.WAIT_PROPOSAL
        assert client.get("/health").json()["consensus_ready"] is True
        r_st1 = client.get("/status")
        assert r_st1.status_code == 200
        assert r_st1.json()["committed_height"] == 1

    # Tamper ONLY blocks.state_hash at height 0; leave node_metadata, accounts & block 1 intact.
    db_path = cluster_cfg.get_node("node4").db_path
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE blocks SET state_hash = lower(hex(zeroblob(32))) WHERE height = 0"
        )
        assert cur.rowcount == 1
        conn.commit()
    finally:
        conn.close()

    rt_tampered = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    with TestClient(create_app(runtime=rt_tampered)) as client:
        assert rt_tampered.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert rt_tampered.halt_reason is not None
        assert "CORRUPTED_LEDGER" in rt_tampered.halt_reason
        assert client.get("/health").json()["consensus_ready"] is False

        r_status = client.get("/status")
        assert r_status.status_code == 503
        assert r_status.json()["detail"]["code"] == "NODE_HALTED"
        assert client.get("/blocks").status_code == 503

        r_prop = client.post(
            "/peer/propose",
            content=canonical_bytes(fin2["proposal"]),
            headers={"Content-Type": "application/json"},
        )
        assert r_prop.status_code == 503
        assert r_prop.json()["detail"]["code"] == "NODE_HALTED"
        assert rt_tampered.storage.get_own_signed_vote(2, "PREPARE") is None


@pytest.mark.parametrize(
    "tamper_mode",
    [
        "empty_object",
        "malformed_json",
        "mutated_amount",
        "swapped_two_txs_in_same_block",
    ],
)
def test_p2_t26_tampered_committed_tx_json_triggers_safety_halt(
    tmp_path: Path,
    tamper_mode: str,
) -> None:
    """P2 T26: Tampering committed_transactions.tx_json must trigger SAFETY_HALT on startup."""
    env_cfg = _setup_cluster_files(tmp_path, chain_id=f"minivoting-w4-t26-tx-{tamper_mode[:8]}")
    cluster_cfg = _fast_cluster_config(
        env_cfg["config_path"],
        proposal_timeout_s=5.0,
        stalled_probe_interval_s=10.0,
    )
    core_ctx = ChainContext.from_genesis_record(env_cfg["genesis_record"])
    consensus_ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])
    alice_priv, _ = env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = env_cfg["wallets"]["bob"]
    _, carol_addr = env_cfg["wallets"]["carol"]

    snap0 = LedgerSnapshot.genesis(core_ctx)
    tx0 = build_signed_transaction(
        alice_priv, chain_id=env_cfg["chain_id"], recipient=bob_addr, amount=15, nonce=1
    )
    tx1 = build_signed_transaction(
        bob_priv, chain_id=env_cfg["chain_id"], recipient=carol_addr, amount=10, nonce=1
    )
    block1_txs = [tx0, tx1] if tamper_mode == "swapped_two_txs_in_same_block" else [tx0]
    b1 = build_block(snap0, block1_txs, core_ctx, timestamp_ms=1_763_784_000_000)
    fin1 = _make_signed_finalized_block(
        block=b1,
        validator_priv=env_cfg["validator_priv"],
        signers=("node1", "node2", "node3"),
        consensus_ctx=consensus_ctx,
    )

    from src.core.execution import execute_block

    exec1 = execute_block(snap0, block1_txs, core_ctx)
    snap1 = LedgerSnapshot(
        committed_height=1,
        tip_hash=b1["block_hash"],
        state_hash=exec1.state_hash,
        accounts=tuple(exec1.accounts),
    )
    tx_next = build_signed_transaction(
        alice_priv, chain_id=env_cfg["chain_id"], recipient=carol_addr, amount=5, nonce=2
    )
    b2 = build_block(snap1, [tx_next], core_ctx, timestamp_ms=1_763_784_002_000)
    prop2 = make_signed_proposal(
        context=consensus_ctx,
        block=b2,
        private_key_hex=env_cfg["validator_priv"]["node1"],
    )

    # Commit valid block 1 on node4.
    rt_init = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    with TestClient(create_app(runtime=rt_init)) as client:
        resp_apply = rt_init.peer_ingress.handle_finalized(FinalizedBlock.model_validate(fin1))
        assert resp_apply.receipt.outcome == "applied"
        r_blk1 = client.get("/blocks/1")
        assert r_blk1.status_code == 200
        stored_block_txs = r_blk1.json()["proposal"]["block"]["transactions"]

    # Control: intact DB (single-tx and multi-tx) restarts cleanly.
    rt_ok = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    with TestClient(create_app(runtime=rt_ok)) as client:
        assert rt_ok.consensus.engine.state == ConsensusState.WAIT_PROPOSAL
        assert client.get("/health").json()["consensus_ready"] is True
        assert client.get("/status").status_code == 200

    # Tamper ONLY committed_transactions.tx_json while keeping keys & signed block untouched.
    db_path = cluster_cfg.get_node("node4").db_path
    conn = sqlite3.connect(db_path)
    try:
        if tamper_mode == "empty_object":
            cur = conn.execute(
                "UPDATE committed_transactions SET tx_json = '{}' WHERE height = 1 AND tx_index = 0"
            )
            assert cur.rowcount == 1
        elif tamper_mode == "malformed_json":
            cur = conn.execute(
                "UPDATE committed_transactions SET tx_json = '{broken' "
                "WHERE height = 1 AND tx_index = 0"
            )
            assert cur.rowcount == 1
        elif tamper_mode == "mutated_amount":
            mutated = dict(stored_block_txs[0])
            mutated["amount"] = int(mutated["amount"]) + 1
            cur = conn.execute(
                "UPDATE committed_transactions SET tx_json = ? WHERE height = 1 AND tx_index = 0",
                (canonical_bytes(mutated).decode("utf-8"),),
            )
            assert cur.rowcount == 1
        elif tamper_mode == "swapped_two_txs_in_same_block":
            tx0_json = canonical_bytes(stored_block_txs[0]).decode("utf-8")
            tx1_json = canonical_bytes(stored_block_txs[1]).decode("utf-8")
            cur0 = conn.execute(
                "UPDATE committed_transactions SET tx_json = ? WHERE height = 1 AND tx_index = 0",
                (tx1_json,),
            )
            cur1 = conn.execute(
                "UPDATE committed_transactions SET tx_json = ? WHERE height = 1 AND tx_index = 1",
                (tx0_json,),
            )
            assert cur0.rowcount == 1 and cur1.rowcount == 1
        conn.commit()
    finally:
        conn.close()

    rt_tampered = NodeRuntime.create(
        node_id="node4",
        private_key_hex=env_cfg["validator_priv"]["node4"],
        genesis_record=env_cfg["genesis_record"],
        cluster_config=cluster_cfg,
    )
    with TestClient(create_app(runtime=rt_tampered)) as client:
        assert rt_tampered.consensus.engine.state == ConsensusState.SAFETY_HALT
        assert rt_tampered.halt_reason is not None
        assert "CORRUPTED_LEDGER" in rt_tampered.halt_reason
        assert client.get("/health").json()["consensus_ready"] is False

        r_status = client.get("/status")
        assert r_status.status_code == 503
        assert r_status.json()["detail"]["code"] == "NODE_HALTED"
        assert client.get("/blocks/1").status_code == 503

        r_prop = client.post(
            "/peer/propose",
            content=canonical_bytes(prop2),
            headers={"Content-Type": "application/json"},
        )
        assert r_prop.status_code == 503
        assert r_prop.json()["detail"]["code"] == "NODE_HALTED"
        assert rt_tampered.storage.get_own_signed_vote(2, "PREPARE") is None
