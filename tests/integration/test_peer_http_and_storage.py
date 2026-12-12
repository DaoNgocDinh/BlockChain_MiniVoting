"""End-to-end real HTTP (FastAPI + HTTPX) and per-node SQLite integration tests (Issue #7).

Exercises 4 isolated MiniVoting validator nodes (node1..node4), each with its own
NodeStorage SQLite database, StorageBackedPeerIngress, HttpPeerTransport, and
FastAPI app created via create_app(...):
- Leader proposal persistence before HTTP broadcast -> 200 accepted / duplicate / 409 conflict
- Peer vote broadcast -> 200 accepted / duplicate / 409 VOTE_CONFLICT + equivocation saved in SQLite
- Pull endpoints (GET /consensus/proposal, GET /blocks, GET /blocks/{h}, GET /accounts/{a},
  GET /transactions/{tx_id}) backed by real SQLite snapshots
- Early vote buffer (202 buffered, 200 duplicate, 429 EARLY_BUFFER_FULL + Retry-After: 2),
  future-height guard (409 HEIGHT_AHEAD), route/phase/chain mismatch (409 CONTEXT_MISMATCH),
  non-leader proposal (422 UNAUTHORIZED_VALIDATOR), oversized body limits (413 PAYLOAD_TOO_LARGE)
- Finalized endpoint (202 sync-required, 503 CONSENSUS_NOT_READY in W2, 200 duplicate,
  503 NODE_HALTED on conflicting committed height)
- SQLite contention -> HTTP 503 STORAGE_BUSY + Retry-After: 2 -> clean retry after unlock
"""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from src.api.app import create_app
from src.api.schemas import (
    MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
    MAX_TX_OR_VOTE_BODY_BYTES,
    AccountState,
    FinalizedBlock,
    GenesisRecord,
    NodeId,
    Proposal,
    Vote,
)
from src.network import (
    BoundedEarlyVoteBuffer,
    ClusterConfig,
    HttpPeerTransport,
    StorageBackedPeerIngress,
    load_cluster_config,
)
from src.storage import ExecutionResult, NodeStorage

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"
NODE_IDS: tuple[NodeId, ...] = ("node1", "node2", "node3", "node4")


def _load_fixture() -> dict[str, Any]:
    with open(FIXTURE_PATH, encoding="utf-8") as f:
        return json.load(f)


class _MultiNodeAsgiRouter(httpx.AsyncBaseTransport):
    """Route real HTTPX requests by TCP port into each validator's FastAPI ASGI app."""

    def __init__(self, port_to_transport: dict[int, httpx.ASGITransport]) -> None:
        self._port_to_transport = port_to_transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port
        if port not in self._port_to_transport:
            raise httpx.ConnectError(f"No node listening on port {port}", request=request)
        return await self._port_to_transport[port].handle_async_request(request)


def _write_cluster_config(tmp_path: Path, chain_id: str) -> tuple[Path, ClusterConfig]:
    cfg_path = tmp_path / "config" / "nodes.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "chain_id": chain_id,
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "generated",
        "nodes": [
            {
                "id": f"node{i}",
                "host": "127.0.0.1",
                "port": 8000 + i,
                "data_dir": f"data/node{i}",
                "key_path": f"keys/node{i}.key",
            }
            for i in range(1, 5)
        ],
    }
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    return cfg_path, load_cluster_config(cfg_path)


