"""Shared SQLite + ASGI/HTTPX fault-injection harness for TV2-W4 consensus fault tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from src.api.app import create_app
from src.api.schemas import NodeId
from src.consensus import (
    ConsensusNodeService,
    ConsensusRuntimeConfig,
)
from src.consensus._wire import (
    NODE_IDS,
    PROTOCOL_VERSION,
    canonical_bytes,
    public_key_from_private_hex,
    sha256_hex,
    sign_message,
    signing_bytes,
)
from src.network import ClusterConfig, HttpPeerTransport, load_cluster_config
from src.storage import NodeStorage


def make_signed_tx(
    *,
    chain_id: str,
    sender_private_key_hex: str,
    recipient: str,
    amount: int,
    nonce: int,
) -> dict[str, Any]:
    """Build and sign a MiniVoting v1 transfer transaction."""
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


def build_genesis(
    chain_id: str,
    validator_keys: dict[str, str],
    accounts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a canonical GenesisRecord matching the 4 validator keys."""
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


def write_fault_cluster_config(
    tmp_path: Path,
    chain_id: str,
    *,
    runtime: ConsensusRuntimeConfig,
    ports: dict[str, int] | None = None,
) -> tuple[Path, ClusterConfig]:
    """Write a cluster config JSON aligned with `runtime` under `tmp_path/config/nodes.json`."""
    cfg_path = tmp_path / "config" / "nodes.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    effective_ports = ports or {f"node{i}": 8200 + i for i in range(1, 5)}
    payload = {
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
                "port": effective_ports[f"node{i}"],
                "data_dir": f"data/node{i}",
                "key_path": f"keys/node{i}.key",
            }
            for i in range(1, 5)
        ],
    }
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    return cfg_path, load_cluster_config(cfg_path)


