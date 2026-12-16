"""TV2-W4 concurrency barrier race (T29) and deterministic seed/config reproducibility tests."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

from src.api.schemas import Proposal
from src.consensus import (
    ConsensusError,
    ConsensusRuntimeConfig,
    SqliteConsensusStorageAdapter,
    build_v1_block,
    make_signed_proposal,
    make_signed_vote,
)
from src.consensus._wire import NODE_IDS, canonical_bytes, public_key_from_private_hex, sha256_hex
from src.network.peer_ingress import PeerIngressError
from src.storage import NodeStorage
from tests.fault._harness import build_fault_cluster, build_genesis, make_signed_tx
from tests.simulation.transport import SimulationCluster, build_sample_block


def test_t29_ingress_barrier_race_conflicting_proposals_yields_single_lock_and_own_vote(
    tmp_path: Path,
) -> None:
    """T29: Concurrent handle_propose calls at a barrier keep strictly 1 lock and 1 own vote."""
    validator_keys = {nid: f"{idx + 101:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{221:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t29-ingress",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx_a = make_signed_tx(
        chain_id="minivoting-w4-t29-ingress",
        sender_private_key_hex=sender_priv,
        recipient="a" * 64,
        amount=10,
        nonce=1,
    )
    tx_b = make_signed_tx(
        chain_id="minivoting-w4-t29-ingress",
        sender_private_key_hex=sender_priv,
        recipient="b" * 64,
        amount=25,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2901)
        try:
            svc2 = cluster.services["node2"]
            svc2.start(asyncio.get_running_loop())

            emitted_votes: list[dict[str, Any]] = []
            emit_lock = threading.Lock()
            orig_broadcast = svc2.engine.transport.broadcast_vote

            def _record_broadcast(vote: dict[str, Any], *, is_retry: bool = False) -> None:
                with emit_lock:
                    emitted_votes.append(dict(vote))
                orig_broadcast(vote, is_retry=is_retry)

            svc2.engine.transport.broadcast_vote = _record_broadcast  # type: ignore[method-assign]

            snap0 = svc2.storage_adapter.load_snapshot()
            block_a = build_v1_block(snap0, [tx_a], svc2.context, timestamp_ms=9001)
            block_b = build_v1_block(snap0, [tx_b], svc2.context, timestamp_ms=9002)
            prop_a = Proposal.model_validate(
                make_signed_proposal(
                    context=svc2.context,
                    block=block_a,
                    private_key_hex=validator_keys["node1"],
                )
            )
            prop_b = Proposal.model_validate(
                make_signed_proposal(
                    context=svc2.context,
                    block=block_b,
                    private_key_hex=validator_keys["node1"],
                )
            )

            barrier = threading.Barrier(2)
            successes: list[str] = []
            conflicts: list[tuple[int, str]] = []
            unexpected: list[Exception] = []
            res_lock = threading.Lock()

            def _worker(prop: Proposal) -> None:
                barrier.wait(timeout=5.0)
                try:
                    resp = svc2.ingress.handle_propose(prop)
                    with res_lock:
                        if resp.receipt.outcome == "accepted":
                            successes.append(prop.block_hash)
                except PeerIngressError as exc:
                    with res_lock:
                        conflicts.append((exc.status_code, exc.code))
                except Exception as exc:  # pragma: no cover - surfaced by assertion
                    with res_lock:
                        unexpected.append(exc)

            t1 = threading.Thread(target=_worker, args=(prop_a,))
            t2 = threading.Thread(target=_worker, args=(prop_b,))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            assert unexpected == []
            assert len(successes) == 1
            assert conflicts == [(409, "PROPOSAL_CONFLICT")]
            winner_hash = successes[0]

            assert len(emitted_votes) == 1
            assert emitted_votes[0]["block_hash"] == winner_hash
            assert svc2.engine.locked_block_hash == winner_hash

            await cluster.aclose()

            # Reopen SQLite DB cleanly from disk and verify consistent lock & own PREPARE bytes.
            db_path = cluster.cluster_config.get_node("node2").db_path
            reopened_storage = NodeStorage(
                db_path, chain_id="minivoting-w4-t29-ingress", busy_timeout_ms=2000
            )
            rec = reopened_storage.load_recovery_state()
            assert rec.locked_block_hash == winner_hash
            assert rec.pending_proposal is not None
            assert rec.pending_proposal.block_hash == winner_hash
            assert rec.own_prepare_vote is not None
            assert rec.own_prepare_vote.block_hash == winner_hash
            assert canonical_bytes(rec.own_prepare_vote.model_dump()) == canonical_bytes(
                emitted_votes[0]
            )
            return
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t29_leader_propose_vs_ingress_barrier_race(tmp_path: Path) -> None:
    """T29: Leader propose_transactions vs handle_propose at a barrier never double-signs."""
    validator_keys = {nid: f"{idx + 111:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{222:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t29-leader",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx_a = make_signed_tx(
        chain_id="minivoting-w4-t29-leader",
        sender_private_key_hex=sender_priv,
        recipient="c" * 64,
        amount=12,
        nonce=1,
    )
    tx_b = make_signed_tx(
        chain_id="minivoting-w4-t29-leader",
        sender_private_key_hex=sender_priv,
        recipient="d" * 64,
        amount=24,
        nonce=1,
    )

    async def _run() -> None:
        cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2902)
        try:
            svc1 = cluster.services["node1"]
            svc1.start(asyncio.get_running_loop())

            snap0 = svc1.storage_adapter.load_snapshot()
            block_b = build_v1_block(snap0, [tx_b], svc1.context, timestamp_ms=9102)
            prop_b = Proposal.model_validate(
                make_signed_proposal(
                    context=svc1.context,
                    block=block_b,
                    private_key_hex=validator_keys["node1"],
                )
            )

            barrier = threading.Barrier(2)
            winners: list[str] = []
            conflicts: list[str] = []
            unexpected: list[Exception] = []
            lock = threading.Lock()

            def _leader_propose() -> None:
                barrier.wait(timeout=5.0)
                try:
                    persisted = svc1.propose_transactions([tx_a], timestamp_ms=9101)
                    with lock:
                        winners.append(persisted["block_hash"])
                except ConsensusError as exc:
                    with lock:
                        conflicts.append(exc.code)
                except Exception as exc:  # pragma: no cover
                    with lock:
                        unexpected.append(exc)

            def _peer_ingress() -> None:
                barrier.wait(timeout=5.0)
                try:
                    resp = svc1.ingress.handle_propose(prop_b)
                    with lock:
                        if resp.receipt.outcome == "accepted":
                            winners.append(prop_b.block_hash)
                except PeerIngressError as exc:
                    with lock:
                        conflicts.append(exc.code)
                except Exception as exc:  # pragma: no cover
                    with lock:
                        unexpected.append(exc)

            t1 = threading.Thread(target=_leader_propose)
            t2 = threading.Thread(target=_peer_ingress)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            assert unexpected == []
            assert len(winners) == 1
            assert conflicts == ["PROPOSAL_CONFLICT"]
            rec = cluster.storages["node1"].load_recovery_state()
            assert rec.locked_block_hash == winners[0]
            assert rec.own_prepare_vote is not None
            assert rec.own_prepare_vote.block_hash == winners[0]
        finally:
            await cluster.aclose()

    asyncio.run(_run())


def test_t29_storage_adapter_barrier_race_without_rlock_prevents_double_sign(
    tmp_path: Path,
) -> None:
    """T29: Independent SqliteConsensusStorageAdapter handles racing SQLite allow 1 winner."""
    validator_keys = {nid: f"{idx + 121:064x}" for idx, nid in enumerate(NODE_IDS)}
    sender_priv = f"{223:064x}"
    sender_addr = sha256_hex(bytes.fromhex(public_key_from_private_hex(sender_priv)))
    genesis = build_genesis(
        "minivoting-w4-t29-db",
        validator_keys,
        [{"address": sender_addr, "balance": 100, "nonce": 0}],
    )
    tx_a = make_signed_tx(
        chain_id="minivoting-w4-t29-db",
        sender_private_key_hex=sender_priv,
        recipient="e" * 64,
        amount=15,
        nonce=1,
    )
    tx_b = make_signed_tx(
        chain_id="minivoting-w4-t29-db",
        sender_private_key_hex=sender_priv,
        recipient="f" * 64,
        amount=30,
        nonce=1,
    )

    cluster = build_fault_cluster(tmp_path, genesis, validator_keys, seed=2903)
    try:
        db_path = cluster.cluster_config.get_node("node2").db_path
        ctx = cluster.services["node2"].context

        storage_1 = NodeStorage(db_path, chain_id=ctx.chain_id, busy_timeout_ms=2000)
        storage_2 = NodeStorage(db_path, chain_id=ctx.chain_id, busy_timeout_ms=2000)
        adapter_1 = SqliteConsensusStorageAdapter(storage_1, ctx)
        adapter_2 = SqliteConsensusStorageAdapter(storage_2, ctx)
        base_snap = adapter_1.load_snapshot()

        block_a = build_v1_block(base_snap, [tx_a], ctx, timestamp_ms=9201)
        block_b = build_v1_block(base_snap, [tx_b], ctx, timestamp_ms=9202)
        prop_a = make_signed_proposal(
            context=ctx, block=block_a, private_key_hex=validator_keys["node1"]
        )
        prop_b = make_signed_proposal(
            context=ctx, block=block_b, private_key_hex=validator_keys["node1"]
        )
        vote_a = make_signed_vote(
            context=ctx,
            height=1,
            phase="PREPARE",
            block_hash=block_a["block_hash"],
            sender_id="node2",
            private_key_hex=validator_keys["node2"],
        )
        vote_b = make_signed_vote(
            context=ctx,
            height=1,
            phase="PREPARE",
            block_hash=block_b["block_hash"],
            sender_id="node2",
            private_key_hex=validator_keys["node2"],
        )

        barrier = threading.Barrier(2)
        successes: list[str] = []
        conflicts: list[str] = []
        unexpected: list[Exception] = []
        res_lock = threading.Lock()

        def _race(
            adapter: SqliteConsensusStorageAdapter,
            prop: dict[str, Any],
            vote: dict[str, Any],
        ) -> None:
            barrier.wait(timeout=5.0)
            try:
                saved = adapter.persist_prepare(prop, vote, base_snap)
                with res_lock:
                    successes.append(saved["block_hash"])
            except ConsensusError as exc:
                with res_lock:
                    conflicts.append(exc.code)
            except Exception as exc:  # pragma: no cover
                with res_lock:
                    unexpected.append(exc)

        t1 = threading.Thread(target=_race, args=(adapter_1, prop_a, vote_a))
        t2 = threading.Thread(target=_race, args=(adapter_2, prop_b, vote_b))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert unexpected == []
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert conflicts[0] in {"PROPOSAL_CONFLICT", "VOTE_CONFLICT", "STORAGE_BUSY"}

        reopened = NodeStorage(db_path, chain_id=ctx.chain_id, busy_timeout_ms=2000)
        rec = reopened.load_recovery_state()
        assert rec.locked_block_hash == successes[0]
        assert rec.pending_proposal is not None
        assert rec.pending_proposal.block_hash == successes[0]
        assert rec.own_prepare_vote is not None
        assert rec.own_prepare_vote.block_hash == successes[0]
    finally:
        asyncio.run(cluster.aclose())


def test_w4_simulation_and_fault_seed_reproducibility() -> None:
    """Same seed + runtime config + fault schedule yields identical consensus traces/hashes."""
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=5.0,
        prepare_timeout_s=0.5,
        commit_timeout_s=0.5,
        stalled_probe_interval_s=2.0,
        stalled_probe_jitter_s=0.5,
        max_fast_retries=3,
    )

    def _execute_seeded_run(seed: int) -> dict[str, Any]:
        cluster = SimulationCluster(seed=seed, delay_range_s=(0.01, 0.2), runtime=runtime)
        dropped_once = False

        def _drop_first_node4_prepare(kind: str, src: str, _dst: str, payload: Any) -> bool:
            nonlocal dropped_once
            if not dropped_once and kind == "PREPARE" and src == "node4" and payload["height"] == 1:
                dropped_once = True
                return True
            return False

        cluster.drop_predicate = _drop_first_node4_prepare
        cluster.start_all()

        prev_hash = cluster.context.genesis_hash
        heights_summary: list[dict[str, Any]] = []
        for h in (1, 2):
            block = build_sample_block(
                chain_id=cluster.context.chain_id,
                height=h,
                prev_hash=prev_hash,
                nonce=h,
            )
            cluster.engines["node1"].propose_block(block)
            cluster.run_until(cluster.clock.monotonic_s() + 2.5)
            for nid in NODE_IDS:
                assert cluster.engines[nid].committed_height == h
                assert cluster.engines[nid].tip_hash == block["block_hash"]
            heights_summary.append(
                {
                    "height": h,
                    "block_hash": block["block_hash"],
                    "state_hash": block["header"]["state_hash"],
                }
            )
            prev_hash = block["block_hash"]

        return {
            "seed": seed,
            "genesis_hash": cluster.context.genesis_hash,
            "runtime": {
                "prepare_timeout_s": runtime.prepare_timeout_s,
                "commit_timeout_s": runtime.commit_timeout_s,
                "stalled_probe_interval_s": runtime.stalled_probe_interval_s,
                "stalled_probe_jitter_s": runtime.stalled_probe_jitter_s,
            },
            "delivered_count": dict(cluster.delivered_count),
            "retry_sent_count": dict(cluster.retry_sent_count),
            "heights": heights_summary,
            "tips": {nid: cluster.engines[nid].tip_hash for nid in NODE_IDS},
            "states": {nid: cluster.engines[nid].state.value for nid in NODE_IDS},
        }

    run_a = _execute_seeded_run(2026)
    run_b = _execute_seeded_run(2026)
    assert run_a == run_b
    assert len(run_a["heights"]) == 2