def _build_four_node_cluster(
    tmp_path: Path,
    genesis_record: GenesisRecord,
    *,
    busy_timeout_ms: int = 2000,
) -> tuple[
    ClusterConfig,
    dict[NodeId, NodeStorage],
    dict[NodeId, HttpPeerTransport],
    dict[NodeId, Any],
    _MultiNodeAsgiRouter,
]:
    chain_id = genesis_record.genesis.chain_id
    cfg_path, cluster = _write_cluster_config(tmp_path, chain_id)

    storages: dict[NodeId, NodeStorage] = {}
    apps: dict[NodeId, Any] = {}
    port_to_asgi: dict[int, httpx.ASGITransport] = {}
    router = _MultiNodeAsgiRouter(port_to_asgi)
    transports: dict[NodeId, HttpPeerTransport] = {}

    for nid in NODE_IDS:
        node_cfg = cluster.get_node(nid)
        storage = NodeStorage(
            node_cfg.db_path,
            chain_id=chain_id,
            busy_timeout_ms=busy_timeout_ms,
        )
        storage.initialize_genesis(genesis_record)
        storages[nid] = storage

        transport = HttpPeerTransport(nid, cluster, transport=router)
        transports[nid] = transport

        ingress = StorageBackedPeerIngress(
            node_id=nid,
            leader_id="node1",
            storage=storage,
            early_buffer=BoundedEarlyVoteBuffer(),
        )
        app = create_app(
            node_id=nid,
            config_path=cfg_path,
            storage=storage,
            peer_ingress=ingress,
            transport=transport,
        )
        apps[nid] = app
        port_to_asgi[node_cfg.port] = httpx.ASGITransport(app=app)

    return cluster, storages, transports, apps, router