async def wait_until(predicate: Callable[[], bool], *, timeout_s: float = 5.0) -> None:
    """Poll `predicate()` with event-loop yields until deadline."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"Timed out after {timeout_s:.2f}s waiting for consensus condition")


class _NodeBoundTransport(httpx.AsyncBaseTransport):
    """Per-source-node HTTPX transport delegating to shared `_FaultAsgiRouter`."""

    def __init__(self, src_node: NodeId, router: FaultAsgiRouter) -> None:
        self.src_node = src_node
        self.router = router

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.router.dispatch(self.src_node, request)


class FaultAsgiRouter:
    """In-process multi-node ASGI router supporting offline, partition, drop, and hold faults."""

    def __init__(self, port_to_node: dict[int, NodeId]) -> None:
        self._port_to_app: dict[int, httpx.ASGITransport] = {}
        self._port_to_node = port_to_node
        self.offline_nodes: set[NodeId] = set()
        self.blocked_links: set[tuple[NodeId, NodeId]] = set()
        self.drop_predicate: Callable[[NodeId | None, NodeId, httpx.Request], bool] | None = None
        self.hold_predicate: Callable[[NodeId | None, NodeId, httpx.Request], bool] | None = None
        self.held_requests: list[tuple[NodeId | None, NodeId, httpx.Request]] = []
        self.request_log: list[tuple[NodeId | None, NodeId, str, str]] = []

    def register_app(self, port: int, app: Any) -> None:
        self._port_to_app[port] = httpx.ASGITransport(app=app)

    def transport_for(self, src_node: NodeId) -> httpx.AsyncBaseTransport:
        return _NodeBoundTransport(src_node, self)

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
        dst_node = self._port_to_node.get(port)
        assert dst_node is not None
        self.request_log.append((src_node, dst_node, request.method, request.url.path))

        if (
            (src_node is not None and src_node in self.offline_nodes)
            or dst_node in self.offline_nodes
            or port not in self._port_to_app
        ):
            raise httpx.ConnectError(f"Peer {dst_node} offline on port {port}", request=request)
        if src_node is not None and (src_node, dst_node) in self.blocked_links:
            raise httpx.ConnectError(
                f"Partitioned link {src_node}->{dst_node}",
                request=request,
            )
        if self.drop_predicate is not None and self.drop_predicate(src_node, dst_node, request):
            raise httpx.ConnectError(
                f"Dropped {request.method} {request.url.path} {src_node}->{dst_node}",
                request=request,
            )
        if self.hold_predicate is not None and self.hold_predicate(src_node, dst_node, request):
            self.held_requests.append((src_node, dst_node, request))
            raise httpx.ConnectError(
                f"Held {request.method} {request.url.path} {src_node}->{dst_node}",
                request=request,
            )

        return await self._port_to_app[port].handle_async_request(request)

    async def release_held(self) -> list[httpx.Response]:
        """Deliver previously held HTTP requests bypassing `hold_predicate`."""
        responses: list[httpx.Response] = []
        pending = list(self.held_requests)
        self.held_requests.clear()
        for src_node, dst_node, request in pending:
            port = request.url.port
            assert port is not None
            if (
                (src_node is not None and src_node in self.offline_nodes)
                or dst_node in self.offline_nodes
                or (src_node is not None and (src_node, dst_node) in self.blocked_links)
                or port not in self._port_to_app
            ):
                continue
            responses.append(await self._port_to_app[port].handle_async_request(request))
        return responses


@dataclass
class FaultRunTrace:
    """Reproducible metadata and node summary record for W4 fault/matrix runs."""

    test_id: str
    seed: int
    genesis_hash: str
    runtime: dict[str, Any]
    events: list[str] = field(default_factory=list)
    node_summaries: dict[str, dict[str, Any]] = field(default_factory=dict)

    def record_event(self, description: str) -> None:
        self.events.append(description)

    def capture_cluster(self, cluster: FaultCluster) -> None:
        for nid in NODE_IDS:
            snap = cluster.storages[nid].load_snapshot()
            rec = cluster.storages[nid].load_recovery_state()
            eng = cluster.services[nid].engine
            self.node_summaries[nid] = {
                "committed_height": snap.committed_height,
                "tip_hash": snap.tip_hash,
                "state_hash": snap.state_hash,
                "consensus_state": eng.state.value,
                "locked_block_hash": rec.locked_block_hash,
                "equivocations": len(cluster.storages[nid].list_equivocations()),
                "proposal_equivocations": len(eng.get_proposal_equivocations()),
            }


@dataclass
class FaultCluster:
    """4-node real SQLite + FastAPI + HTTPX cluster for fault injection tests."""

    tmp_path: Path
    config_path: Path
    cluster_config: ClusterConfig
    genesis_record: dict[str, Any]
    validator_keys: dict[str, str]
    runtime: ConsensusRuntimeConfig
    seed: int
    router: FaultAsgiRouter
    storages: dict[NodeId, NodeStorage]
    transports: dict[NodeId, HttpPeerTransport]
    services: dict[NodeId, ConsensusNodeService]
    apps: dict[NodeId, Any]

    def start_all(self, *, only: tuple[NodeId, ...] | None = None) -> None:
        loop = asyncio.get_running_loop()
        targets = only or NODE_IDS
        for nid in targets:
            self.services[nid].start(loop)

    def reopen_node(
        self,
        node_id: NodeId,
        *,
        busy_timeout_ms: int = 2000,
        start: bool = True,
    ) -> ConsensusNodeService:
        """Reopen `node_id` from its existing SQLite DB file and attach it to the router."""
        node_cfg = self.cluster_config.get_node(node_id)
        storage = NodeStorage(
            node_cfg.db_path,
            chain_id=self.cluster_config.chain_id,
            busy_timeout_ms=busy_timeout_ms,
        )
        http_transport = HttpPeerTransport(
            node_id,
            self.cluster_config,
            transport=self.router.transport_for(node_id),
        )
        service = ConsensusNodeService.create(
            node_id=node_id,
            private_key_hex=self.validator_keys[node_id],
            genesis_record=self.genesis_record,
            cluster_config=self.cluster_config,
            storage=storage,
            http_transport=http_transport,
            runtime=self.runtime,
        )
        app = create_app(
            node_id=node_id,
            config_path=self.config_path,
            storage=storage,
            peer_ingress=service.ingress,
            transport=http_transport,
        )
        self.storages[node_id] = storage
        self.transports[node_id] = http_transport
        self.services[node_id] = service
        self.apps[node_id] = app
        self.router.register_app(node_cfg.port, app)
        if start:
            service.start(asyncio.get_running_loop())
        return service

    async def aclose(self) -> None:
        for svc in self.services.values():
            await svc.aclose()
        for tr in self.transports.values():
            await tr.aclose()


def build_fault_cluster(
    tmp_path: Path,
    genesis_record: dict[str, Any],
    validator_keys: dict[str, str],
    *,
    seed: int,
    runtime: ConsensusRuntimeConfig | None = None,
    ports: dict[str, int] | None = None,
) -> FaultCluster:
    """Create a 4-node fault-injectable SQLite + ASGI/HTTPX cluster."""
    effective_runtime = runtime or ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.25,
        commit_timeout_s=0.25,
        stalled_probe_interval_s=0.6,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    chain_id = genesis_record["genesis"]["chain_id"]
    cfg_path, cluster_cfg = write_fault_cluster_config(
        tmp_path, chain_id, runtime=effective_runtime, ports=ports
    )
    port_to_node: dict[int, NodeId] = {
        cluster_cfg.get_node(nid).port: nid  # type: ignore[misc]
        for nid in NODE_IDS
    }
    router = FaultAsgiRouter(port_to_node)

    storages: dict[NodeId, NodeStorage] = {}
    transports: dict[NodeId, HttpPeerTransport] = {}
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
        service = ConsensusNodeService.create(
            node_id=nid,  # type: ignore[arg-type]
            private_key_hex=validator_keys[nid],
            genesis_record=genesis_record,
            cluster_config=cluster_cfg,
            storage=storage,
            http_transport=http_transport,
            runtime=effective_runtime,
        )
        app = create_app(
            node_id=nid,
            config_path=cfg_path,
            storage=storage,
            peer_ingress=service.ingress,
            transport=http_transport,
        )
        storages[nid] = storage  # type: ignore[index]
        transports[nid] = http_transport  # type: ignore[index]
        services[nid] = service  # type: ignore[index]
        apps[nid] = app  # type: ignore[index]
        router.register_app(node_cfg.port, app)

    return FaultCluster(
        tmp_path=tmp_path,
        config_path=cfg_path,
        cluster_config=cluster_cfg,
        genesis_record=genesis_record,
        validator_keys=validator_keys,
        runtime=effective_runtime,
        seed=seed,
        router=router,
        storages=storages,
        transports=transports,
        services=services,
        apps=apps,
    )


def make_trace(test_id: str, cluster: FaultCluster) -> FaultRunTrace:
    """Create a `FaultRunTrace` pre-populated with genesis hash, seed, and runtime config."""
    return FaultRunTrace(
        test_id=test_id,
        seed=cluster.seed,
        genesis_hash=cluster.genesis_record["genesis_hash"],
        runtime={
            "proposal_timeout_s": cluster.runtime.proposal_timeout_s,
            "prepare_timeout_s": cluster.runtime.prepare_timeout_s,
            "commit_timeout_s": cluster.runtime.commit_timeout_s,
            "stalled_probe_interval_s": cluster.runtime.stalled_probe_interval_s,
            "stalled_probe_jitter_s": cluster.runtime.stalled_probe_jitter_s,
            "max_fast_retries": cluster.runtime.max_fast_retries,
        },
    )
