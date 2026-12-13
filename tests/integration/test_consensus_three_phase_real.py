"""TV2-W3 real integration tests: 3-phase consensus, CommitCertificate, SQLite, and 4 processes."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from src.api.app import create_app
from src.api.schemas import AccountState, NodeId
from src.consensus import (
    ConsensusChainContext,
    ConsensusError,
    ConsensusNodeService,
    ConsensusRuntimeConfig,
    ConsensusState,
    LedgerSnapshotView,
    build_v1_block,
    execution_result_to_storage_dto,
    make_signed_proposal,
    make_signed_vote,
    validate_v1_block,
    verify_certificate,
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
from src.consensus.core_adapter import _map_core_error
from src.network import ClusterConfig, HttpPeerTransport, load_cluster_config
from src.storage import NodeStorage

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = REPO_ROOT / "docs" / "fixtures" / "wire-v1.json"


def _load_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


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


def _write_cluster_config(
    tmp_path: Path, chain_id: str, ports: dict[str, int] | None = None
) -> tuple[Path, ClusterConfig]:
    cfg_path = tmp_path / "config" / "nodes.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    effective_ports = ports or {f"node{i}": 8100 + i for i in range(1, 5)}
    payload = {
        "chain_id": chain_id,
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "generated",
        "runtime": {
            "peer_request_timeout_s": 0.5,
            "proposal_timeout_s": 0.5,
            "prepare_timeout_s": 0.3,
            "commit_timeout_s": 0.3,
            "stalled_probe_interval_s": 0.8,
            "stalled_probe_jitter_s": 0.1,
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


class _MultiNodeAsgiRouter(httpx.AsyncBaseTransport):
    """Route real HTTPX peer requests by port to each node's FastAPI ASGI app."""

    def __init__(
        self,
        port_to_app: dict[int, httpx.ASGITransport],
        *,
        port_to_node: dict[int, NodeId],
    ) -> None:
        self._port_to_app = port_to_app
        self._port_to_node = port_to_node
        self.offline_nodes: set[NodeId] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port
        assert port is not None
        target = self._port_to_node.get(port)
        if target in self.offline_nodes or port not in self._port_to_app:
            raise httpx.ConnectError(f"Peer {target} unreachable on port {port}", request=request)
        return await self._port_to_app[port].handle_async_request(request)