def test_four_node_propose_vote_equivocation_and_queries_over_http_and_sqlite(
    tmp_path: Path,
) -> None:
    fixture = _load_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized = FinalizedBlock.model_validate(fixture["finalized_block"])
    proposal = finalized.proposal
    post_state = [AccountState.model_validate(item) for item in fixture["post_state"]]
    node2_prepare = Vote.model_validate(fixture["prepare_votes"][1])

    _cluster, storages, transports, _apps, router = _build_four_node_cluster(
        tmp_path,
        genesis_record,
    )

    async def scenario() -> None:
        try:
            # 1. Leader persists proposal locally BEFORE broadcasting over HTTP.
            base_n1 = storages["node1"].load_snapshot()
            storages["node1"].persist_leader_proposal(proposal, base_n1)

            propose_results = await transports["node1"].broadcast_proposal(proposal)
            assert len(propose_results) == 3
            assert all(res.ok and res.status_code == 200 for res in propose_results)
            assert all(
                res.receipt is not None and res.receipt.outcome == "accepted"
                for res in propose_results
            )

            # Followers durably stored the proposal in their independent SQLite DBs.
            for fid in ("node2", "node3", "node4"):
                assert storages[fid].get_proposal(1) == proposal

            # 2. Re-broadcasting exact same proposal is idempotent -> 200 duplicate.
            dup_results = await transports["node1"].broadcast_proposal(proposal, is_retry=True)
            assert all(
                res.ok
                and res.status_code == 200
                and res.receipt
                and res.receipt.outcome == "duplicate"
                for res in dup_results
            )

            # 3. Conflicting proposal at same height -> 409 PROPOSAL_CONFLICT.
            alt_prop_raw = proposal.model_dump()
            alt_prop_raw["block_hash"] = "c" * 64
            alt_prop_raw["block"]["block_hash"] = "c" * 64
            alt_prop = Proposal.model_validate(alt_prop_raw)
            conflict_res = await transports["node1"].send_proposal("node2", alt_prop)
            assert conflict_res.ok is False
            assert conflict_res.retryable is False
            assert conflict_res.status_code == 409
            assert conflict_res.error_code == "PROPOSAL_CONFLICT"

            # 4. Node2 broadcasts PREPARE -> peers accept, duplicate resend -> duplicate,
            #    conflicting vote -> 409 VOTE_CONFLICT + equivocation saved in peer SQLite!
            vote_results = await transports["node2"].broadcast_vote(node2_prepare)
            assert all(
                res.ok
                and res.status_code == 200
                and res.receipt
                and res.receipt.outcome == "accepted"
                for res in vote_results
            )

            vote_dup = await transports["node2"].send_vote("node3", node2_prepare)
            assert vote_dup.ok is True
            assert vote_dup.receipt is not None
            assert vote_dup.receipt.outcome == "duplicate"

            equiv_raw = node2_prepare.model_dump()
            equiv_raw["block_hash"] = "d" * 64
            equiv_raw["signature"] = "d" * 128
            equiv_vote = Vote.model_validate(equiv_raw)
            equiv_res = await transports["node2"].send_vote("node3", equiv_vote)
            assert equiv_res.ok is False
            assert equiv_res.status_code == 409
            assert equiv_res.error_code == "VOTE_CONFLICT"

            eq_rows = storages["node3"].list_equivocations(height=1)
            assert len(eq_rows) == 1
            assert eq_rows[0].sender_id == "node2"

            # 5. Follower pulls stored proposal via GET /consensus/proposal?height=1.
            pulled_prop = await transports["node2"].fetch_proposal("node1", 1)
            assert pulled_prop == proposal

            # 6. Commit height 1 on node1, then verify fetch_finalized & HTTP ledger queries.
            exec_res = ExecutionResult(
                state_hash=proposal.block.header.state_hash,
                updated_accounts={acc.address: acc for acc in post_state},
                tx_ids=(proposal.block.transactions[0].tx_id,),
            )
            assert (
                storages["node1"].apply_committed_block(finalized, base_n1, exec_res).status
                == "APPLIED"
            )

            pulled_finalized = await transports["node2"].fetch_finalized("node1", 1)
            assert pulled_finalized == finalized

            async with httpx.AsyncClient(
                transport=router, base_url="http://127.0.0.1:8001"
            ) as client:
                blocks_resp = await client.get("/blocks?from_height=0&limit=10")
                assert blocks_resp.status_code == 200
                assert blocks_resp.headers["cache-control"] == "no-store"
                page = blocks_resp.json()
                assert page["committed_height"] == 1
                assert [item["height"] for item in page["items"]] == [0, 1]

                block0_resp = await client.get("/blocks/0")
                assert block0_resp.status_code == 200
                assert block0_resp.json()["genesis_hash"] == genesis_record.genesis_hash

                block1_resp = await client.get("/blocks/1")
                assert block1_resp.status_code == 200
                assert block1_resp.json()["proposal"]["block_hash"] == proposal.block_hash

                missing_block = await client.get("/blocks/99")
                assert missing_block.status_code == 404
                assert missing_block.json()["detail"]["code"] == "BLOCK_NOT_FOUND"

                sender_addr = "067bd8fae4ca0c3d10cc3502783ac051adb7e9f53ef17b4da7acd2430605c7d0"
                acc_resp = await client.get(f"/accounts/{sender_addr}")
                assert acc_resp.status_code == 200
                assert acc_resp.json()["account"]["balance"] == 80
                assert acc_resp.json()["account"]["nonce"] == 1
                assert acc_resp.json()["committed_height"] == 1

                tx_id = proposal.block.transactions[0].tx_id
                tx_resp = await client.get(f"/transactions/{tx_id}")
                assert tx_resp.status_code == 200
                assert tx_resp.json()["status"] == "committed"
                assert tx_resp.json()["height"] == 1

                unknown_tx = await client.get(f"/transactions/{'0' * 64}")
                assert unknown_tx.status_code == 200
                assert unknown_tx.json()["status"] == "local-unknown"

            # Verify live transport counters recorded both outbound and inbound messages.
            n1_counters = transports["node1"].snapshot_peer_counters()
            n2_counters = transports["node2"].snapshot_peer_counters()
            assert n1_counters.propose.sent == 7  # 3 initial + 3 retry + 1 conflict test
            assert n1_counters.propose.retry_sent == 3
            assert n2_counters.propose.received == 3
            assert n2_counters.prepare.sent == 5
        finally:
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(scenario())


