"""TV2-W4 real SQLite + HTTPX fault tests for T19 (leader down) and T22 (crash/restart)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.api.app import create_app
from src.api.runtime import NodeRuntime
from src.api.schemas import NodeId, Transaction
from src.consensus import (
    ConsensusError,
    ConsensusRuntimeConfig,
    ConsensusState,
    build_v1_block,
    make_signed_proposal,
)
from src.consensus._wire import (
    NODE_IDS,
    canonical_bytes,
    context_signing_bytes,
    public_key_from_private_hex,
    sha256_hex,
    sign_message,
)
from src.network import HttpPeerTransport
from src.storage import NodeStorage
from tests.fault._harness import (
    FaultAsgiRouter,
    build_fault_cluster,
    build_genesis,
    make_signed_tx,
    make_trace,
    wait_until,
    write_fault_cluster_config,
)


class _SimulatedCrash(RuntimeError):
    """Test-only fault simulating abrupt process exit between SQLite commit and network send."""


def test_t19_fixed_leader_down_enters_leader_unavailable_and_recovers(tmp_path: Path) -> None:
    """T19: Fixed leader offline stalls followers in LEADER_UNAVAILABLE; no election/quorum drop."""
    validator_keys = {nid: f"{idx + 51:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{211:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t19",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t19",
        sender_private_key_hex=sender_priv,
        recipient="1" * 64,
        amount=25,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.15,
        prepare_timeout_s=0.15,
        commit_timeout_s=0.15,
        stalled_probe_interval_s=0.4,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=1902, runtime=runtime)
        trace = make_trace("T19", cluster)
        try:
            cluster.router.offline_nodes.add("node1")
            cluster.start_all(only=("node2", "node3", "node4"))

            await wait_until(
                lambda: all(
                    cluster.services[nid].engine.state == ConsensusState.LEADER_UNAVAILABLE
                    for nid in ("node2", "node3", "node4")
                )
            )
            await asyncio.sleep(0.35)

            for nid in ("node2", "node3", "node4"):
                assert cluster.storages[nid].load_snapshot().committed_height == 0
                status_dto = cluster.services[nid].get_node_status()
                assert status_dto.consensus_state == "LEADER_UNAVAILABLE"
                assert status_dto.leader_id == "node1"
                assert status_dto.committed_height == 0
                round_dto = cluster.services[nid].get_round_status(1)
                assert round_dto is not None
                assert round_dto.consensus_state == "LEADER_UNAVAILABLE"
                assert round_dto.proposal_hash is None

            # Proposal signed by follower node2 must be rejected with 422 UNAUTHORIZED_VALIDATOR.
            ctx = cluster.services["node3"].context
            snap0 = cluster.services["node3"].storage_adapter.load_snapshot()
            fake_block = build_v1_block(snap0, [tx1], ctx, timestamp_ms=4000)
            fake_block["header"]["proposer_id"] = "node2"
            fake_block["block_hash"] = sha256_hex(canonical_bytes(fake_block["header"]))
            fake_proposal: dict[str, Any] = {
                "protocol_version": ctx.protocol_version,
                "chain_id": ctx.chain_id,
                "height": 1,
                "view": 0,
                "phase": "PROPOSE",
                "block_hash": fake_block["block_hash"],
                "sender_id": "node2",
            }
            fake_proposal["signature"] = sign_message(
                validator_keys["node2"], context_signing_bytes(fake_proposal)
            )
            fake_proposal["block"] = fake_block

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node3"]),
                base_url="http://node3",
            ) as client3:
                bad_resp = await client3.post("/peer/propose", json=fake_proposal)
                assert bad_resp.status_code == 422
                assert bad_resp.json()["detail"]["code"] == "UNAUTHORIZED_VALIDATOR"

            # When fixed leader returns, height 1 finishes cleanly across all 4 nodes.
            cluster.router.offline_nodes.remove("node1")
            cluster.services["node1"].start(asyncio.get_running_loop())
            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=4500)
            await wait_until(
                lambda: all(
                    cluster.storages[nid].load_snapshot().committed_height == 1 for nid in NODE_IDS
                )
            )
            for nid in NODE_IDS:
                assert cluster.storages[nid].load_snapshot().tip_hash == proposal["block_hash"]
            trace.capture_cluster(cluster)
            assert all(trace.node_summaries[nid]["committed_height"] == 1 for nid in NODE_IDS)
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_crash_after_persist_prepare_before_send_replays_exact_bytes(tmp_path: Path) -> None:
    """T22: Crash after SQLite persist_prepare before send replays exact own PREPARE bytes."""
    validator_keys = {nid: f"{idx + 61:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{212:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-prep",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-prep",
        sender_private_key_hex=sender_priv,
        recipient="2" * 64,
        amount=15,
        nonce=1,
    )
    tx2 = make_signed_tx(
        chain_id="minivoting-w4-t22-prep",
        sender_private_key_hex=sender_priv,
        recipient="3" * 64,
        amount=20,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.2,
        commit_timeout_s=0.2,
        stalled_probe_interval_s=0.5,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=3,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2201, runtime=runtime)
        try:
            loop = asyncio.get_running_loop()
            cluster.router.offline_nodes.update({"node3", "node4"})

            crash_triggered = False
            orig_broadcast = cluster.services["node2"].engine.transport.broadcast_vote

            def _crash_on_prepare(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                nonlocal crash_triggered
                if vote["phase"] == "PREPARE":
                    crash_triggered = True
                    raise _SimulatedCrash("simulated crash before broadcasting own PREPARE")
                orig_broadcast(vote, is_retry=is_retry)

            cluster.services["node2"].engine.transport.broadcast_vote = _crash_on_prepare  # type: ignore[method-assign]
            cluster.start_all(only=("node1", "node2"))

            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=5000)
            await wait_until(lambda: crash_triggered)

            # SQLite already persisted lock + own PREPARE; zero /peer/prepare left node2.
            assert not any(
                src == "node2" and path == "/peer/prepare"
                for src, _dst, _m, path in cluster.router.request_log
            )
            saved_prepare = cluster.storages["node2"].get_own_signed_vote(1, "PREPARE")
            assert saved_prepare is not None
            saved_bytes = canonical_bytes(saved_prepare.model_dump())

            await cluster.services["node2"].aclose()
            await cluster.transports["node2"].aclose()

            reopened = cluster.reopen_node("node2", start=False)
            replayed_votes: list[tuple[dict[str, Any], bool]] = []
            real_broadcast = reopened.engine.transport.broadcast_vote

            def _spy_broadcast(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                replayed_votes.append((dict(vote), is_retry))
                real_broadcast(vote, is_retry=is_retry)

            reopened.engine.transport.broadcast_vote = _spy_broadcast  # type: ignore[method-assign]
            reopened.start(loop)

            assert reopened.engine.state == ConsensusState.PREPARING
            assert reopened.engine.locked_block_hash == proposal["block_hash"]
            assert len(replayed_votes) == 1
            assert replayed_votes[0][1] is True
            assert canonical_bytes(replayed_votes[0][0]) == saved_bytes

            # Conflicting proposal at height 1 must be rejected after restart.
            alt_block = build_v1_block(
                reopened.storage_adapter.load_snapshot(),
                [tx2],
                reopened.context,
                timestamp_ms=5100,
            )
            alt_proposal = make_signed_proposal(
                context=reopened.context,
                block=alt_block,
                private_key_hex=validator_keys["node1"],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                base_url="http://node2",
            ) as client2:
                conflict = await client2.post("/peer/propose", json=alt_proposal)
                assert conflict.status_code == 409
                assert conflict.json()["detail"]["code"] == "PROPOSAL_CONFLICT"

            cluster.router.offline_nodes.remove("node3")
            cluster.services["node3"].start(loop)
            await wait_until(
                lambda: all(
                    cluster.storages[nid].load_snapshot().committed_height == 1
                    for nid in ("node1", "node2", "node3")
                )
            )
            for nid in ("node1", "node2", "node3"):
                assert cluster.storages[nid].load_snapshot().tip_hash == proposal["block_hash"]
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_crash_after_persist_commit_before_send_replays_exact_bytes(tmp_path: Path) -> None:
    """T22: Crash after SQLite persist_commit before send replays exact own COMMIT bytes."""
    validator_keys = {nid: f"{idx + 71:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{213:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-commit",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-commit",
        sender_private_key_hex=sender_priv,
        recipient="4" * 64,
        amount=35,
        nonce=1,
    )
    tx2 = make_signed_tx(
        chain_id="minivoting-w4-t22-commit",
        sender_private_key_hex=sender_priv,
        recipient="5" * 64,
        amount=10,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.2,
        commit_timeout_s=0.2,
        stalled_probe_interval_s=0.5,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=3,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2202, runtime=runtime)
        try:
            loop = asyncio.get_running_loop()
            cluster.router.offline_nodes.add("node4")
            # Drop peer COMMIT deliveries to node2 before _crash_on_commit triggers so
            # in-flight ASGI COMMIT requests cannot commit node2 under heavy CPU load.
            cluster.router.drop_predicate = (
                lambda _src, dst, req: dst == "node2" and req.url.path == "/peer/commit"
            )

            commit_crashed = False
            orig_broadcast = cluster.services["node2"].engine.transport.broadcast_vote

            def _crash_on_commit(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                nonlocal commit_crashed
                if vote["phase"] == "COMMIT":
                    commit_crashed = True
                    cluster.router.offline_nodes.add("node2")
                    raise _SimulatedCrash("simulated crash before broadcasting own COMMIT")
                orig_broadcast(vote, is_retry=is_retry)

            cluster.services["node2"].engine.transport.broadcast_vote = _crash_on_commit  # type: ignore[method-assign]
            cluster.start_all(only=("node1", "node2", "node3"))

            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=6000)
            await wait_until(lambda: commit_crashed)

            # Neither node1, node2, nor node3 can commit while node2 crashed before sending COMMIT.
            assert not any(
                src == "node2" and path == "/peer/commit"
                for src, _dst, _m, path in cluster.router.request_log
            )
            for nid in ("node1", "node2", "node3"):
                assert cluster.storages[nid].load_snapshot().committed_height == 0

            saved_commit = cluster.storages["node2"].get_own_signed_vote(1, "COMMIT")
            assert saved_commit is not None
            saved_bytes = canonical_bytes(saved_commit.model_dump())
            rec_before = cluster.storages["node2"].load_recovery_state()
            assert rec_before.prepared_certificate is not None
            assert rec_before.locked_block_hash == proposal["block_hash"]

            await cluster.services["node2"].aclose()
            await cluster.transports["node2"].aclose()

            cluster.router.drop_predicate = None
            cluster.router.offline_nodes.remove("node2")
            reopened = cluster.reopen_node("node2", start=False)
            replayed_votes: list[tuple[dict[str, Any], bool]] = []
            real_broadcast = reopened.engine.transport.broadcast_vote

            def _spy_broadcast(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                replayed_votes.append((dict(vote), is_retry))
                real_broadcast(vote, is_retry=is_retry)

            reopened.engine.transport.broadcast_vote = _spy_broadcast  # type: ignore[method-assign]
            reopened.start(loop)

            assert reopened.engine.state == ConsensusState.COMMITTING
            assert reopened.engine.locked_block_hash == proposal["block_hash"]
            assert len(replayed_votes) == 1
            assert replayed_votes[0][1] is True
            assert canonical_bytes(replayed_votes[0][0]) == saved_bytes

            # Conflicting proposal remains rejected after commit-phase restart.
            alt_block = build_v1_block(
                reopened.storage_adapter.load_snapshot(),
                [tx2],
                reopened.context,
                timestamp_ms=6100,
            )
            alt_proposal = make_signed_proposal(
                context=reopened.context,
                block=alt_block,
                private_key_hex=validator_keys["node1"],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                base_url="http://node2",
            ) as client2:
                conflict = await client2.post("/peer/propose", json=alt_proposal)
                assert conflict.status_code == 409
                assert conflict.json()["detail"]["code"] == "PROPOSAL_CONFLICT"

            await wait_until(
                lambda: all(
                    cluster.storages[nid].load_snapshot().committed_height == 1
                    for nid in ("node1", "node2", "node3")
                )
            )
            for nid in ("node1", "node2", "node3"):
                assert cluster.storages[nid].load_snapshot().tip_hash == proposal["block_hash"]
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_corrupted_sqlite_recovery_halts_node_safely(tmp_path: Path) -> None:
    """T22/T26: Tampering own_votes in SQLite causes SAFETY_HALT on restart without sending."""
    validator_keys = {nid: f"{idx + 81:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{214:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-tamper",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-tamper",
        sender_private_key_hex=sender_priv,
        recipient="6" * 64,
        amount=10,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2203)
        try:
            loop = asyncio.get_running_loop()
            cluster.router.offline_nodes.update({"node3", "node4"})
            cluster.start_all(only=("node1", "node2"))

            cluster.services["node1"].propose_transactions([tx1], timestamp_ms=7000)
            await wait_until(
                lambda: cluster.storages["node2"].get_own_signed_vote(1, "PREPARE") is not None
            )
            await cluster.services["node2"].aclose()
            await cluster.transports["node2"].aclose()

            # Directly tamper own_votes.vote_json signature in SQLite on disk.
            db_path = cluster.cluster_config.get_node("node2").db_path
            with sqlite3.connect(str(db_path)) as conn:
                row = conn.execute(
                    "SELECT vote_json FROM own_votes WHERE height = 1 AND phase = 'PREPARE'"
                ).fetchone()
                assert row is not None
                tampered_vote = json.loads(row[0])
                sig = tampered_vote["signature"]
                tampered_vote["signature"] = ("a" if sig[0] != "a" else "b") + sig[1:]
                conn.execute(
                    "UPDATE own_votes SET vote_json = ? WHERE height = 1 AND phase = 'PREPARE'",
                    (json.dumps(tampered_vote),),
                )
                conn.commit()

            cluster.router.request_log.clear()
            reopened = cluster.reopen_node("node2", start=False)
            with pytest.raises(ConsensusError) as exc_info:
                reopened.start(loop)
            assert exc_info.value.code == "NODE_HALTED"
            assert exc_info.value.status_code == 503
            assert reopened.engine.state == ConsensusState.SAFETY_HALT
            assert reopened.engine.locked_block_hash is None
            assert reopened.engine.own_prepare_vote is None
            assert reopened.engine.prepared_certificate is None
            assert reopened.engine.own_commit_vote is None

            with pytest.raises(ConsensusError) as status_exc:
                reopened.get_node_status()
            assert status_exc.value.code == "NODE_HALTED"
            assert not any(src == "node2" for src, _dst, _m, _p in cluster.router.request_log)
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_crash_after_persist_commit_dual_retransmits_for_lagging_peer(
    tmp_path: Path,
) -> None:
    """T22: Restarting in COMMITTING dual-retransmits PREPARE+COMMIT on STALLED to rescue peer."""
    validator_keys = {nid: f"{idx + 91:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{215:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-dual",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-dual",
        sender_private_key_hex=sender_priv,
        recipient="7" * 64,
        amount=20,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.12,
        commit_timeout_s=0.12,
        stalled_probe_interval_s=0.25,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2204, runtime=runtime)
        try:
            loop = asyncio.get_running_loop()
            cluster.router.offline_nodes.add("node4")
            # Drop PREPARE votes to node3 so node3 stays in PREPARING while node2 reaches COMMIT.
            cluster.router.drop_predicate = (
                lambda _src, dst, req: dst == "node3" and req.url.path == "/peer/prepare"
            )

            commit_crashed = False
            orig_broadcast = cluster.services["node2"].engine.transport.broadcast_vote

            def _crash_on_commit(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                nonlocal commit_crashed
                if vote["phase"] == "COMMIT":
                    commit_crashed = True
                    cluster.router.offline_nodes.add("node2")
                    raise _SimulatedCrash("crash after persist_commit")
                orig_broadcast(vote, is_retry=is_retry)

            cluster.services["node2"].engine.transport.broadcast_vote = _crash_on_commit  # type: ignore[method-assign]
            cluster.start_all(only=("node1", "node2", "node3"))

            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=8000)
            await wait_until(lambda: commit_crashed)
            await wait_until(
                lambda: cluster.services["node3"].engine.state == ConsensusState.STALLED
            )
            assert cluster.services["node3"].engine.own_commit_vote is None

            await cluster.services["node2"].aclose()
            await cluster.transports["node2"].aclose()

            # Allow PREPARE delivery again and bring node2 back online; STALLED_PROBE rescues node3.
            cluster.router.drop_predicate = None
            cluster.router.offline_nodes.remove("node2")
            reopened = cluster.reopen_node("node2", start=False)
            emitted_phases: list[str] = []
            real_broadcast = reopened.engine.transport.broadcast_vote

            def _spy_broadcast(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                emitted_phases.append(vote["phase"])
                real_broadcast(vote, is_retry=is_retry)

            reopened.engine.transport.broadcast_vote = _spy_broadcast  # type: ignore[method-assign]
            reopened.start(loop)

            await wait_until(
                lambda: all(
                    cluster.storages[nid].load_snapshot().committed_height == 1
                    for nid in ("node1", "node2", "node3")
                )
            )
            assert "PREPARE" in emitted_phases
            assert "COMMIT" in emitted_phases
            for nid in ("node1", "node2", "node3"):
                assert cluster.storages[nid].load_snapshot().tip_hash == proposal["block_hash"]
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_schema_broken_sqlite_recovery_json_halts_node_safely(tmp_path: Path) -> None:
    """T22/T26: Malformed/schema-broken recovery JSON in SQLite enters SAFETY_HALT (503)."""
    validator_keys = {nid: f"{idx + 93:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{216:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-schema-corrupt",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-schema-corrupt",
        sender_private_key_hex=sender_priv,
        recipient="8" * 64,
        amount=10,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2205)
        try:
            loop = asyncio.get_running_loop()
            cluster.router.offline_nodes.update({"node3", "node4"})
            cluster.start_all(only=("node1", "node2"))

            cluster.services["node1"].propose_transactions([tx1], timestamp_ms=8500)
            await wait_until(
                lambda: cluster.storages["node2"].get_own_signed_vote(1, "PREPARE") is not None
            )
            await cluster.services["node2"].aclose()
            await cluster.transports["node2"].aclose()

            # Break StrictWireModel schema (short signature) in SQLite own_votes.vote_json.
            db_path = cluster.cluster_config.get_node("node2").db_path
            with sqlite3.connect(str(db_path)) as conn:
                row = conn.execute(
                    "SELECT vote_json FROM own_votes WHERE height = 1 AND phase = 'PREPARE'"
                ).fetchone()
                assert row is not None
                broken_vote = json.loads(row[0])
                broken_vote["signature"] = "abcd"
                conn.execute(
                    "UPDATE own_votes SET vote_json = ? WHERE height = 1 AND phase = 'PREPARE'",
                    (json.dumps(broken_vote),),
                )
                conn.commit()

            cluster.router.request_log.clear()
            reopened = cluster.reopen_node("node2", start=False)
            with pytest.raises(ConsensusError) as exc_info:
                reopened.start(loop)
            assert exc_info.value.code == "NODE_HALTED"
            assert exc_info.value.status_code == 503
            assert reopened.engine.state == ConsensusState.SAFETY_HALT
            with pytest.raises(ConsensusError) as status_exc:
                reopened.get_node_status()
            assert status_exc.value.code == "NODE_HALTED"
            assert not any(src == "node2" for src, _dst, _m, _p in cluster.router.request_log)
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_tampered_leader_pending_proposal_halts_without_broadcasting(
    tmp_path: Path,
) -> None:
    """T22/T26: Tampered leader pending_proposal payload halts on start without broadcasting."""
    validator_keys = {nid: f"{idx + 97:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{217:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-pending-tamper",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-pending-tamper",
        sender_private_key_hex=sender_priv,
        recipient="9" * 64,
        amount=15,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2206)
        try:
            loop = asyncio.get_running_loop()
            svc1 = cluster.services["node1"]
            snap0 = svc1.storage_adapter.load_snapshot()
            block = build_v1_block(snap0, [tx1], svc1.context, timestamp_ms=8600)
            proposal = make_signed_proposal(
                context=svc1.context, block=block, private_key_hex=validator_keys["node1"]
            )
            svc1.storage_adapter.persist_leader_proposal(proposal, snap0)
            await cluster.services["node1"].aclose()
            await cluster.transports["node1"].aclose()

            # Tamper transaction amount inside pending_proposals without changing header/block_hash.
            db_path = cluster.cluster_config.get_node("node1").db_path
            with sqlite3.connect(str(db_path)) as conn:
                row = conn.execute(
                    "SELECT proposal_json FROM pending_proposals WHERE height = 1"
                ).fetchone()
                assert row is not None
                tampered_prop = json.loads(row[0])
                tampered_prop["block"]["transactions"][0]["amount"] = 99
                conn.execute(
                    "UPDATE pending_proposals SET proposal_json = ? WHERE height = 1",
                    (json.dumps(tampered_prop),),
                )
                conn.commit()

            cluster.router.request_log.clear()
            reopened = cluster.reopen_node("node1", start=False)
            with pytest.raises(ConsensusError) as exc_info:
                reopened.start(loop)
            assert exc_info.value.code == "NODE_HALTED"
            assert exc_info.value.status_code == 503
            assert reopened.engine.state == ConsensusState.SAFETY_HALT
            assert not any(src == "node1" for src, _dst, _m, _p in cluster.router.request_log)
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_missing_node_metadata_key_halts_node_safely(tmp_path: Path) -> None:
    """T22/T26: Missing required node_metadata key in SQLite halts node safely (503)."""
    validator_keys = {nid: f"{idx + 101:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{218:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-missing-meta",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2207)
        try:
            loop = asyncio.get_running_loop()
            await cluster.services["node2"].aclose()
            await cluster.transports["node2"].aclose()

            db_path = cluster.cluster_config.get_node("node2").db_path
            cluster.router.request_log.clear()
            reopened = cluster.reopen_node("node2", start=False)

            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("DELETE FROM node_metadata WHERE key = 'committed_height'")
                conn.commit()

            with pytest.raises(ConsensusError) as exc_info:
                reopened.start(loop)
            assert exc_info.value.code == "NODE_HALTED"
            assert exc_info.value.status_code == 503
            assert reopened.engine.state == ConsensusState.SAFETY_HALT
            assert reopened.engine.locked_block_hash is None
            assert reopened.engine.own_prepare_vote is None
            assert reopened.engine.prepared_certificate is None
            assert reopened.engine.own_commit_vote is None
            with pytest.raises(ConsensusError) as status_exc:
                reopened.get_node_status()
            assert status_exc.value.code == "NODE_HALTED"
            assert not any(src == "node2" for src, _dst, _m, _p in cluster.router.request_log)

            # Reopening a fresh service against an already corrupted node_metadata table
            # also translates KeyError into NODE_HALTED (503) rather than leaking KeyError.
            with pytest.raises(ConsensusError) as create_exc:
                cluster.reopen_node("node2", start=False)
            assert create_exc.value.code == "NODE_HALTED"
            assert create_exc.value.status_code == 503
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_propose_retry_after_prepare_storage_busy_reuses_proposal_and_blocks_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T22/W4-P2: Persisted leader proposal survives RAM reset after STORAGE_BUSY on PREPARE."""
    import src.consensus.engine as engine_module

    validator_keys = {nid: f"{idx + 111:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{219:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-propose-retry",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx_a = make_signed_tx(
        chain_id="minivoting-w4-t22-propose-retry",
        sender_private_key_hex=sender_priv,
        recipient="a" * 64,
        amount=15,
        nonce=1,
    )
    tx_b = make_signed_tx(
        chain_id="minivoting-w4-t22-propose-retry",
        sender_private_key_hex=sender_priv,
        recipient="b" * 64,
        amount=25,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2208)
        try:
            cluster.router.offline_nodes.add("node4")
            cluster.start_all(only=("node1", "node2", "node3"))

            svc1 = cluster.services["node1"]
            snap0 = svc1.storage_adapter.load_snapshot()
            block_a = build_v1_block(snap0, [tx_a], svc1.context, timestamp_ms=9100)
            block_b = build_v1_block(snap0, [tx_b], svc1.context, timestamp_ms=9101)

            orig_persist_prepare = svc1.storage_adapter.persist_prepare

            def _busy_once(
                proposal: dict[str, Any], own_vote: dict[str, Any], base: Any
            ) -> dict[str, Any]:
                svc1.storage_adapter.persist_prepare = orig_persist_prepare  # type: ignore[method-assign]
                raise ConsensusError(
                    "STORAGE_BUSY", "simulated SQLITE_BUSY on PREPARE", status_code=503
                )

            svc1.storage_adapter.persist_prepare = _busy_once  # type: ignore[method-assign]
            with pytest.raises(ConsensusError) as busy_exc:
                svc1.propose_block(block_a)
            assert busy_exc.value.code == "STORAGE_BUSY"
            assert busy_exc.value.status_code == 503

            # RAM still has no active proposal or durable lock, yet SQLite already persisted A.
            assert svc1.engine.locked_block_hash is None
            assert svc1.engine.active_proposal is None
            persisted_a = cluster.storages["node1"].get_proposal(1)
            assert persisted_a is not None
            assert persisted_a.block_hash == block_a["block_hash"]
            persisted_a_bytes = canonical_bytes(persisted_a.model_dump())

            sign_calls: list[str] = []
            real_signer = engine_module.make_signed_proposal

            def _spy_signer(**kwargs: Any) -> dict[str, Any]:
                sign_calls.append(str(kwargs["block"]["block_hash"]))
                return real_signer(**kwargs)

            monkeypatch.setattr(engine_module, "make_signed_proposal", _spy_signer)

            # Conflicting block B at the same height must be rejected before calling signer.
            with pytest.raises(ConsensusError) as conflict_exc:
                svc1.propose_block(block_b)
            assert conflict_exc.value.code == "PROPOSAL_CONFLICT"
            assert conflict_exc.value.status_code == 409
            assert sign_calls == []

            # Retrying block A must reuse the persisted signed proposal without re-signing.
            retried = svc1.propose_block(block_a)
            assert sign_calls == []
            assert canonical_bytes(retried) == persisted_a_bytes

            await wait_until(
                lambda: all(
                    cluster.storages[nid].load_snapshot().committed_height == 1
                    for nid in ("node1", "node2", "node3")
                )
            )
            for nid in ("node1", "node2", "node3"):
                assert cluster.storages[nid].load_snapshot().tip_hash == block_a["block_hash"]
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_leader_lock_without_own_prepare_halts_safely(tmp_path: Path) -> None:
    """T22/W4-P2: Leader restart with pending_proposal + lock but no own PREPARE halts."""
    validator_keys = {nid: f"{idx + 121:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{220:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t22-leader-lock-no-prepare",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t22-leader-lock-no-prepare",
        sender_private_key_hex=sender_priv,
        recipient="c" * 64,
        amount=12,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2209)
        try:
            loop = asyncio.get_running_loop()
            cluster.router.offline_nodes.update({"node2", "node3", "node4"})
            cluster.start_all(only=("node1",))

            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=9200)
            await wait_until(
                lambda: cluster.storages["node1"].get_own_signed_vote(1, "PREPARE") is not None
            )
            rec = cluster.storages["node1"].load_recovery_state()
            assert rec.pending_proposal is not None
            assert rec.locked_block_hash == proposal["block_hash"]
            assert rec.own_prepare_vote is not None

            await cluster.services["node1"].aclose()
            await cluster.transports["node1"].aclose()

            # Delete only own PREPARE from SQLite while leaving matching pending_proposal + lock.
            db_path = cluster.cluster_config.get_node("node1").db_path
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("DELETE FROM own_votes WHERE height = 1 AND phase = 'PREPARE'")
                conn.commit()

            cluster.router.request_log.clear()
            reopened = cluster.reopen_node("node1", start=False)
            with pytest.raises(ConsensusError) as exc_info:
                reopened.start(loop)
            assert exc_info.value.code == "NODE_HALTED"
            assert exc_info.value.status_code == 503
            assert reopened.engine.state == ConsensusState.SAFETY_HALT
            assert reopened.engine.locked_block_hash is None
            assert reopened.engine.own_prepare_vote is None
            assert not any(src == "node1" for src, _dst, _m, _p in cluster.router.request_log)
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t22_node_runtime_propose_retry_after_prepare_storage_busy_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T22/W4-P2: NodeRuntime retries persisted proposal after STORAGE_BUSY with 3 nodes."""
    import src.consensus.engine as engine_module

    validator_keys = {nid: f"{idx + 131:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{221:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    chain_id = "minivoting-w4-runtime-retry"
    genesis = build_genesis(
        chain_id,
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id=chain_id,
        sender_private_key_hex=sender_priv,
        recipient="d" * 64,
        amount=18,
        nonce=1,
    )
    runtime_cfg = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.25,
        commit_timeout_s=0.25,
        stalled_probe_interval_s=0.6,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        _, cluster_cfg = write_fault_cluster_config(tmp_path, chain_id, runtime=runtime_cfg)
        online_nodes: tuple[NodeId, ...] = ("node1", "node2", "node3")
        port_to_node: dict[int, NodeId] = {
            cluster_cfg.get_node(nid).port: nid  # type: ignore[misc]
            for nid in NODE_IDS
        }
        router = FaultAsgiRouter(port_to_node)
        router.offline_nodes.add("node4")

        runtimes: dict[NodeId, NodeRuntime] = {}
        try:
            for nid in online_nodes:
                node_cfg = cluster_cfg.get_node(nid)
                storage = NodeStorage(node_cfg.db_path, chain_id=chain_id, busy_timeout_ms=2000)
                transport = HttpPeerTransport(
                    nid,
                    cluster_cfg,
                    transport=router.transport_for(nid),
                )
                rt = NodeRuntime.create(
                    node_id=nid,
                    private_key_hex=validator_keys[nid],
                    genesis_record=genesis,
                    cluster_config=cluster_cfg,
                    storage=storage,
                    http_transport=transport,
                )
                router.register_app(node_cfg.port, create_app(runtime=rt))
                runtimes[nid] = rt

            for nid in online_nodes:
                runtimes[nid].start(loop)

            sign_calls: list[str] = []
            real_signer = engine_module.make_signed_proposal

            def _spy_signer(**kwargs: Any) -> dict[str, Any]:
                sign_calls.append(str(kwargs["block"]["block_hash"]))
                return real_signer(**kwargs)

            monkeypatch.setattr(engine_module, "make_signed_proposal", _spy_signer)

            leader = runtimes["node1"]
            orig_persist_prepare = leader.consensus.storage_adapter.persist_prepare
            busy_active = True

            def _guarded_persist_prepare(
                proposal: dict[str, Any], own_vote: dict[str, Any], base: Any
            ) -> dict[str, Any]:
                if busy_active:
                    raise ConsensusError(
                        "STORAGE_BUSY", "simulated SQLITE_BUSY on PREPARE", status_code=503
                    )
                return orig_persist_prepare(proposal, own_vote, base)

            leader.consensus.storage_adapter.persist_prepare = _guarded_persist_prepare  # type: ignore[method-assign]

            status, submission = leader.submit_transaction(Transaction.model_validate(tx1))
            assert status == 202
            assert submission.status == "pending"

            # Leader persisted proposal A in SQLite and peers voted PREPARE, while leader failed
            # persist_prepare with STORAGE_BUSY and still lacks its own PREPARE vote.
            await wait_until(
                lambda: (
                    leader.storage.get_proposal(1) is not None
                    and runtimes["node2"].consensus.engine.own_prepare_vote is not None
                    and runtimes["node3"].consensus.engine.own_prepare_vote is not None
                ),
                timeout_s=3.0,
            )
            persisted_a = leader.storage.get_proposal(1)
            assert persisted_a is not None
            assert leader.consensus.engine.active_proposal is None
            assert leader.consensus.engine.locked_block_hash is None
            assert leader.consensus.engine.own_prepare_vote is None
            assert len(sign_calls) == 1
            for nid in online_nodes:
                assert runtimes[nid].storage.load_snapshot().committed_height == 0

            # Even another proposer poll while SQLITE_BUSY persists must not re-sign.
            assert leader._try_propose_once() is False
            assert len(sign_calls) == 1

            # Clear transient STORAGE_BUSY: proposer loop retries persisted proposal A cleanly.
            busy_active = False
            leader._notify_proposer()
            await wait_until(
                lambda: all(
                    runtimes[nid].storage.load_snapshot().committed_height == 1
                    for nid in online_nodes
                ),
                timeout_s=3.0,
            )
            assert len(sign_calls) == 1
            for nid in online_nodes:
                assert runtimes[nid].storage.load_snapshot().tip_hash == persisted_a.block_hash
        finally:
            for rt in runtimes.values():
                await rt.aclose()

    asyncio.run(_run())