async def _wait_until(predicate: Any, *, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Timed out waiting for consensus condition")


def _build_asgi_cluster(
    tmp_path: Path,
    genesis_record: dict[str, Any],
    validator_keys: dict[str, str],
    *,
    runtime: ConsensusRuntimeConfig | None = None,
) -> tuple[
    ClusterConfig,
    dict[NodeId, NodeStorage],
    dict[NodeId, HttpPeerTransport],
    dict[NodeId, ConsensusNodeService],
    dict[NodeId, Any],
    _MultiNodeAsgiRouter,
]:
    chain_id = genesis_record["genesis"]["chain_id"]
    cfg_path, cluster = _write_cluster_config(tmp_path, chain_id)
    port_to_app: dict[int, httpx.ASGITransport] = {}
    port_to_node: dict[int, NodeId] = {cluster.get_node(nid).port: nid for nid in NODE_IDS}
    router = _MultiNodeAsgiRouter(port_to_app, port_to_node=port_to_node)

    storages: dict[NodeId, NodeStorage] = {}
    transports: dict[NodeId, HttpPeerTransport] = {}
    services: dict[NodeId, ConsensusNodeService] = {}
    apps: dict[NodeId, Any] = {}

    for nid in NODE_IDS:
        node_cfg = cluster.get_node(nid)
        storage = NodeStorage(node_cfg.db_path, chain_id=chain_id, busy_timeout_ms=2000)
        http_transport = HttpPeerTransport(nid, cluster, transport=router)
        service = ConsensusNodeService.create(
            node_id=nid,  # type: ignore[arg-type]
            private_key_hex=validator_keys[nid],
            genesis_record=genesis_record,
            cluster_config=cluster,
            storage=storage,
            http_transport=http_transport,
            runtime=runtime,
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
        port_to_app[node_cfg.port] = httpx.ASGITransport(app=app)

    return cluster, storages, transports, services, apps, router


def test_t11_three_phase_real_sqlite_httpx_and_idempotent_certificate(tmp_path: Path) -> None:
    """T11: 3 valid COMMITs form CommitCertificate, commit once across SQLite + HTTPX."""
    validator_keys = {nid: f"{idx + 11:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{99:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    recipient_addr = "a" * 64
    genesis_record = _build_genesis(
        "minivoting-w3-t11",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx = _make_signed_tx(
        chain_id="minivoting-w3-t11",
        sender_private_key_hex=sender_priv,
        recipient=recipient_addr,
        amount=35,
        nonce=1,
    )

    async def _run() -> None:
        _cluster, storages, transports, services, apps, router = _build_asgi_cluster(
            tmp_path, genesis_record, validator_keys
        )
        try:
            loop = asyncio.get_running_loop()
            for nid in NODE_IDS[:3]:
                services[nid].start(loop)

            # Isolate node4 so commit must succeed strictly via 3/4 quorum (node1, node2, node3).
            router.offline_nodes.add("node4")
            services["node1"].propose_transactions([tx], timestamp_ms=1_763_784_000_123)

            await _wait_until(
                lambda: all(
                    storages[nid].load_snapshot().committed_height == 1 for nid in NODE_IDS[:3]
                )
            )
            assert storages["node4"].load_snapshot().committed_height == 0

            # Verify identical block_hash, state_hash, CommitCertificate, and balances on 3 nodes.
            finalized_1 = storages["node1"].get_finalized(1)
            assert finalized_1 is not None
            cert_dict = finalized_1.certificate.model_dump()
            assert len(cert_dict["signatures"]) == 3
            assert set(cert_dict["signatures"].keys()) == {"node1", "node2", "node3"}
            verify_certificate(
                cert_dict,
                services["node1"].context,
                height=1,
                phase="COMMIT",
                block_hash=finalized_1.proposal.block_hash,
            )

            for nid in NODE_IDS[:3]:
                snap = storages[nid].load_snapshot()
                assert snap.committed_height == 1
                assert snap.tip_hash == finalized_1.proposal.block_hash
                assert snap.accounts[sender_addr].balance == 65
                assert snap.accounts[sender_addr].nonce == 1
                assert snap.accounts[recipient_addr].balance == 35
                assert snap.accounts[recipient_addr].nonce == 0
                assert storages[nid].verify_durability_pragmas() == ("wal", 2)

            for nid in NODE_IDS[:3]:
                await services[nid].wait_idle()

            # Reconnect node4 and send FinalizedBlock -> verifies cert independently & applies once.
            router.offline_nodes.remove("node4")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps["node4"]), base_url="http://node4"
            ) as client4:
                resp = await client4.post("/peer/finalized", json=finalized_1.model_dump())
                assert resp.status_code == 200
                assert resp.json()["outcome"] == "applied"

                # Duplicate FinalizedBlock (even with 4th signer added) -> 200 duplicate.
                alt_finalized = copy.deepcopy(finalized_1.model_dump())
                vote4 = make_signed_vote(
                    context=services["node4"].context,
                    height=1,
                    phase="COMMIT",
                    block_hash=finalized_1.proposal.block_hash,
                    sender_id="node4",
                    private_key_hex=validator_keys["node4"],
                )
                alt_finalized["certificate"]["signatures"]["node4"] = vote4["signature"]
                dup_resp = await client4.post("/peer/finalized", json=alt_finalized)
                assert dup_resp.status_code == 200
                assert dup_resp.json()["outcome"] == "duplicate"

            snap4 = storages["node4"].load_snapshot()
            assert snap4.committed_height == 1
            assert snap4.tip_hash == finalized_1.proposal.block_hash
            assert snap4.accounts[sender_addr].balance == 65
            assert snap4.accounts[sender_addr].nonce == 1
            assert snap4.accounts[recipient_addr].balance == 35
        finally:
            for svc in services.values():
                await svc.aclose()
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(_run())


def test_node_rejects_forged_insufficient_or_tampered_finalized_certificate(tmp_path: Path) -> None:
    """Nodes verify CommitCertificate independently; never trust leader/peer counts blindly."""
    fixture = _load_fixture()
    validator_keys = {nid: f"{idx + 21:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{88:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis_record = _build_genesis(
        "minivoting-w3-verify",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx = _make_signed_tx(
        chain_id="minivoting-w3-verify",
        sender_private_key_hex=sender_priv,
        recipient="b" * 64,
        amount=10,
        nonce=1,
    )

    async def _run() -> None:
        _cluster, storages, transports, services, apps, _router = _build_asgi_cluster(
            tmp_path, genesis_record, validator_keys
        )
        try:
            ctx = services["node2"].context
            snap = services["node2"].storage_adapter.load_snapshot()
            block = build_v1_block(snap, [tx], ctx, timestamp_ms=1_763_784_000_000)
            proposal = make_signed_proposal(
                context=ctx, block=block, private_key_hex=validator_keys["node1"]
            )
            commit_sigs = {
                nid: make_signed_vote(
                    context=ctx,
                    height=1,
                    phase="COMMIT",
                    block_hash=block["block_hash"],
                    sender_id=nid,
                    private_key_hex=validator_keys[nid],
                )["signature"]
                for nid in ("node1", "node2", "node3")
            }

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps["node2"]), base_url="http://node2"
            ) as client2:
                # 1. Only 2 signatures -> 422 INVALID_CERTIFICATE
                two_sig_fb = {
                    "proposal": proposal,
                    "certificate": {
                        "protocol_version": 1,
                        "chain_id": ctx.chain_id,
                        "height": 1,
                        "view": 0,
                        "block_hash": block["block_hash"],
                        "signatures": {k: commit_sigs[k] for k in ("node1", "node2")},
                    },
                }
                r1 = await client2.post("/peer/finalized", json=two_sig_fb)
                assert r1.status_code == 422
                assert r1.json()["detail"]["code"] in ("INVALID_REQUEST", "INVALID_CERTIFICATE")
                with pytest.raises(ConsensusError) as exc_cert:
                    services["node2"].engine.on_finalized(two_sig_fb)
                assert exc_cert.value.code == "INVALID_CERTIFICATE"

                # 2. 3 signatures where node3 uses a PREPARE signature in COMMIT cert -> rejected
                prep_sig3 = make_signed_vote(
                    context=ctx,
                    height=1,
                    phase="PREPARE",
                    block_hash=block["block_hash"],
                    sender_id="node3",
                    private_key_hex=validator_keys["node3"],
                )["signature"]
                mixed_phase_fb = copy.deepcopy(two_sig_fb)
                mixed_phase_fb["certificate"]["signatures"]["node3"] = prep_sig3
                r2 = await client2.post("/peer/finalized", json=mixed_phase_fb)
                assert r2.status_code == 422
                assert r2.json()["detail"]["code"] == "INVALID_CERTIFICATE"

                # 3. Valid 3-sig cert, but attached tx amount tampered -> INVALID_BLOCK
                tampered_fb = copy.deepcopy(two_sig_fb)
                tampered_fb["certificate"]["signatures"] = commit_sigs
                tampered_fb["proposal"]["block"]["transactions"][0]["amount"] = 99
                r3 = await client2.post("/peer/finalized", json=tampered_fb)
                assert r3.status_code == 422
                assert r3.json()["detail"]["code"] == "INVALID_BLOCK"

                assert storages["node2"].load_snapshot().committed_height == 0

                # Silence unused fixture lint while confirming fixture schema loads.
                assert fixture["fixture_version"] == 1
        finally:
            for svc in services.values():
                await svc.aclose()
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(_run())


def test_durable_lock_persists_before_send_and_survives_restart(tmp_path: Path) -> None:
    """Persist-before-send writes height lock + own vote to SQLite and recovers after restart."""
    validator_keys = {nid: f"{idx + 31:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{77:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis_record = _build_genesis(
        "minivoting-w3-restart",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = _make_signed_tx(
        chain_id="minivoting-w3-restart",
        sender_private_key_hex=sender_priv,
        recipient="c" * 64,
        amount=15,
        nonce=1,
    )
    tx2 = _make_signed_tx(
        chain_id="minivoting-w3-restart",
        sender_private_key_hex=sender_priv,
        recipient="d" * 64,
        amount=25,
        nonce=1,
    )

    async def _run() -> None:
        cluster, storages, transports, services, apps, router = _build_asgi_cluster(
            tmp_path, genesis_record, validator_keys
        )
        restarted_svc: ConsensusNodeService | None = None
        restarted_tr: HttpPeerTransport | None = None
        try:
            loop = asyncio.get_running_loop()
            for svc in services.values():
                svc.start(loop)

            # Isolate node3 and node4 so node1 and node2 stop at PREPARING (only 2 PREPAREs).
            router.offline_nodes.update({"node3", "node4"})
            proposal_1 = services["node1"].propose_transactions([tx1], timestamp_ms=1000)

            await _wait_until(
                lambda: services["node2"].engine.state == ConsensusState.PREPARING
                and storages["node2"].get_own_signed_vote(1, "PREPARE") is not None
            )

            rec2_before = storages["node2"].load_recovery_state()
            assert rec2_before.locked_block_hash == proposal_1["block_hash"]
            assert rec2_before.own_prepare_vote is not None
            assert rec2_before.own_commit_vote is None
            saved_prepare_sig = rec2_before.own_prepare_vote.signature

            # Simulate restart of node2 from the exact same SQLite DB.
            await services["node2"].aclose()
            await transports["node2"].aclose()

            node2_cfg = cluster.get_node("node2")
            storage2_reopened = NodeStorage(
                node2_cfg.db_path, chain_id="minivoting-w3-restart", busy_timeout_ms=2000
            )
            restarted_tr = HttpPeerTransport("node2", cluster, transport=router)
            restarted_svc = ConsensusNodeService.create(
                node_id="node2",
                private_key_hex=validator_keys["node2"],
                genesis_record=genesis_record,
                cluster_config=cluster,
                storage=storage2_reopened,
                http_transport=restarted_tr,
            )
            app2_reopened = create_app(
                node_id="node2",
                config_path=tmp_path / "config" / "nodes.json",
                storage=storage2_reopened,
                peer_ingress=restarted_svc.ingress,
                transport=restarted_tr,
            )
            router._port_to_app[node2_cfg.port] = httpx.ASGITransport(app=app2_reopened)
            restarted_svc.start(loop)

            assert restarted_svc.engine.state == ConsensusState.PREPARING
            assert restarted_svc.engine.locked_block_hash == proposal_1["block_hash"]
            assert restarted_svc.engine.own_prepare_vote is not None
            assert restarted_svc.engine.own_prepare_vote["signature"] == saved_prepare_sig

            # Conflicting proposal at height 1 must be rejected with 409 PROPOSAL_CONFLICT.
            alt_block = build_v1_block(
                restarted_svc.storage_adapter.load_snapshot(),
                [tx2],
                restarted_svc.context,
                timestamp_ms=2000,
            )
            alt_proposal = make_signed_proposal(
                context=restarted_svc.context,
                block=alt_block,
                private_key_hex=validator_keys["node1"],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app2_reopened), base_url="http://node2"
            ) as client2:
                conflict_resp = await client2.post("/peer/propose", json=alt_proposal)
                assert conflict_resp.status_code == 409
                assert conflict_resp.json()["detail"]["code"] == "PROPOSAL_CONFLICT"

            # Bring node3 online and let timers/retry finish committing height 1 cleanly.
            router.offline_nodes.remove("node3")
            await _wait_until(
                lambda: storage2_reopened.load_snapshot().committed_height == 1
                and storages["node1"].load_snapshot().committed_height == 1
                and storages["node3"].load_snapshot().committed_height == 1,
                timeout_s=5.0,
            )

            assert storage2_reopened.get_own_signed_vote(1, "COMMIT") is not None
            assert storages["node1"].load_snapshot().tip_hash == proposal_1["block_hash"]
            assert storage2_reopened.load_snapshot().tip_hash == proposal_1["block_hash"]
            assert storages["node3"].load_snapshot().tip_hash == proposal_1["block_hash"]
        finally:
            if restarted_svc is not None:
                await restarted_svc.aclose()
            if restarted_tr is not None:
                await restarted_tr.aclose()
            for nid, svc in services.items():
                if nid != "node2":
                    await svc.aclose()
            for nid, tr in transports.items():
                if nid != "node2":
                    await tr.aclose()

    asyncio.run(_run())


def test_observation_timeline_and_tv1_to_tv3_dto_bridge(tmp_path: Path) -> None:
    """Verify RoundStatus/ConsensusView/VoteEvent timeline and TV1->TV3 ExecutionResult bridge."""
    validator_keys = {nid: f"{idx + 41:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{66:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    recipient_addr = "e" * 64
    genesis_record = _build_genesis(
        "minivoting-w3-obs",
        validator_keys,
        [{"address": sender_addr, "balance": 50, "nonce": 0}],
    )
    tx = _make_signed_tx(
        chain_id="minivoting-w3-obs",
        sender_private_key_hex=sender_priv,
        recipient=recipient_addr,
        amount=20,
        nonce=1,
    )

    @dataclass(frozen=True)
    class _Tv1ExecutionResultShape:
        state_hash: str
        accounts: tuple[MappingProxyType[str, Any], ...]
        changed_accounts: tuple[MappingProxyType[str, Any], ...]
        tx_ids: tuple[str, ...]

    async def _run() -> None:
        _cluster, storages, transports, services, _apps, router = _build_asgi_cluster(
            tmp_path, genesis_record, validator_keys
        )
        try:
            loop = asyncio.get_running_loop()
            for svc in services.values():
                svc.start(loop)

            pre_status = services["node1"].get_node_status()
            assert pre_status.consensus_state == "WAIT_PROPOSAL"
            assert pre_status.phase == "PROPOSE"
            assert pre_status.committed_height == 0

            # Isolate node3/node4 briefly to inspect live PREPARING round & VoteEvent timeline.
            router.offline_nodes.update({"node3", "node4"})
            services["node1"].propose_transactions([tx], timestamp_ms=3000)
            await _wait_until(
                lambda: services["node1"].engine.prepare_votes is not None
                and services["node1"].engine.prepare_votes.count == 2
            )
            live_view = services["node1"].get_consensus_view(1)
            assert live_view is not None
            assert live_view.round.consensus_state == "PREPARING"
            assert live_view.round.is_locked is True
            assert live_view.prepare_voter_ids == ["node1", "node2"]
            assert len(live_view.events) >= 2
            assert [ev.seq for ev in live_view.events] == sorted(ev.seq for ev in live_view.events)
            assert all(ev.phase == "PREPARE" and ev.outcome == "valid" for ev in live_view.events)

            router.offline_nodes.clear()
            await _wait_until(
                lambda: all(storages[nid].load_snapshot().committed_height == 1 for nid in NODE_IDS)
            )

            # Committed height ConsensusView returns DECIDED + CommitCertificate + sorted voters.
            committed_view = services["node1"].get_consensus_view(1)
            assert committed_view is not None
            assert committed_view.round.consensus_state == "DECIDED"
            assert committed_view.round.phase == "COMMIT"
            assert committed_view.certificate is not None
            assert len(committed_view.commit_voter_ids) >= 3
            assert committed_view.round.commit_count == len(committed_view.commit_voter_ids)

            # Verify TV1 ExecutionResult(accounts, changed_accounts, tx_ids) -> TV3 Storage DTO.
            post_accounts = (
                MappingProxyType({"address": sender_addr, "balance": 30, "nonce": 1}),
                MappingProxyType({"address": recipient_addr, "balance": 20, "nonce": 0}),
            )
            tv1_like = _Tv1ExecutionResultShape(
                state_hash="f" * 64,
                accounts=post_accounts,
                changed_accounts=post_accounts,
                tx_ids=(tx["tx_id"],),
            )
            storage_dto = execution_result_to_storage_dto(tv1_like)
            assert storage_dto.state_hash == "f" * 64
            assert storage_dto.updated_accounts[sender_addr] == AccountState(
                address=sender_addr, balance=30, nonce=1
            )
            assert storage_dto.updated_accounts[recipient_addr] == AccountState(
                address=recipient_addr, balance=20, nonce=0
            )
            assert storage_dto.tx_ids == (tx["tx_id"],)

            # SAFETY_HALT maps to 503 NODE_HALTED on status observation.
            services["node1"].engine.state = ConsensusState.SAFETY_HALT
            with pytest.raises(ConsensusError) as exc_info:
                services["node1"].get_node_status()
            assert exc_info.value.code == "NODE_HALTED"
            assert exc_info.value.status_code == 503
        finally:
            for svc in services.values():
                await svc.aclose()
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(_run())


def test_core_adapter_rejects_bool_header_fields_and_maps_unsupported_version() -> None:
    """TV1 review fixes: reject bool protocol_version/height and map UNSUPPORTED_VERSION."""

    class _UnsupportedVersionError(Exception):
        code = "UNSUPPORTED_VERSION"

    mapped = _map_core_error(_UnsupportedVersionError("bad version"))
    assert mapped.code == "CONTEXT_MISMATCH"
    assert mapped.status_code == 409

    validator_keys = {nid: f"{idx + 61:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{65:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis_record = _build_genesis(
        "minivoting-w3-bool",
        validator_keys,
        [{"address": sender_addr, "balance": 50, "nonce": 0}],
    )
    ctx = ConsensusChainContext.from_genesis_record(genesis_record)
    accounts = tuple(MappingProxyType(acc) for acc in genesis_record["genesis"]["accounts"])
    snap = LedgerSnapshotView(
        committed_height=0,
        tip_hash=ctx.genesis_hash,
        state_hash=sha256_hex(canonical_bytes([dict(acc) for acc in accounts])),
        accounts=accounts,
    )
    tx = _make_signed_tx(
        chain_id="minivoting-w3-bool",
        sender_private_key_hex=sender_priv,
        recipient="f" * 64,
        amount=10,
        nonce=1,
    )
    valid_block = build_v1_block(snap, [tx], ctx, timestamp_ms=1000)

    bool_ver_block = copy.deepcopy(valid_block)
    bool_ver_block["header"]["protocol_version"] = True
    with pytest.raises(ConsensusError) as exc_ver:
        validate_v1_block(bool_ver_block, snap, ctx)
    assert exc_ver.value.code == "CONTEXT_MISMATCH"

    bool_height_block = copy.deepcopy(valid_block)
    bool_height_block["header"]["height"] = True
    with pytest.raises(ConsensusError) as exc_height:
        validate_v1_block(bool_height_block, snap, ctx)
    assert exc_height.value.code == "INVALID_BLOCK"


def _reserve_free_ports(count: int) -> list[int]:
    ports: list[int] = []
    sockets: list[socket.socket] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(int(sock.getsockname()[1]))
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    return ports


def test_four_real_processes_commit_signed_tx_to_identical_ledger(tmp_path: Path) -> None:
    """Acceptance test: 1 real signed tx across 4 OS uvicorn processes yields same block/state."""
    ports = {nid: port for nid, port in zip(NODE_IDS, _reserve_free_ports(4), strict=True)}
    validator_keys = {nid: f"{idx + 51:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{123:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    recipient_addr = "1" * 64

    genesis_record = _build_genesis(
        "minivoting-w3-4proc",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    cfg_path, _cluster = _write_cluster_config(tmp_path, "minivoting-w3-4proc", ports=ports)
    genesis_path = tmp_path / "config" / "genesis.json"
    genesis_path.write_text(json.dumps(genesis_record), encoding="utf-8")

    keys_dir = tmp_path / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)
    for nid, priv in validator_keys.items():
        (keys_dir / f"{nid}.key").write_text(priv, encoding="utf-8")

    tx = _make_signed_tx(
        chain_id="minivoting-w3-4proc",
        sender_private_key_hex=sender_priv,
        recipient=recipient_addr,
        amount=40,
        nonce=1,
    )

    procs: list[subprocess.Popen[str]] = []
    try:
        for nid in NODE_IDS:
            env = os.environ.copy()
            env.update(
                {
                    "NODE_ID": nid,
                    "MINIVOTING_CONFIG_PATH": str(cfg_path),
                    "MINIVOTING_GENESIS_PATH": str(genesis_path),
                    "MINIVOTING_KEY_PATH": str(keys_dir / f"{nid}.key"),
                    "MINIVOTING_HOST": "127.0.0.1",
                    "MINIVOTING_PORT": str(ports[nid]),
                }
            )
            proc = subprocess.Popen(
                [sys.executable, "-m", "tests.integration._node_runner"],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append(proc)

        with httpx.Client(timeout=2.0) as client:
            # Wait for all 4 processes' /health endpoints.
            deadline = time.monotonic() + 15.0
            for nid in NODE_IDS:
                url = f"http://127.0.0.1:{ports[nid]}/health"
                while True:
                    try:
                        r = client.get(url)
                        if r.status_code == 200 and r.json()["node_id"] == nid:
                            break
                    except httpx.HTTPError:
                        pass
                    if time.monotonic() >= deadline:
                        raise AssertionError(f"Timed out waiting for {nid} /health")
                    time.sleep(0.1)

            # Trigger leader proposal containing the real signed transaction.
            prop_resp = client.post(
                f"http://127.0.0.1:{ports['node1']}/live/propose-tx",
                json=tx,
            )
            assert prop_resp.status_code == 200

            # Poll all 4 real OS processes until all 4 commit block 1.
            deadline = time.monotonic() + 15.0
            blocks_by_node: dict[str, dict[str, Any]] = {}
            while len(blocks_by_node) < 4:
                for nid in NODE_IDS:
                    if nid in blocks_by_node:
                        continue
                    r = client.get(f"http://127.0.0.1:{ports[nid]}/blocks/1")
                    if r.status_code == 200:
                        blocks_by_node[nid] = r.json()
                if len(blocks_by_node) == 4:
                    break
                if time.monotonic() >= deadline:
                    got = list(blocks_by_node)
                    raise AssertionError(
                        f"Timed out waiting for 4 processes to commit block 1; got {got}"
                    )
                time.sleep(0.1)

            expected_block_hash = blocks_by_node["node1"]["proposal"]["block_hash"]
            expected_state_hash = blocks_by_node["node1"]["proposal"]["block"]["header"][
                "state_hash"
            ]

            for nid in NODE_IDS:
                blk = blocks_by_node[nid]
                assert blk["proposal"]["block_hash"] == expected_block_hash
                assert blk["proposal"]["block"]["header"]["state_hash"] == expected_state_hash
                assert len(blk["certificate"]["signatures"]) >= 3

                tx_resp = client.get(f"http://127.0.0.1:{ports[nid]}/transactions/{tx['tx_id']}")
                assert tx_resp.status_code == 200
                assert tx_resp.json()["status"] == "committed"
                assert tx_resp.json()["height"] == 1
                assert tx_resp.json()["block_hash"] == expected_block_hash

                sender_acc = client.get(f"http://127.0.0.1:{ports[nid]}/accounts/{sender_addr}")
                assert sender_acc.status_code == 200
                assert sender_acc.json()["account"] == {
                    "address": sender_addr,
                    "balance": 60,
                    "nonce": 1,
                }

                recip_acc = client.get(f"http://127.0.0.1:{ports[nid]}/accounts/{recipient_addr}")
                assert recip_acc.status_code == 200
                assert recip_acc.json()["account"] == {
                    "address": recipient_addr,
                    "balance": 40,
                    "nonce": 0,
                }
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_peer_http_ingress_leaves_peer_id_none_and_preserves_sender_id(tmp_path: Path) -> None:
    """HTTP /peer/* ingress records sender_id from payload while leaving peer_id=None."""
    validator_keys = {nid: f"{idx + 61:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{141:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis_record = _build_genesis(
        "minivoting-w3-peerid",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx = _make_signed_tx(
        chain_id="minivoting-w3-peerid",
        sender_private_key_hex=sender_priv,
        recipient="2" * 64,
        amount=15,
        nonce=1,
    )

    async def _run() -> None:
        _cluster, storages, transports, services, apps, _router = _build_asgi_cluster(
            tmp_path, genesis_record, validator_keys
        )
        try:
            block = build_v1_block(
                storages["node2"].load_snapshot(),
                [tx],
                services["node2"].context,
                timestamp_ms=4000,
            )
            proposal = make_signed_proposal(
                context=services["node2"].context,
                block=block,
                private_key_hex=validator_keys["node1"],
            )
            vote = make_signed_vote(
                context=services["node2"].context,
                height=1,
                phase="PREPARE",
                block_hash=proposal["block_hash"],
                sender_id="node1",
                private_key_hex=validator_keys["node1"],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps["node2"]), base_url="http://node2"
            ) as client2:
                r_prop = await client2.post("/peer/propose", json=proposal)
                assert r_prop.status_code == 200
                r_vote = await client2.post("/peer/prepare", json=vote)
                assert r_vote.status_code == 200

            view = services["node2"].get_consensus_view(1)
            assert view is not None
            remote_events = [ev for ev in view.events if ev.sender_id == "node1"]
            assert len(remote_events) == 1
            assert remote_events[0].peer_id is None
            assert remote_events[0].outcome == "valid"
        finally:
            for svc in services.values():
                await svc.aclose()
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(_run())


def test_transport_request_proposal_dedups_concurrent_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """request_proposal deduplicates concurrent thread calls cleanly on the event loop thread."""
    validator_keys = {nid: f"{idx + 71:064x}" for idx, nid in enumerate(NODE_IDS)}
    genesis_record = _build_genesis("minivoting-w3-dedup", validator_keys, [])

    async def _run() -> None:
        _cluster, _storages, transports, services, _apps, _router = _build_asgi_cluster(
            tmp_path, genesis_record, validator_keys
        )
        try:
            loop = asyncio.get_running_loop()
            services["node2"].start(loop)
            gate = asyncio.Event()
            fetch_calls: list[tuple[str, int]] = []

            async def _stub_fetch_proposal(peer_id: str, height: int) -> Any:
                fetch_calls.append((peer_id, height))
                await gate.wait()
                return None

            monkeypatch.setattr(transports["node2"], "fetch_proposal", _stub_fetch_proposal)

            adapter = services["node2"].transport_adapter
            adapter.request_proposal(1)
            await asyncio.gather(
                *(asyncio.to_thread(adapter.request_proposal, 1) for _ in range(4))
            )
            await asyncio.sleep(0.05)
            assert fetch_calls == [("node1", 1)]

            gate.set()
            await services["node2"].wait_idle()
            assert 1 not in adapter._inflight_proposal_heights

            # Once completed, a subsequent request for the same height may run again.
            adapter.request_proposal(1)
            await services["node2"].wait_idle()
            assert fetch_calls == [("node1", 1), ("node1", 1)]
        finally:
            for svc in services.values():
                await svc.aclose()
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(_run())
