"""Reproducible TV2-W6 demo runner with real Ed25519 signatures, SQLite WAL, and raw logs.

Demonstrates the required TV2-W6 scenarios without mocking vote/certificate verification:
1. `quorum_wait_then_commit`: 2 PREPARE votes remain pending (height 0, balance unchanged);
   adding a 3rd validator produces a real 3/4 CommitCertificate and commits height 1.
2. `duplicate_and_forged_votes`: forged signatures and unknown senders are rejected (422),
   100 duplicate vote deliveries count as 1 identity (T12), and follower equivocation (T17)
   persists `consensus_equivocations` (`409 VOTE_CONFLICT`) while 3 honest nodes still commit.
3. `leader_offline_stall`: fixed leader offline puts followers in `LEADER_UNAVAILABLE`,
   rejects unauthorized non-leader proposals (422), and keeps height at 0 (T19).
4. `leader_equivocation_split`: leader signing two conflicting proposals splits honest locks
   2-2, persists `ProposalEquivocationEvidence` (409), and stalls with 0 commits and 0 forks (T16).

Usage:
    .\\.venv\\Scripts\\python.exe scripts/w6_consensus_demo.py [--seed 6101] [--output <path>]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiments.consensus_analysis import (  # noqa: E402
    _attach_log_capture,
    _build_live_cluster,
    _make_signed_tx,
    _wait_until,
    reconcile_live_metrics_with_raw_logs,
)
from src.consensus import (  # noqa: E402
    ConsensusChainContext,
    ConsensusRuntimeConfig,
    ConsensusState,
    build_v1_block,
    make_signed_proposal,
    make_signed_vote,
    verify_certificate,
)
from src.consensus._wire import (  # noqa: E402
    NODE_IDS,
    PROTOCOL_VERSION,
    canonical_bytes,
    public_key_from_private_hex,
    sha256_hex,
)


def _flip_hex_byte(sig_hex: str) -> str:
    return sig_hex[:-2] + ("00" if sig_hex[-2:] != "00" else "11")


async def _run_quorum_wait_then_commit(seed: int) -> dict[str, Any]:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.5,
        prepare_timeout_s=0.4,
        commit_timeout_s=0.4,
        stalled_probe_interval_s=0.5,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=6,
    )
    capture, detach = _attach_log_capture("quorum_wait_then_commit")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cluster, alice_priv, bob_addr, chain_id = _build_live_cluster(
                Path(tmp),
                chain_id=f"minivoting-w6-quorum-{seed}",
                seed=seed,
                runtime=runtime,
                base_port=8601,
            )
            alice_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(alice_priv)))
            cluster.router.offline_nodes.add("node4")
            cluster.router.set_partition({"node1", "node2"}, {"node3"})
            cluster.start_all(only=("node1", "node2", "node3"))
            try:
                tx = _make_signed_tx(
                    chain_id=chain_id,
                    sender_private_key_hex=alice_priv,
                    recipient=bob_addr,
                    amount=25,
                    nonce=1,
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node1"]),
                    base_url=cluster.cluster_cfg.get_node("node1").base_url,
                ) as c1:
                    tx_resp = await c1.post("/transactions", json=tx)
                    assert tx_resp.status_code == 202

                    await _wait_until(
                        lambda: (
                            cluster.services["node1"].engine.state == ConsensusState.PREPARING
                            and cluster.services["node2"].engine.state == ConsensusState.PREPARING
                            and cluster.services["node1"].engine.prepare_votes is not None
                            and cluster.services["node1"].engine.prepare_votes.count == 2
                        ),
                        timeout_s=5.0,
                    )

                    status_before = (await c1.get("/status")).json()
                    round_before = (await c1.get("/consensus/1")).json()["round"]
                    alice_before = (await c1.get(f"/accounts/{alice_addr}")).json()

                    # Heal node3 so 3rd honest validator joins quorum (node4 stays offline).
                    cluster.router.heal_partition()
                    await _wait_until(
                        lambda: all(
                            cluster.services[n].engine.committed_height == 1
                            for n in ("node1", "node2", "node3")
                        ),
                        timeout_s=5.0,
                    )
                    for nid in ("node1", "node2", "node3"):
                        await cluster.services[nid].wait_idle(timeout_s=3.0)

                    block_view = (await c1.get("/blocks/1")).json()
                    alice_after = (await c1.get(f"/accounts/{alice_addr}")).json()
                    bob_after = (await c1.get(f"/accounts/{bob_addr}")).json()

                metrics = await cluster.fetch_metrics_all()
                reconciled = reconcile_live_metrics_with_raw_logs(
                    metrics, capture.traces, capture.dispatches
                )
                ctx = ConsensusChainContext.from_genesis_record(cluster.genesis_record)
                block_hash = block_view["proposal"]["block_hash"]
                verified_cert = verify_certificate(
                    block_view["certificate"],
                    ctx,
                    height=1,
                    phase="COMMIT",
                    block_hash=block_hash,
                )
                return {
                    "genesis_record": cluster.genesis_record,
                    "tx_id": tx["tx_id"],
                    "before_quorum": {
                        "committed_height": status_before["committed_height"],
                        "consensus_state": round_before["consensus_state"],
                        "prepare_count": round_before["prepare_count"],
                        "commit_count": round_before["commit_count"],
                        "alice_balance": alice_before["account"]["balance"],
                    },
                    "after_quorum": {
                        "committed_heights": {
                            nid: cluster.services[nid].engine.committed_height
                            for nid in ("node1", "node2", "node3")
                        },
                        "block_hash": block_hash,
                        "block_hashes": sorted(
                            {
                                cluster.services[nid].engine.tip_hash
                                for nid in ("node1", "node2", "node3")
                            }
                        ),
                        "state_hashes": sorted(
                            {
                                cluster.storages[nid].load_snapshot().state_hash
                                for nid in ("node1", "node2", "node3")
                            }
                        ),
                        "alice_balance": alice_after["account"]["balance"],
                        "bob_balance": bob_after["account"]["balance"],
                        "certificate": verified_cert,
                        "certificate_signers": sorted(verified_cert["signatures"].keys()),
                        "metrics_reconciled": reconciled["reconciled"],
                        "raw_trace_count": len(capture.traces),
                        "raw_dispatch_count": len(capture.dispatches),
                    },
                }
            finally:
                await cluster.aclose()
    finally:
        detach()


async def _run_duplicate_and_forged_votes(seed: int) -> dict[str, Any]:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=2.0,
        prepare_timeout_s=0.25,
        commit_timeout_s=0.25,
        stalled_probe_interval_s=0.5,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=6,
    )
    with tempfile.TemporaryDirectory() as tmp:
        cluster, alice_priv, bob_addr, chain_id = _build_live_cluster(
            Path(tmp),
            chain_id=f"minivoting-w6-dup-{seed}",
            seed=seed,
            runtime=runtime,
            base_port=8611,
        )
        cluster.router.offline_nodes.add("node4")
        cluster.router.set_partition({"node1", "node2"}, {"node3"})
        cluster.start_all(only=("node1", "node2", "node3"))
        try:
            tx = _make_signed_tx(
                chain_id=chain_id,
                sender_private_key_hex=alice_priv,
                recipient=bob_addr,
                amount=30,
                nonce=1,
            )
            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node1"]),
                    base_url=cluster.cluster_cfg.get_node("node1").base_url,
                ) as c1,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                    base_url=cluster.cluster_cfg.get_node("node2").base_url,
                ) as c2,
            ):
                tx_resp = await c1.post("/transactions", json=tx)
                assert tx_resp.status_code == 202

                await _wait_until(
                    lambda: (
                        cluster.services["node1"].engine.state == ConsensusState.PREPARING
                        and cluster.services["node2"].engine.state == ConsensusState.PREPARING
                        and cluster.services["node1"].engine.prepare_votes is not None
                        and cluster.services["node1"].engine.prepare_votes.count == 2
                        and cluster.services["node2"].engine.prepare_votes is not None
                        and cluster.services["node2"].engine.prepare_votes.count == 2
                    ),
                    timeout_s=5.0,
                )

                active_prop = cluster.services["node1"].engine.active_proposal
                assert active_prop is not None
                block_hash = str(active_prop["block_hash"])
                ctx = cluster.services["node1"].context

                # 1. Forged signature vote from node3 -> 422 INVALID_SIGNATURE.
                real_n3_vote = make_signed_vote(
                    context=ctx,
                    height=1,
                    phase="PREPARE",
                    block_hash=block_hash,
                    sender_id="node3",
                    private_key_hex=cluster.validator_keys["node3"],
                )
                forged_vote = {
                    **real_n3_vote,
                    "signature": _flip_hex_byte(real_n3_vote["signature"]),
                }
                forged_resp = await c2.post("/peer/prepare", json=forged_vote)

                # 2. Unauthorized sender outside genesis -> 422.
                unauth_vote = {**real_n3_vote, "sender_id": "node5"}
                unauth_resp = await c2.post("/peer/prepare", json=unauth_vote)

                # 3. 100 duplicate copies of node1's PREPARE -> all 200 duplicate, count stays 2.
                n1_own_prepare = cluster.services["node1"].engine.own_prepare_vote
                assert n1_own_prepare is not None
                dup_ok = 0
                for _ in range(100):
                    resp = await c2.post("/peer/prepare", json=n1_own_prepare)
                    if resp.status_code == 200 and resp.json()["outcome"] == "duplicate":
                        dup_ok += 1
                prepare_count_after_dup = (
                    cluster.services["node2"].engine.prepare_votes.count
                    if cluster.services["node2"].engine.prepare_votes is not None
                    else -1
                )

                # 4. Byzantine follower (node4) equivocation in opposite orders (A->B vs B->A).
                vote_a = make_signed_vote(
                    context=ctx,
                    height=1,
                    phase="PREPARE",
                    block_hash=block_hash,
                    sender_id="node4",
                    private_key_hex=cluster.validator_keys["node4"],
                )
                alt_hash = ("b" if block_hash[0] != "b" else "c") + block_hash[1:]
                vote_b = make_signed_vote(
                    context=ctx,
                    height=1,
                    phase="PREPARE",
                    block_hash=alt_hash,
                    sender_id="node4",
                    private_key_hex=cluster.validator_keys["node4"],
                )
                r2_a = await c2.post("/peer/prepare", json=vote_a)
                r2_b = await c2.post("/peer/prepare", json=vote_b)
                r1_b = await c1.post("/peer/prepare", json=vote_b)
                r1_a = await c1.post("/peer/prepare", json=vote_a)
                assert r2_a.status_code == 200
                assert r1_b.status_code == 200

                # Heal partition between honest {node1, node2, node3}; node4 remains excluded.
                cluster.router.heal_partition()
                await _wait_until(
                    lambda: all(
                        cluster.services[n].engine.committed_height == 1
                        for n in ("node1", "node2", "node3")
                    ),
                    timeout_s=5.0,
                )
                for nid in ("node1", "node2", "node3"):
                    await cluster.services[nid].wait_idle(timeout_s=3.0)

                block_view = (await c1.get("/blocks/1")).json()
                eq_nodes = [
                    nid
                    for nid in ("node1", "node2")
                    if any(
                        row.sender_id == "node4"
                        for row in cluster.storages[nid].list_equivocations(height=1)
                    )
                ]
                return {
                    "forged_signature_status": forged_resp.status_code,
                    "forged_signature_code": forged_resp.json()["detail"]["code"],
                    "unauthorized_sender_status": unauth_resp.status_code,
                    "duplicate_requests_sent": 100,
                    "duplicate_responses_ok": dup_ok,
                    "prepare_count_after_100_duplicates": prepare_count_after_dup,
                    "equivocation_conflict_status": r2_b.status_code,
                    "equivocation_conflict_code": r2_b.json()["detail"]["code"],
                    "equivocation_reverse_order_status": r1_a.status_code,
                    "equivocation_persisted_nodes": eq_nodes,
                    "honest_commit_signers": sorted(block_view["certificate"]["signatures"].keys()),
                    "honest_committed_heights": {
                        nid: cluster.services[nid].engine.committed_height
                        for nid in ("node1", "node2", "node3")
                    },
                }
        finally:
            await cluster.aclose()


async def _run_leader_offline_stall(seed: int) -> dict[str, Any]:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=0.18,
        prepare_timeout_s=0.18,
        commit_timeout_s=0.18,
        stalled_probe_interval_s=0.4,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    capture, detach = _attach_log_capture("leader_offline_stall")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cluster, alice_priv, bob_addr, chain_id = _build_live_cluster(
                Path(tmp),
                chain_id=f"minivoting-w6-leader-offline-{seed}",
                seed=seed,
                runtime=runtime,
                base_port=8621,
            )
            cluster.router.offline_nodes.add("node1")
            cluster.start_all(only=("node2", "node3", "node4"))
            try:
                await _wait_until(
                    lambda: all(
                        cluster.services[n].engine.state == ConsensusState.LEADER_UNAVAILABLE
                        for n in ("node2", "node3", "node4")
                    ),
                    timeout_s=4.0,
                )

                # Non-leader cannot substitute as proposer -> 422 UNAUTHORIZED_VALIDATOR.
                snap = cluster.storages["node2"].load_snapshot()
                tx = _make_signed_tx(
                    chain_id=chain_id,
                    sender_private_key_hex=alice_priv,
                    recipient=bob_addr,
                    amount=15,
                    nonce=1,
                )
                bad_block = build_v1_block(
                    snap, [tx], cluster.services["node2"].context, timestamp_ms=1_765_000_000_000
                )
                bad_block["header"]["proposer_id"] = "node2"
                fake_prop = make_signed_proposal(
                    context=replace(cluster.services["node2"].context, leader_id="node2"),
                    block={
                        **bad_block,
                        "block_hash": sha256_hex(canonical_bytes(bad_block["header"])),
                    },
                    private_key_hex=cluster.validator_keys["node2"],
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node3"]),
                    base_url=cluster.cluster_cfg.get_node("node3").base_url,
                ) as c3:
                    bad_resp = await c3.post("/peer/propose", json=fake_prop)

                return {
                    "follower_states": {
                        nid: cluster.services[nid].engine.state.value
                        for nid in ("node2", "node3", "node4")
                    },
                    "unauthorized_proposal_status": bad_resp.status_code,
                    "unauthorized_proposal_code": bad_resp.json()["detail"]["code"],
                    "committed_heights": {
                        nid: cluster.services[nid].engine.committed_height for nid in NODE_IDS
                    },
                    "req_proposal_trace_count": sum(
                        1
                        for ev in capture.traces
                        if ev["direction"] == "OUT" and ev["kind"] == "REQ_PROPOSAL"
                    ),
                }
            finally:
                await cluster.aclose()
    finally:
        detach()


async def _run_leader_equivocation_split(seed: int) -> dict[str, Any]:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=2.0,
        prepare_timeout_s=0.12,
        commit_timeout_s=0.12,
        stalled_probe_interval_s=0.35,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    with tempfile.TemporaryDirectory() as tmp:
        cluster, alice_priv, bob_addr, chain_id = _build_live_cluster(
            Path(tmp),
            chain_id=f"minivoting-w6-leader-split-{seed}",
            seed=seed,
            runtime=runtime,
            base_port=8631,
        )
        cluster.router.set_partition({"node1", "node2"}, {"node3", "node4"})
        cluster.start_all()
        try:
            snap = cluster.storages["node1"].load_snapshot()
            ctx = cluster.services["node1"].context
            tx_a = _make_signed_tx(
                chain_id=chain_id,
                sender_private_key_hex=alice_priv,
                recipient=bob_addr,
                amount=10,
                nonce=1,
            )
            tx_b = _make_signed_tx(
                chain_id=chain_id,
                sender_private_key_hex=alice_priv,
                recipient=bob_addr,
                amount=20,
                nonce=1,
            )
            block_a = build_v1_block(snap, [tx_a], ctx, timestamp_ms=1_765_000_001_000)
            block_b = build_v1_block(snap, [tx_b], ctx, timestamp_ms=1_765_000_002_000)

            prop_a = cluster.services["node1"].propose_block(block_a)
            prop_b = make_signed_proposal(
                context=ctx,
                block=block_b,
                private_key_hex=cluster.validator_keys["node1"],
            )

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node2"]),
                    base_url=cluster.cluster_cfg.get_node("node2").base_url,
                ) as c2,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node3"]),
                    base_url=cluster.cluster_cfg.get_node("node3").base_url,
                ) as c3,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cluster.apps["node4"]),
                    base_url=cluster.cluster_cfg.get_node("node4").base_url,
                ) as c4,
            ):
                assert (await c3.post("/peer/propose", json=prop_b)).status_code == 200
                assert (await c4.post("/peer/propose", json=prop_b)).status_code == 200

                await _wait_until(
                    lambda: all(
                        cluster.services[n].engine.locked_block_hash is not None for n in NODE_IDS
                    ),
                    timeout_s=4.0,
                )

                cluster.router.heal_partition()
                conflict_2 = await c2.post("/peer/propose", json=prop_b)
                conflict_3 = await c3.post("/peer/propose", json=prop_a)

                await _wait_until(
                    lambda: all(
                        cluster.services[n].engine.state == ConsensusState.STALLED for n in NODE_IDS
                    ),
                    timeout_s=4.0,
                )

            for nid in NODE_IDS:
                await cluster.services[nid].wait_idle(timeout_s=2.0)

            locked_hashes = {
                nid: cluster.services[nid].engine.locked_block_hash for nid in NODE_IDS
            }
            eq_nodes = [
                nid
                for nid in ("node2", "node3")
                if 1 in cluster.services[nid].engine.get_proposal_equivocations()
            ]
            committed_heights = {
                nid: cluster.services[nid].engine.committed_height for nid in NODE_IDS
            }
            committed_hashes_h1 = {
                fin["proposal"]["block_hash"]
                for nid in NODE_IDS
                if (fin := cluster.storages[nid].get_finalized(1)) is not None
            }
            return {
                "conflict_status_codes": [conflict_2.status_code, conflict_3.status_code],
                "proposal_equivocation_nodes": eq_nodes,
                "locked_hashes": locked_hashes,
                "final_states": {nid: cluster.services[nid].engine.state.value for nid in NODE_IDS},
                "committed_heights": committed_heights,
                "fork_count": max(0, len(committed_hashes_h1) - 1),
                "unexpected_commits": sum(1 for h in committed_heights.values() if h > 0),
            }
        finally:
            await cluster.aclose()


async def _run_all(seed: int) -> dict[str, Any]:
    return {
        "seed": seed,
        "protocol_version": PROTOCOL_VERSION,
        "quorum": 3,
        "leader_id": "node1",
        "public_only": True,
        "scenarios": {
            "quorum_wait_then_commit": await _run_quorum_wait_then_commit(seed),
            "duplicate_and_forged_votes": await _run_duplicate_and_forged_votes(seed),
            "leader_offline_stall": await _run_leader_offline_stall(seed),
            "leader_equivocation_split": await _run_leader_equivocation_split(seed),
        },
    }


def run_w6_demo(*, seed: int = 6101) -> dict[str, Any]:
    """Execute all TV2-W6 quorum & fault demo scenarios and return verifiable evidence."""
    return asyncio.run(_run_all(seed))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run reproducible TV2-W6 consensus demo scenarios."
    )
    parser.add_argument("--seed", type=int, default=6101, help="Deterministic demo seed.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON output file path.")
    parser.add_argument("--quiet", action="store_true", help="Suppress human-readable summary.")
    args = parser.parse_args(argv)

    report = run_w6_demo(seed=args.seed)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if not args.quiet:
        q = report["scenarios"]["quorum_wait_then_commit"]
        d = report["scenarios"]["duplicate_and_forged_votes"]
        o = report["scenarios"]["leader_offline_stall"]
        s = report["scenarios"]["leader_equivocation_split"]
        print(
            f"[TV2-W6 Demo seed={report['seed']}] "
            f"quorum: {q['before_quorum']['prepare_count']}/3 pending "
            f"(h={q['before_quorum']['committed_height']}) -> "
            f"3/4 committed signers={q['after_quorum']['certificate_signers']} "
            f"reconciled={q['after_quorum']['metrics_reconciled']}"
        )
        print(
            f"[TV2-W6 Demo] duplicate=100->count={d['prepare_count_after_100_duplicates']} "
            f"forged={d['forged_signature_status']}({d['forged_signature_code']}) "
            f"equivocation={d['equivocation_conflict_status']}({d['equivocation_conflict_code']}) "
            f"honest_signers={d['honest_commit_signers']}"
        )
        print(
            f"[TV2-W6 Demo] leader_offline={o['follower_states']} "
            f"unauth_propose={o['unauthorized_proposal_status']}"
            f"({o['unauthorized_proposal_code']}) "
            f"heights={o['committed_heights']}"
        )
        print(
            f"[TV2-W6 Demo] leader_split={s['final_states']} "
            f"conflicts={s['conflict_status_codes']} "
            f"heights={s['committed_heights']} forks={s['fork_count']} "
            f"unexpected_commits={s['unexpected_commits']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
