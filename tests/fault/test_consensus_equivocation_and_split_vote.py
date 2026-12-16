"""TV2-W4 real SQLite + HTTPX fault tests for T15, T16, and T17."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

import httpx
import pytest

from src.consensus import (
    ConsensusRuntimeConfig,
    ConsensusState,
    build_v1_block,
    make_signed_proposal,
    make_signed_vote,
)
from src.consensus._wire import NODE_IDS, public_key_from_private_hex, sha256_hex
from tests.fault._harness import (
    build_fault_cluster,
    build_genesis,
    make_signed_tx,
    make_trace,
    wait_until,
)


def test_t15_real_out_of_order_early_votes_pull_proposal_and_commit(tmp_path: Path) -> None:
    """T15: Early PREPARE/COMMIT votes buffer at 202, pull missing proposal, and commit once."""
    validator_keys = {nid: f"{idx + 11:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{201:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t15",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t15",
        sender_private_key_hex=sender_priv,
        recipient="a" * 64,
        amount=25,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.25,
        commit_timeout_s=0.25,
        stalled_probe_interval_s=0.6,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=3,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=1501, runtime=runtime)
        trace = make_trace("T15", cluster)
        try:
            # Hold PROPOSE, FINALIZED, and node4's COMMIT to node2 so peer votes buffer first.
            cluster.router.hold_predicate = lambda src, dst, req: dst == "node2" and (
                req.url.path in ("/peer/propose", "/peer/finalized")
                or (src == "node4" and req.url.path == "/peer/commit")
            )
            cluster.router.drop_predicate = (
                lambda src, _dst, req: src == "node2" and req.url.path == "/consensus/proposal"
            )
            cluster.start_all()

            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=1000)

            # Wait for node1, node3, node4 to send PREPARE & COMMIT before node2 sees PROPOSE.
            await wait_until(
                lambda: len(cluster.services["node2"].engine.early_buffer) >= 4
                and cluster.storages["node1"].load_snapshot().committed_height == 1
            )
            assert cluster.storages["node2"].load_snapshot().committed_height == 0
            assert cluster.storages["node2"].get_own_signed_vote(1, "PREPARE") is None

            # Direct HTTP COMMIT while PROPOSE is still missing -> 202 buffered, never commits.
            late_commit = make_signed_vote(
                context=cluster.services["node2"].context,
                height=1,
                phase="COMMIT",
                block_hash=proposal["block_hash"],
                sender_id="node4",
                private_key_hex=validator_keys["node4"],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                base_url="http://node2",
            ) as client2:
                resp = await client2.post("/peer/commit", json=late_commit)
                assert resp.status_code == 202
                assert resp.json()["outcome"] == "buffered"
            assert cluster.storages["node2"].load_snapshot().committed_height == 0

            # Allow node2 to pull proposal from leader via GET /consensus/proposal?height=1.
            cluster.router.drop_predicate = None
            cluster.router.hold_predicate = None
            cluster.services["node2"].engine.transport.request_proposal(1)
            await wait_until(
                lambda: cluster.storages["node2"].load_snapshot().committed_height == 1
            )

            expected_hash = proposal["block_hash"]
            for nid in NODE_IDS:
                snap = cluster.storages[nid].load_snapshot()
                assert snap.committed_height == 1
                assert snap.tip_hash == expected_hash
                assert snap.accounts[sender_addr].balance == 75
            trace.capture_cluster(cluster)
            assert trace.node_summaries["node2"]["tip_hash"] == expected_hash
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t16_real_leader_equivocation_splits_locks_and_stalls_honest_nodes(
    tmp_path: Path,
) -> None:
    """T16: Two valid conflicting leader proposals split locks 2-2, store evidence, and stall."""
    validator_keys = {nid: f"{idx + 21:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{202:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t16",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx_a = make_signed_tx(
        chain_id="minivoting-w4-t16",
        sender_private_key_hex=sender_priv,
        recipient="a" * 64,
        amount=10,
        nonce=1,
    )
    tx_b = make_signed_tx(
        chain_id="minivoting-w4-t16",
        sender_private_key_hex=sender_priv,
        recipient="b" * 64,
        amount=20,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.12,
        commit_timeout_s=0.12,
        stalled_probe_interval_s=0.35,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=1602, runtime=runtime)
        trace = make_trace("T16", cluster)
        try:
            ctx = cluster.services["node1"].context
            snap0 = cluster.services["node1"].storage_adapter.load_snapshot()
            block_a = build_v1_block(snap0, [tx_a], ctx, timestamp_ms=1001)
            block_b = build_v1_block(snap0, [tx_b], ctx, timestamp_ms=1002)
            proposal_a = make_signed_proposal(
                context=ctx, block=block_a, private_key_hex=validator_keys["node1"]
            )
            proposal_b = make_signed_proposal(
                context=ctx, block=block_b, private_key_hex=validator_keys["node1"]
            )

            cluster.router.set_partition({"node1", "node2"}, {"node3", "node4"})
            cluster.start_all()

            for nid in ("node1", "node2"):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps[nid]),
                    base_url=f"http://{nid}",
                ) as client:
                    r = await client.post("/peer/propose", json=proposal_a)
                    assert r.status_code == 200
            for nid in ("node3", "node4"):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps[nid]),
                    base_url=f"http://{nid}",
                ) as client:
                    r = await client.post("/peer/propose", json=proposal_b)
                    assert r.status_code == 200

            await wait_until(
                lambda: all(
                    cluster.services[nid].engine.state == ConsensusState.STALLED for nid in NODE_IDS
                )
            )
            cluster.router.heal_partition()

            # Deliver conflicting proposal_b to node2 -> 409 PROPOSAL_CONFLICT + evidence saved.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                base_url="http://node2",
            ) as client2:
                conflict_resp = await client2.post("/peer/propose", json=proposal_b)
                assert conflict_resp.status_code == 409
                assert conflict_resp.json()["detail"]["code"] == "PROPOSAL_CONFLICT"

            # Allow multiple slow-probe cycles after healing: split 2-2 never commits either block.
            await asyncio.sleep(0.5)
            for nid in NODE_IDS:
                assert cluster.storages[nid].load_snapshot().committed_height == 0
                assert cluster.services[nid].engine.state == ConsensusState.STALLED

            assert (
                cluster.storages["node1"].load_recovery_state().locked_block_hash
                == (block_a["block_hash"])
            )
            assert (
                cluster.storages["node2"].load_recovery_state().locked_block_hash
                == (block_a["block_hash"])
            )
            assert (
                cluster.storages["node3"].load_recovery_state().locked_block_hash
                == (block_b["block_hash"])
            )
            assert (
                cluster.storages["node4"].load_recovery_state().locked_block_hash
                == (block_b["block_hash"])
            )

            prop_eq = cluster.services["node2"].engine.get_proposal_equivocations()
            assert 1 in prop_eq
            assert {
                prop_eq[1].proposal_a["block_hash"],
                prop_eq[1].proposal_b["block_hash"],
            } == {block_a["block_hash"], block_b["block_hash"]}
            trace.capture_cluster(cluster)
            assert trace.node_summaries["node2"]["proposal_equivocations"] == 1
        finally:
            await cluster.aclose()

    asyncio.run(_run())


@pytest.mark.parametrize("arrival_order", ["A_then_B", "B_then_A"])
@pytest.mark.parametrize("phase", ["PREPARE", "COMMIT"])
def test_t17_real_follower_double_sign_persisted_and_excluded_from_quorum(
    tmp_path: Path,
    arrival_order: Literal["A_then_B", "B_then_A"],
    phase: Literal["PREPARE", "COMMIT"],
) -> None:
    """T17: Byzantine node4 double-sign in PREPARE/COMMIT (A->B or B->A) is caught & excluded."""
    validator_keys = {nid: f"{idx + 31:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{203:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t17",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t17",
        sender_private_key_hex=sender_priv,
        recipient="c" * 64,
        amount=30,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.5,
        commit_timeout_s=0.5,
        stalled_probe_interval_s=0.5,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=3,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=1701, runtime=runtime)
        try:
            # Isolate node4; hold peer votes to/from node3 (and node1->node2 COMMIT) until tested.
            cluster.router.offline_nodes.add("node4")
            if phase == "COMMIT":
                cluster.router.hold_predicate = (
                    lambda src, dst, req: (
                        req.url.path == "/peer/commit"
                        and (
                            src == "node3" or dst == "node3" or (src == "node1" and dst == "node2")
                        )
                    )
                    or req.url.path == "/peer/finalized"
                )
            else:
                cluster.router.hold_predicate = lambda src, dst, req: (
                    req.url.path == "/peer/prepare" and src == "node3" and dst == "node2"
                ) or req.url.path in ("/peer/commit", "/peer/finalized")
            cluster.start_all(only=("node1", "node2", "node3"))

            proposal = cluster.services["node1"].propose_transactions([tx1], timestamp_ms=2000)
            if phase == "PREPARE":
                await wait_until(
                    lambda: cluster.services["node2"].engine.state == ConsensusState.PREPARING
                    and cluster.services["node2"].engine.prepare_votes is not None
                    and cluster.services["node2"].engine.prepare_votes.count == 2
                )
            else:
                await wait_until(
                    lambda: cluster.services["node2"].engine.state == ConsensusState.COMMITTING
                    and cluster.services["node2"].engine.commit_votes is not None
                    and cluster.services["node2"].engine.commit_votes.count == 1
                )

            alt_hash = "e" * 64
            vote_a = make_signed_vote(
                context=cluster.services["node2"].context,
                height=1,
                phase=phase,
                block_hash=proposal["block_hash"],
                sender_id="node4",
                private_key_hex=validator_keys["node4"],
            )
            vote_b = make_signed_vote(
                context=cluster.services["node2"].context,
                height=1,
                phase=phase,
                block_hash=alt_hash,
                sender_id="node4",
                private_key_hex=validator_keys["node4"],
            )
            first_vote, second_vote = (
                (vote_a, vote_b) if arrival_order == "A_then_B" else (vote_b, vote_a)
            )
            route = "/peer/prepare" if phase == "PREPARE" else "/peer/commit"

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                base_url="http://node2",
            ) as client2:
                r1 = await client2.post(route, json=first_vote)
                assert r1.status_code == 200
                r2 = await client2.post(route, json=second_vote)
                assert r2.status_code == 409
                assert r2.json()["detail"]["code"] == "VOTE_CONFLICT"

            eq_rows = cluster.storages["node2"].list_equivocations(height=1)
            assert len(eq_rows) == 1
            assert eq_rows[0].phase == phase
            assert eq_rows[0].sender_id == "node4"
            assert eq_rows[0].vote_a.block_hash < eq_rows[0].vote_b.block_hash
            assert {eq_rows[0].vote_a.block_hash, eq_rows[0].vote_b.block_hash} == {
                proposal["block_hash"],
                alt_hash,
            }

            vote_set = (
                cluster.services["node2"].engine.prepare_votes
                if phase == "PREPARE"
                else cluster.services["node2"].engine.commit_votes
            )
            assert vote_set is not None
            assert "node4" not in vote_set.quorum_votes
            expected_count = 2 if phase == "PREPARE" else 1
            assert vote_set.count == expected_count

            # Release node3's honest vote -> 3 honest validators finish committing height 1.
            cluster.router.hold_predicate = None
            await cluster.router.release_held()
            await wait_until(
                lambda: all(
                    cluster.storages[nid].load_snapshot().committed_height == 1
                    for nid in ("node1", "node2", "node3")
                )
            )

            finalized = cluster.storages["node2"].get_finalized(1)
            assert finalized is not None
            assert set(finalized.certificate.signatures.keys()) == {"node1", "node2", "node3"}
            assert "node4" not in finalized.certificate.signatures
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t17_early_buffer_equivocation_and_offline_honest_stall(tmp_path: Path) -> None:
    """T17: Early-buffer B->A equivocation excludes node4; f=1 + 1 offline stalls at height 0."""
    validator_keys = {nid: f"{idx + 41:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{204:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t17-early",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx1 = make_signed_tx(
        chain_id="minivoting-w4-t17-early",
        sender_private_key_hex=sender_priv,
        recipient="d" * 64,
        amount=15,
        nonce=1,
    )
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.4,
        prepare_timeout_s=0.12,
        commit_timeout_s=0.12,
        stalled_probe_interval_s=0.35,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=1702, runtime=runtime)
        try:
            # Isolate node3 and node4; drop GET /consensus/proposal from node2.
            cluster.router.offline_nodes.update({"node3", "node4"})
            cluster.router.drop_predicate = (
                lambda src, _dst, req: src == "node2" and req.url.path == "/consensus/proposal"
            )
            cluster.start_all(only=("node1", "node2"))

            ctx = cluster.services["node2"].context
            snap0 = cluster.services["node2"].storage_adapter.load_snapshot()
            block = build_v1_block(snap0, [tx1], ctx, timestamp_ms=3000)
            proposal = make_signed_proposal(
                context=ctx, block=block, private_key_hex=validator_keys["node1"]
            )
            alt_hash = "f" * 64

            vote_b = make_signed_vote(
                context=ctx,
                height=1,
                phase="PREPARE",
                block_hash=alt_hash,
                sender_id="node4",
                private_key_hex=validator_keys["node4"],
            )
            vote_a = make_signed_vote(
                context=ctx,
                height=1,
                phase="PREPARE",
                block_hash=block["block_hash"],
                sender_id="node4",
                private_key_hex=validator_keys["node4"],
            )
            honest_prep1 = make_signed_vote(
                context=ctx,
                height=1,
                phase="PREPARE",
                block_hash=block["block_hash"],
                sender_id="node1",
                private_key_hex=validator_keys["node1"],
            )

            # Deliver B then A into node2's early buffer before PROPOSE arrives.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                base_url="http://node2",
            ) as client2:
                assert (await client2.post("/peer/prepare", json=vote_b)).status_code == 202
                assert (await client2.post("/peer/prepare", json=vote_a)).status_code == 202
                assert (await client2.post("/peer/prepare", json=honest_prep1)).status_code == 202
                assert (await client2.post("/peer/propose", json=proposal)).status_code == 200

            eq_rows = cluster.storages["node2"].list_equivocations(height=1)
            assert len(eq_rows) == 1
            assert eq_rows[0].sender_id == "node4"
            assert eq_rows[0].vote_a.block_hash == block["block_hash"]
            assert eq_rows[0].vote_b.block_hash == alt_hash
            assert cluster.services["node2"].engine.prepare_votes is not None
            assert cluster.services["node2"].engine.prepare_votes.voter_ids() == [
                "node1",
                "node2",
            ]

            # With node3 offline and node4 equivocating, node2 only has 2 honest votes -> STALLED.
            await wait_until(
                lambda: cluster.services["node2"].engine.state == ConsensusState.STALLED
            )
            assert cluster.storages["node2"].load_snapshot().committed_height == 0
        finally:
            await cluster.aclose()

    asyncio.run(_run())