def test_early_vote_buffer_future_height_context_and_payload_guards_t30(tmp_path: Path) -> None:
    fixture = _load_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal
    prep_vote = Vote.model_validate(fixture["prepare_votes"][0])
    commit_vote = Vote.model_validate(fixture["commit_votes"][0])

    _cluster, _storages, transports, _apps, router = _build_four_node_cluster(
        tmp_path,
        genesis_record,
    )

    async def scenario() -> None:
        try:
            async with httpx.AsyncClient(
                transport=router, base_url="http://127.0.0.1:8002"
            ) as client:
                # 1. Early vote before proposal -> 202 buffered, duplicate -> 200 duplicate.
                r1 = await client.post("/peer/prepare", json=prep_vote.model_dump())
                assert r1.status_code == 202
                assert r1.json() == {"node_id": "node2", "height": 1, "outcome": "buffered"}

                r2 = await client.post("/peer/prepare", json=prep_vote.model_dump())
                assert r2.status_code == 200
                assert r2.json()["outcome"] == "duplicate"

                # 2nd hash from same sender buffered; 3rd hash rejected with 429 + Retry-After: 2.
                v_alt1 = prep_vote.model_dump()
                v_alt1["block_hash"] = "a" * 64
                v_alt1["signature"] = "a" * 128
                r3 = await client.post("/peer/prepare", json=v_alt1)
                assert r3.status_code == 202

                v_alt2 = prep_vote.model_dump()
                v_alt2["block_hash"] = "b" * 64
                v_alt2["signature"] = "b" * 128
                r4 = await client.post("/peer/prepare", json=v_alt2)
                assert r4.status_code == 429
                assert r4.headers["retry-after"] == "2"
                assert r4.json()["detail"]["code"] == "EARLY_BUFFER_FULL"

                # 2. Future height (> target_height=1) rejected with 409 HEIGHT_AHEAD.
                future_vote = prep_vote.model_dump()
                future_vote["height"] = 2
                r_fut_v = await client.post("/peer/prepare", json=future_vote)
                assert r_fut_v.status_code == 409
                assert r_fut_v.json()["detail"]["code"] == "HEIGHT_AHEAD"

                future_prop = proposal.model_dump()
                future_prop["height"] = 2
                future_prop["block"]["header"]["height"] = 2
                r_fut_p = await client.post("/peer/propose", json=future_prop)
                assert r_fut_p.status_code == 409
                assert r_fut_p.json()["detail"]["code"] == "HEIGHT_AHEAD"

                # 3. Route/phase mismatch and chain_id mismatch -> 409 CONTEXT_MISMATCH.
                r_wrong_phase1 = await client.post("/peer/prepare", json=commit_vote.model_dump())
                assert r_wrong_phase1.status_code == 409
                assert r_wrong_phase1.json()["detail"]["code"] == "CONTEXT_MISMATCH"

                r_wrong_phase2 = await client.post("/peer/commit", json=prep_vote.model_dump())
                assert r_wrong_phase2.status_code == 409
                assert r_wrong_phase2.json()["detail"]["code"] == "CONTEXT_MISMATCH"

                wrong_chain_vote = prep_vote.model_dump()
                wrong_chain_vote["chain_id"] = "wrong-chain-id"
                r_wrong_chain = await client.post("/peer/prepare", json=wrong_chain_vote)
                assert r_wrong_chain.status_code == 409
                assert r_wrong_chain.json()["detail"]["code"] == "CONTEXT_MISMATCH"

                # 4. Non-leader proposal -> 422 UNAUTHORIZED_VALIDATOR.
                bad_leader_prop = proposal.model_dump()
                bad_leader_prop["sender_id"] = "node2"
                bad_leader_prop["block"]["header"]["proposer_id"] = "node2"
                r_bad_leader = await client.post("/peer/propose", json=bad_leader_prop)
                assert r_bad_leader.status_code == 422
                assert r_bad_leader.json()["detail"]["code"] == "UNAUTHORIZED_VALIDATOR"

                # 5. Oversized payload guards -> 413 PAYLOAD_TOO_LARGE (T30).
                big_vote_bytes = b'{"pad":"' + (b"a" * MAX_TX_OR_VOTE_BODY_BYTES) + b'"}'
                r_big_vote = await client.post(
                    "/peer/prepare",
                    content=big_vote_bytes,
                    headers={"Content-Type": "application/json"},
                )
                assert r_big_vote.status_code == 413
                assert r_big_vote.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

                big_prop_bytes = b'{"pad":"' + (b"b" * MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES) + b'"}'
                r_big_prop = await client.post(
                    "/peer/propose",
                    content=big_prop_bytes,
                    headers={"Content-Type": "application/json"},
                )
                assert r_big_prop.status_code == 413
                assert r_big_prop.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"
        finally:
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(scenario())


def test_finalized_endpoint_sync_required_duplicate_stale_and_conflict(tmp_path: Path) -> None:
    fixture = _load_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    finalized = FinalizedBlock.model_validate(fixture["finalized_block"])
    post_state = [AccountState.model_validate(item) for item in fixture["post_state"]]
    prep_vote = Vote.model_validate(fixture["prepare_votes"][0])

    _cluster, storages, transports, _apps, _router = _build_four_node_cluster(
        tmp_path,
        genesis_record,
    )

    async def scenario() -> None:
        try:
            # 1. Finalized block ahead of target_height=1 -> 202 sync-required.
            ahead_raw = finalized.model_dump()
            ahead_raw["proposal"]["height"] = 5
            ahead_raw["proposal"]["block"]["header"]["height"] = 5
            ahead_raw["certificate"]["height"] = 5
            ahead_finalized = FinalizedBlock.model_validate(ahead_raw)

            r_ahead = await transports["node1"].send_finalized("node2", ahead_finalized)
            assert r_ahead.ok is True
            assert r_ahead.status_code == 202
            assert r_ahead.receipt is not None
            assert r_ahead.receipt.outcome == "sync-required"

            # 2. Finalized block at target_height=1 in W2 -> 503 CONSENSUS_NOT_READY
            #    (never commits unverified blocks before W3 crypto/execution wiring).
            r_target = await transports["node1"].send_finalized("node2", finalized)
            assert r_target.ok is False
            assert r_target.status_code == 503
            assert r_target.error_code == "CONSENSUS_NOT_READY"

            # 3. After committing height 1 on node2:
            #    - Same block_hash -> 200 duplicate
            #    - Different block_hash -> 503 NODE_HALTED
            #    - Old height vote -> 200 ignored-stale
            base_n2 = storages["node2"].load_snapshot()
            exec_res = ExecutionResult(
                state_hash=finalized.proposal.block.header.state_hash,
                updated_accounts={acc.address: acc for acc in post_state},
                tx_ids=(finalized.proposal.block.transactions[0].tx_id,),
            )
            assert (
                storages["node2"].apply_committed_block(finalized, base_n2, exec_res).status
                == "APPLIED"
            )

            r_dup = await transports["node1"].send_finalized("node2", finalized)
            assert r_dup.ok is True
            assert r_dup.status_code == 200
            assert r_dup.receipt is not None
            assert r_dup.receipt.outcome == "duplicate"

            conflict_raw = finalized.model_dump()
            conflict_raw["proposal"]["block_hash"] = "e" * 64
            conflict_raw["proposal"]["block"]["block_hash"] = "e" * 64
            conflict_raw["certificate"]["block_hash"] = "e" * 64
            conflict_finalized = FinalizedBlock.model_validate(conflict_raw)
            r_conflict = await transports["node1"].send_finalized("node2", conflict_finalized)
            assert r_conflict.ok is False
            assert r_conflict.status_code == 503
            assert r_conflict.error_code == "NODE_HALTED"

            r_stale_vote = await transports["node1"].send_vote("node2", prep_vote)
            assert r_stale_vote.ok is True
            assert r_stale_vote.status_code == 200
            assert r_stale_vote.receipt is not None
            assert r_stale_vote.receipt.outcome == "ignored-stale"
        finally:
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(scenario())


def test_storage_busy_maps_to_http_503_with_retry_after_and_recovers(tmp_path: Path) -> None:
    fixture = _load_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal

    _cluster, storages, transports, _apps, _router = _build_four_node_cluster(
        tmp_path,
        genesis_record,
        busy_timeout_ms=50,
    )

    async def scenario() -> None:
        blocker = sqlite3.connect(str(storages["node2"].db_path), isolation_level=None)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            busy_res = await transports["node1"].send_proposal("node2", proposal)
            assert busy_res.ok is False
            assert busy_res.retryable is True
            assert busy_res.status_code == 503
            assert busy_res.error_code == "STORAGE_BUSY"
            assert busy_res.retry_after_s == 2.0
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

        try:
            ok_res = await transports["node1"].send_proposal("node2", proposal, is_retry=True)
            assert ok_res.ok is True
            assert ok_res.status_code == 200
            assert ok_res.receipt is not None
            assert ok_res.receipt.outcome == "accepted"
        finally:
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(scenario())


def test_no_sqlite_transaction_held_across_http_await(tmp_path: Path) -> None:
    """Verify persist-before-send closes SQLite write tx before any HTTP await."""
    fixture = _load_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal

    cluster, storages, transports, _apps, router = _build_four_node_cluster(
        tmp_path,
        genesis_record,
    )

    class _LockProbingTransport(httpx.AsyncBaseTransport):
        def __init__(self, inner: httpx.AsyncBaseTransport, sender_db: Path) -> None:
            self._inner = inner
            self._sender_db = sender_db
            self.probed_ok = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            # While HTTP call is in-flight, sender's SQLite DB must NOT be in a write tx.
            probe = sqlite3.connect(str(self._sender_db), timeout=0.05, isolation_level=None)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("ROLLBACK")
                self.probed_ok = True
            finally:
                probe.close()
            return await self._inner.handle_async_request(request)

    async def scenario() -> None:
        probe_transport = _LockProbingTransport(router, storages["node1"].db_path)
        sender_transport = HttpPeerTransport("node1", cluster, transport=probe_transport)
        try:
            base = storages["node1"].load_snapshot()
            storages["node1"].persist_leader_proposal(proposal, base)
            res = await sender_transport.send_proposal("node2", proposal)
            assert res.ok is True
            assert probe_transport.probed_ok is True
        finally:
            await sender_transport.aclose()
            for tr in transports.values():
                await tr.aclose()

    asyncio.run(scenario())


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_real_tcp_uvicorn_httpx_sqlite_roundtrip(tmp_path: Path) -> None:
    """Verify genuine TCP loopback HTTPX <-> Uvicorn FastAPI <-> SQLite round-trip."""
    fixture = _load_fixture()
    genesis_record = GenesisRecord.model_validate(fixture["genesis_record"])
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal
    chain_id = genesis_record.genesis.chain_id

    ports = [_pick_free_port() for _ in range(4)]
    cfg_path = tmp_path / "config" / "nodes.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_payload = {
        "chain_id": chain_id,
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "generated",
        "nodes": [
            {
                "id": f"node{i}",
                "host": "127.0.0.1",
                "port": ports[i - 1],
                "data_dir": f"data/node{i}",
                "key_path": f"keys/node{i}.key",
            }
            for i in range(1, 5)
        ],
    }
    cfg_path.write_text(json.dumps(cfg_payload), encoding="utf-8")
    cluster = load_cluster_config(cfg_path)

    node2_cfg = cluster.get_node("node2")
    node2_storage = NodeStorage(node2_cfg.db_path, chain_id=chain_id)
    node2_storage.initialize_genesis(genesis_record)
    node2_ingress = StorageBackedPeerIngress(
        node_id="node2",
        leader_id="node1",
        storage=node2_storage,
    )
    node2_app = create_app(
        node_id="node2",
        config_path=cfg_path,
        storage=node2_storage,
        peer_ingress=node2_ingress,
    )

    async def scenario() -> None:
        config = uvicorn.Config(
            node2_app,
            host="127.0.0.1",
            port=node2_cfg.port,
            log_level="error",
        )
        server = uvicorn.Server(config)
        server_task = asyncio.create_task(server.serve())
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.02)
            assert server.started, "Uvicorn server failed to bind loopback port"

            async with HttpPeerTransport("node1", cluster) as leader_transport:
                res = await leader_transport.send_proposal("node2", proposal)
                assert res.ok is True
                assert res.status_code == 200
                assert res.receipt is not None
                assert res.receipt.outcome == "accepted"

                fetched = await leader_transport.fetch_proposal("node2", 1)
                assert fetched == proposal
        finally:
            server.should_exit = True
            await server_task

    asyncio.run(scenario())
