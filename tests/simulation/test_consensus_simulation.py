"""Simulation tests covering TV2-W2 acceptance criteria (T08, T10, T12-T15, E4, T17)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from src.consensus import (
    ConsensusError,
    ConsensusRuntimeConfig,
    ConsensusState,
    EarlyVoteBuffer,
    VoteSet,
    make_signed_proposal,
    make_signed_vote,
)
from tests.simulation.transport import SimulationCluster, build_sample_block


def test_t08_bad_prev_hash_or_height_proposal_creates_no_prepare() -> None:
    cluster = SimulationCluster(seed=1)
    cluster.start_all()
    follower = cluster.engines["node2"]
    leader_key = cluster.private_keys["node1"]

    bad_prev_block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash="f" * 64,
    )
    bad_prev_proposal = make_signed_proposal(
        context=cluster.context, block=bad_prev_block, private_key_hex=leader_key
    )
    with pytest.raises(ConsensusError) as exc_info:
        follower.on_proposal(bad_prev_proposal, peer_id="node1")
    assert exc_info.value.code == "INVALID_BLOCK"
    assert follower.state == ConsensusState.WAIT_PROPOSAL
    assert cluster.storages["node2"].get_own_signed_vote(1, "PREPARE") is None
    assert cluster.storages["node2"].locks == {}

    # Envelope height ahead of target_height must also reject without PREPARE.
    future_block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=2,
        prev_hash=cluster.context.genesis_hash,
    )
    future_proposal = make_signed_proposal(
        context=cluster.context, block=future_block, private_key_hex=leader_key
    )
    with pytest.raises(ConsensusError) as exc_info:
        follower.on_proposal(future_proposal, peer_id="node1")
    assert exc_info.value.code == "HEIGHT_AHEAD"
    assert cluster.storages["node2"].get_own_signed_vote(1, "PREPARE") is None


def test_t10_two_prepares_do_not_commit_and_two_commits_do_not_decide() -> None:
    cluster = SimulationCluster(seed=2)
    cluster.start_all()
    # Keep node3 and node4 offline so only node1 and node2 participate.
    cluster.offline_nodes = {"node3", "node4"}
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )

    cluster.engines["node1"].propose_block(block)
    cluster.run_messages_only()

    # Only 2 PREPAREs (node1, node2): neither moves to COMMITTING nor commits.
    for nid in ("node1", "node2"):
        eng = cluster.engines[nid]
        assert eng.state == ConsensusState.PREPARING
        assert eng.prepare_votes is not None and eng.prepare_votes.count == 2
        assert eng.own_commit_vote is None
        assert eng.committed_height == 0

    # Bring node3 online to receive PROPOSE & PREPAREs, then hold COMMITs before 3rd COMMIT arrives.
    cluster.offline_nodes = {"node4"}
    cluster.hold_predicate = lambda ev: ev.kind == "COMMIT" and ev.src == "node3"
    cluster.drop_predicate = lambda kind, _src, dst, _payload: kind == "COMMIT" and dst == "node3"
    proposal = cluster.storages["node1"].get_proposal(1)
    assert proposal is not None
    cluster.engines["node3"].on_proposal(proposal, peer_id="node1")
    for src in ("node1", "node2"):
        v = cluster.storages[src].get_own_signed_vote(1, "PREPARE")
        assert v is not None
        cluster.engines["node3"].on_vote(v, expected_phase="PREPARE", peer_id=src)
    cluster.run_messages_only()

    # node1 and node2 now have 3 PREPAREs + only 2 COMMITs -> COMMITTING, NOT DECIDED!
    for nid in ("node1", "node2"):
        eng = cluster.engines[nid]
        assert eng.state == ConsensusState.COMMITTING
        assert eng.commit_votes is not None and eng.commit_votes.count == 2
        assert eng.committed_height == 0

    # Deliver node3's held 3rd COMMIT -> both finalize height 1 cleanly.
    cluster.release_held()
    cluster.run_messages_only()
    for nid in ("node1", "node2"):
        assert cluster.engines[nid].committed_height == 1
        assert cluster.engines[nid].tip_hash == block["block_hash"]


def test_t12_hundred_duplicate_votes_from_one_sender_count_once() -> None:
    cluster = SimulationCluster(seed=3)
    cluster.start_all()
    cluster.offline_nodes = {"node3", "node4"}

    # Amplify node2's PREPARE delivery 100 times over the simulation transport.
    cluster.duplicate_count_fn = (
        lambda kind, src, _dst, _payload: 100 if (kind == "PREPARE" and src == "node2") else 1
    )

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    cluster.engines["node1"].propose_block(block)
    cluster.run_messages_only()

    eng1 = cluster.engines["node1"]
    assert cluster.delivered_count["PREPARE"] >= 100
    assert eng1.prepare_votes is not None
    assert eng1.prepare_votes.count == 2  # node1 + node2 (counted once)
    assert not eng1.prepare_votes.has_quorum()
    assert eng1.state == ConsensusState.PREPARING
    assert eng1.committed_height == 0


def test_t13_and_t14_simulation_rejects_forged_and_wrong_context_votes() -> None:
    cluster = SimulationCluster(seed=4)
    cluster.start_all()
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    cluster.engines["node1"].propose_block(block)
    cluster.run_messages_only()

    # After normal round, height=1 is committed; verify height=2 rejects forged & mixed votes.
    assert cluster.engines["node2"].committed_height == 1

    eng2 = cluster.engines["node2"]
    block2 = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=2,
        prev_hash=block["block_hash"],
        nonce=2,
    )
    # Pause node3 and node4 so node2 stays at PREPARING on height 2.
    cluster.offline_nodes = {"node3", "node4"}
    cluster.engines["node1"].propose_block(block2)
    cluster.run_messages_only()
    assert eng2.state == ConsensusState.PREPARING
    assert eng2.prepare_votes is not None and eng2.prepare_votes.count == 2

    # T13: forged signature from node3 must not increase quorum.
    bad_sig_vote = make_signed_vote(
        context=cluster.context,
        height=2,
        phase="PREPARE",
        block_hash=block2["block_hash"],
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )
    bad_sig_vote["signature"] = "f" * 128
    with pytest.raises(ConsensusError) as exc:
        eng2.on_vote(bad_sig_vote, expected_phase="PREPARE", peer_id="node3")
    assert exc.value.code == "INVALID_SIGNATURE"
    assert eng2.prepare_votes.count == 2

    # T14: valid COMMIT-domain vote from node3 routed to PREPARE must fail.
    wrong_phase_vote = make_signed_vote(
        context=cluster.context,
        height=2,
        phase="COMMIT",
        block_hash=block2["block_hash"],
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )
    with pytest.raises(ConsensusError) as exc:
        eng2.on_vote(wrong_phase_vote, expected_phase="PREPARE", peer_id="node3")
    assert exc.value.code == "CONTEXT_MISMATCH"
    assert eng2.prepare_votes.count == 2


def test_t15_out_of_order_commits_before_proposal_and_prepare_never_commit_early() -> None:
    cluster = SimulationCluster(seed=5)
    cluster.start_all()
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    bhash = block["block_hash"]

    # Hold node1's PROPOSE and node1's PREPARE while node2 receives early COMMITs and PREPAREs.
    node2 = cluster.engines["node2"]
    for sender_id in ("node1", "node3", "node4"):
        early_commit = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="COMMIT",
            block_hash=bhash,
            sender_id=sender_id,
            private_key_hex=cluster.private_keys[sender_id],
        )
        res = node2.on_vote(early_commit, expected_phase="COMMIT", peer_id=sender_id)
        assert res.outcome == "buffered"
        assert res.status_code == 202

    # Even with 3 early COMMITs, node2 must NOT commit or sign COMMIT without PROPOSE + PREPARE!
    assert node2.state == ConsensusState.WAIT_PROPOSAL
    assert node2.committed_height == 0
    assert cluster.storages["node2"].get_own_signed_vote(1, "COMMIT") is None
    assert len(node2.early_buffer) == 3

    # Also deliver early PREPAREs from node3 and node4 before PROPOSE arrives.
    for sender_id in ("node3", "node4"):
        early_prepare = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=bhash,
            sender_id=sender_id,
            private_key_hex=cluster.private_keys[sender_id],
        )
        res = node2.on_vote(early_prepare, expected_phase="PREPARE", peer_id=sender_id)
        assert res.outcome == "buffered"

    assert len(node2.early_buffer) == 5
    assert node2.committed_height == 0

    # Now leader proposes -> node2 validates, persists own PREPARE, flushes PREPAREs -> achieves
    # PreparedCertificate -> persists own COMMIT -> flushes early COMMITs -> reaches DECIDED!
    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    node2.on_proposal(proposal, peer_id="node1")
    assert node2.committed_height == 1
    assert node2.tip_hash == bhash
    assert len(node2.early_buffer) == 0
    assert cluster.storages["node2"].get_own_signed_vote(1, "PREPARE") is not None
    assert cluster.storages["node2"].get_own_signed_vote(1, "COMMIT") is not None


def test_t15_and_t30_early_vote_buffer_is_bounded_and_deduplicated() -> None:
    buf = EarlyVoteBuffer(max_total=50, max_hashes_per_sender_phase=2)
    base_vote = {
        "protocol_version": 1,
        "chain_id": "minivoting-sim-1",
        "height": 1,
        "view": 0,
        "phase": "PREPARE",
        "block_hash": "a" * 64,
        "sender_id": "node2",
        "signature": "1" * 128,
    }
    assert buf.add(base_vote) == "buffered"
    # Same vote repeated 100 times stays deduplicated.
    for _ in range(100):
        assert buf.add(base_vote) == "duplicate"
    assert len(buf) == 1

    # Second hash from same (sender, phase) is allowed (equivocation evidence).
    second_hash = copy.deepcopy(base_vote)
    second_hash["block_hash"] = "b" * 64
    assert buf.add(second_hash) == "buffered"

    # Third hash from same (sender, phase) hits per-sender cap (429 EARLY_BUFFER_FULL).
    third_hash = copy.deepcopy(base_vote)
    third_hash["block_hash"] = "c" * 64
    with pytest.raises(ConsensusError) as exc:
        buf.add(third_hash)
    assert exc.value.code == "EARLY_BUFFER_FULL"
    assert exc.value.status_code == 429

    # Total capacity cap at 50 entries.
    small_buf = EarlyVoteBuffer(max_total=3, max_hashes_per_sender_phase=2)
    for i, nid in enumerate(("node1", "node2", "node3")):
        v = dict(base_vote, sender_id=nid, block_hash=f"{i}" * 64)
        assert small_buf.add(v) == "buffered"
    with pytest.raises(ConsensusError) as exc:
        small_buf.add(dict(base_vote, sender_id="node4", block_hash="9" * 64))
    assert exc.value.code == "EARLY_BUFFER_FULL"


def test_simulation_random_delays_reach_identical_ledger_across_3_heights() -> None:
    cluster = SimulationCluster(seed=123, delay_range_s=(0.01, 0.25))
    cluster.start_all()

    prev_hash = cluster.context.genesis_hash
    for h in (1, 2, 3):
        block = build_sample_block(chain_id=cluster.context.chain_id, height=h, prev_hash=prev_hash)
        cluster.engines["node1"].propose_block(block)
        cluster.run_until(cluster.clock.monotonic_s() + 1.5)
        for nid in ("node1", "node2", "node3", "node4"):
            assert cluster.engines[nid].committed_height == h
            assert cluster.engines[nid].tip_hash == block["block_hash"]
        prev_hash = block["block_hash"]


def test_partition_2_2_stalls_then_slow_probe_recovers_after_heal() -> None:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=5.0,
        prepare_timeout_s=1.0,
        commit_timeout_s=1.0,
        stalled_probe_interval_s=3.0,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    cluster = SimulationCluster(seed=77, delay_range_s=(0.01, 0.02), runtime=runtime)
    cluster.start_all()

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    # All 4 receive PROPOSE, then partition 2-2 before PREPARE votes cross the cut.
    cluster.hold_predicate = lambda ev: ev.kind == "PREPARE"
    cluster.engines["node1"].propose_block(block)
    cluster.run_messages_only()  # PROPOSE delivered to all 4; PREPAREs held.
    cluster.hold_predicate = None
    cluster.set_partition({"node1", "node2"}, {"node3", "node4"})
    cluster.release_held()

    # Run past fast retries into STALLED (2 * 1.0s + margin).
    cluster.run_until(5.0)
    for nid in ("node1", "node2", "node3", "node4"):
        assert cluster.engines[nid].state == ConsensusState.STALLED
        assert cluster.engines[nid].committed_height == 0

    # Heal partition -> STALLED slow probe dual-retransmits PREPARE + COMMIT and finishes height 1.
    cluster.heal_partition()
    cluster.run_until(13.0)
    assert cluster.retry_sent_count["PREPARE"] > 0
    for nid in ("node1", "node2", "node3", "node4"):
        assert cluster.engines[nid].committed_height == 1
        assert cluster.engines[nid].tip_hash == block["block_hash"]


def test_equivocation_detection_is_order_independent() -> None:
    cluster = SimulationCluster(seed=9)
    hash_a = "a" * 64
    hash_b = "b" * 64
    vote_a = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="PREPARE",
        block_hash=hash_a,
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )
    vote_b = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="PREPARE",
        block_hash=hash_b,
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )

    for order in ((vote_a, vote_b), (vote_b, vote_a)):
        vset = VoteSet(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            expected_block_hash=hash_a,
        )
        first = vset.add_vote(order[0])
        second = vset.add_vote(order[1])
        assert first.outcome in ("valid", "other_hash")
        assert second.outcome == "equivocation"
        assert second.is_new_equivocation is True
        assert second.evidence is not None
        assert {second.evidence.vote_a["block_hash"], second.evidence.vote_b["block_hash"]} == {
            hash_a,
            hash_b,
        }
        assert "node3" not in vset.quorum_votes
        assert vset.count == 0


def test_early_buffer_equivocation_does_not_abort_proposal_or_drop_honest_votes() -> None:
    cluster = SimulationCluster(seed=11)
    cluster.start_all()
    node2 = cluster.engines["node2"]
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    bhash = block["block_hash"]
    alt_hash = "e" * 64

    # Byzantine node4 sends two conflicting early PREPAREs into node2's early_buffer,
    # followed by honest PREPAREs from node1 and node3 before PROPOSE arrives.
    for vote_hash in (bhash, alt_hash):
        bad_vote = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=vote_hash,
            sender_id="node4",
            private_key_hex=cluster.private_keys["node4"],
        )
        assert node2.on_vote(bad_vote, expected_phase="PREPARE", peer_id="node4").outcome == (
            "buffered"
        )

    for honest_id in ("node1", "node3"):
        honest_vote = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=bhash,
            sender_id=honest_id,
            private_key_hex=cluster.private_keys[honest_id],
        )
        assert node2.on_vote(honest_vote, expected_phase="PREPARE", peer_id=honest_id).outcome == (
            "buffered"
        )

    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    res = node2.on_proposal(proposal, peer_id="node1")
    assert res.outcome == "accepted"
    assert res.status_code == 200
    assert (1, 0, "PREPARE", "node4") in cluster.storages["node2"].equivocations
    assert node2.state == ConsensusState.COMMITTING
    assert node2.prepare_votes is not None
    assert node2.prepare_votes.voter_ids() == ["node1", "node2", "node3"]


def test_three_phase_and_recovery_pass_execution_result_and_base_snapshot() -> None:
    from dataclasses import dataclass

    from src.consensus.engine import ConsensusEngine
    from src.consensus.memory_storage import InMemoryConsensusStorage
    from src.consensus.types import LedgerSnapshotView

    @dataclass(frozen=True)
    class FakeExecResult:
        state_hash: str
        tx_ids: tuple[str, ...]

    @dataclass(frozen=True)
    class FakeApplyResult:
        status: str

    recorded_applies: list[tuple[LedgerSnapshotView, object]] = []

    class RecordingStorage(InMemoryConsensusStorage):
        def apply_committed_block(self, finalized, base, execution_result=None):
            recorded_applies.append((base, execution_result))
            status = super().apply_committed_block(finalized, base, execution_result)
            return FakeApplyResult(status=status)

    cluster = SimulationCluster(seed=12)
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    expected_state_hash = block["header"]["state_hash"]
    expected_tx_id = block["transactions"][0]["tx_id"]

    rec_storage = RecordingStorage(cluster.context)
    eng = ConsensusEngine(
        node_id="node2",
        private_key_hex=cluster.private_keys["node2"],
        context=cluster.context,
        storage=rec_storage,
        transport=cluster.transports["node2"],
        clock=cluster.clock,
        block_validator=lambda b, _snap, _ctx: FakeExecResult(
            state_hash=b["header"]["state_hash"],
            tx_ids=tuple(tx["tx_id"] for tx in b["transactions"]),
        ),
    )
    eng.start()

    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    eng.on_proposal(proposal, peer_id="node1")
    for nid in ("node1", "node3"):
        eng.on_vote(
            make_signed_vote(
                context=cluster.context,
                height=1,
                phase="PREPARE",
                block_hash=block["block_hash"],
                sender_id=nid,
                private_key_hex=cluster.private_keys[nid],
            ),
            expected_phase="PREPARE",
            peer_id=nid,
        )
    for nid in ("node1", "node3"):
        eng.on_vote(
            make_signed_vote(
                context=cluster.context,
                height=1,
                phase="COMMIT",
                block_hash=block["block_hash"],
                sender_id=nid,
                private_key_hex=cluster.private_keys[nid],
            ),
            expected_phase="COMMIT",
            peer_id=nid,
        )

    assert eng.committed_height == 1
    assert len(recorded_applies) == 1
    base_snap, exec_res = recorded_applies[0]
    assert base_snap.committed_height == 0
    assert exec_res == FakeExecResult(state_hash=expected_state_hash, tx_ids=(expected_tx_id,))

    # Also verify post-restart recovery re-computes execution_result before apply_committed_block.
    block2 = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=2,
        prev_hash=block["block_hash"],
        nonce=2,
    )
    proposal2 = make_signed_proposal(
        context=cluster.context, block=block2, private_key_hex=cluster.private_keys["node1"]
    )
    own_prep2 = make_signed_vote(
        context=cluster.context,
        height=2,
        phase="PREPARE",
        block_hash=block2["block_hash"],
        sender_id="node2",
        private_key_hex=cluster.private_keys["node2"],
    )
    snap1 = rec_storage.load_snapshot()
    rec_storage.persist_prepare(proposal2, own_prep2, snap1)

    eng_restarted = ConsensusEngine(
        node_id="node2",
        private_key_hex=cluster.private_keys["node2"],
        context=cluster.context,
        storage=rec_storage,
        transport=cluster.transports["node2"],
        clock=cluster.clock,
        block_validator=lambda b, _snap, _ctx: FakeExecResult(
            state_hash=b["header"]["state_hash"],
            tx_ids=tuple(tx["tx_id"] for tx in b["transactions"]),
        ),
    )
    eng_restarted.start()
    for nid in ("node1", "node3"):
        eng_restarted.on_vote(
            make_signed_vote(
                context=cluster.context,
                height=2,
                phase="PREPARE",
                block_hash=block2["block_hash"],
                sender_id=nid,
                private_key_hex=cluster.private_keys[nid],
            ),
            expected_phase="PREPARE",
            peer_id=nid,
        )
    for nid in ("node1", "node3"):
        eng_restarted.on_vote(
            make_signed_vote(
                context=cluster.context,
                height=2,
                phase="COMMIT",
                block_hash=block2["block_hash"],
                sender_id=nid,
                private_key_hex=cluster.private_keys[nid],
            ),
            expected_phase="COMMIT",
            peer_id=nid,
        )
    assert eng_restarted.committed_height == 2
    assert len(recorded_applies) == 2
    assert recorded_applies[1][0].committed_height == 1
    assert recorded_applies[1][1] == FakeExecResult(
        state_hash=block2["header"]["state_hash"],
        tx_ids=(block2["transactions"][0]["tx_id"],),
    )


def test_storage_busy_and_stale_snapshot_rollback_state_cleanly() -> None:
    from src.consensus.engine import ConsensusEngine, validate_structural_block
    from src.consensus.memory_storage import InMemoryConsensusStorage

    class FlakyStorage(InMemoryConsensusStorage):
        def __init__(self, context):
            super().__init__(context)
            self.fail_prepare_once = True
            self.fail_commit_once = True
            self.stale_apply_once = True

        def persist_prepare(self, proposal, own_vote, base):
            if self.fail_prepare_once:
                self.fail_prepare_once = False
                raise ConsensusError("STORAGE_BUSY", "db locked", status_code=503)
            return super().persist_prepare(proposal, own_vote, base)

        def persist_commit(self, prepared, own_vote, base):
            if self.fail_commit_once:
                self.fail_commit_once = False
                raise ConsensusError("STORAGE_BUSY", "db locked", status_code=503)
            return super().persist_commit(prepared, own_vote, base)

        def apply_committed_block(self, finalized, base, execution_result=None):
            if self.stale_apply_once:
                self.stale_apply_once = False
                return "STALE_SNAPSHOT"
            return super().apply_committed_block(finalized, base, execution_result)

    cluster = SimulationCluster(seed=13)
    flaky = FlakyStorage(cluster.context)
    eng = ConsensusEngine(
        node_id="node2",
        private_key_hex=cluster.private_keys["node2"],
        context=cluster.context,
        storage=flaky,
        transport=cluster.transports["node2"],
        clock=cluster.clock,
        block_validator=validate_structural_block,
    )
    eng.start()

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )

    # 1. persist_prepare STORAGE_BUSY rolls back state from VALIDATING_PROPOSAL to WAIT_PROPOSAL.
    with pytest.raises(ConsensusError) as exc:
        eng.on_proposal(proposal, peer_id="node1")
    assert exc.value.code == "STORAGE_BUSY"
    assert eng.state == ConsensusState.WAIT_PROPOSAL

    # Retry succeeds and enters PREPARING.
    assert eng.on_proposal(proposal, peer_id="node1").outcome == "accepted"
    assert eng.state == ConsensusState.PREPARING

    # 2. persist_commit STORAGE_BUSY keeps state in PREPARING (not stuck in PREPARED).
    eng.on_vote(
        make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=block["block_hash"],
            sender_id="node1",
            private_key_hex=cluster.private_keys["node1"],
        ),
        expected_phase="PREPARE",
        peer_id="node1",
    )
    with pytest.raises(ConsensusError) as exc:
        eng.on_vote(
            make_signed_vote(
                context=cluster.context,
                height=1,
                phase="PREPARE",
                block_hash=block["block_hash"],
                sender_id="node3",
                private_key_hex=cluster.private_keys["node3"],
            ),
            expected_phase="PREPARE",
            peer_id="node3",
        )
    assert exc.value.code == "STORAGE_BUSY"
    assert eng.state == ConsensusState.PREPARING

    # 4th PREPARE retries _advance_to_commit_phase and enters COMMITTING.
    eng.on_vote(
        make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=block["block_hash"],
            sender_id="node4",
            private_key_hex=cluster.private_keys["node4"],
        ),
        expected_phase="PREPARE",
        peer_id="node4",
    )
    assert eng.state == ConsensusState.COMMITTING

    # 3. apply_committed_block returning STALE_SNAPSHOT keeps state COMMITTING (not DECIDED).
    eng.on_vote(
        make_signed_vote(
            context=cluster.context,
            height=1,
            phase="COMMIT",
            block_hash=block["block_hash"],
            sender_id="node1",
            private_key_hex=cluster.private_keys["node1"],
        ),
        expected_phase="COMMIT",
        peer_id="node1",
    )
    with pytest.raises(ConsensusError) as exc:
        eng.on_vote(
            make_signed_vote(
                context=cluster.context,
                height=1,
                phase="COMMIT",
                block_hash=block["block_hash"],
                sender_id="node3",
                private_key_hex=cluster.private_keys["node3"],
            ),
            expected_phase="COMMIT",
            peer_id="node3",
        )
    assert exc.value.code == "CONTEXT_MISMATCH"
    assert eng.state == ConsensusState.COMMITTING

    # Retry with 4th COMMIT finalizes height 1 cleanly.
    res = eng.on_vote(
        make_signed_vote(
            context=cluster.context,
            height=1,
            phase="COMMIT",
            block_hash=block["block_hash"],
            sender_id="node4",
            private_key_hex=cluster.private_keys["node4"],
        ),
        expected_phase="COMMIT",
        peer_id="node4",
    )
    assert res.outcome == "applied"
    assert eng.committed_height == 1
    assert eng.state == ConsensusState.WAIT_PROPOSAL


def test_leader_crash_after_persist_leader_proposal_recovers_and_commits() -> None:
    cluster = SimulationCluster(seed=14)
    cluster.start_all()
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    snap = cluster.storages["node1"].load_snapshot()
    # Simulate leader persisting its proposal then crashing BEFORE persist_prepare.
    cluster.storages["node1"].persist_leader_proposal(proposal, snap)
    assert cluster.storages["node1"].get_own_signed_vote(1, "PREPARE") is None

    # Restart leader: it must broadcast the saved proposal, run on_proposal, lock + PREPARE,
    # and drive all 4 nodes to commit height 1.
    cluster.engines["node1"].start()
    assert cluster.retry_sent_count["PROPOSE"] == 1
    assert cluster.storages["node1"].get_own_signed_vote(1, "PREPARE") is not None
    assert cluster.storages["node1"].locks[1] == block["block_hash"]

    cluster.run_messages_only()
    for nid in ("node1", "node2", "node3", "node4"):
        assert cluster.engines[nid].committed_height == 1
        assert cluster.engines[nid].tip_hash == block["block_hash"]


def test_three_validators_recover_from_storage_busy_and_stale_snapshot_via_duplicate_votes() -> (
    None
):
    """Strictly 3 validators: duplicate vote retries recover from transient storage errors."""
    from src.consensus.engine import ConsensusEngine, validate_structural_block
    from src.consensus.memory_storage import InMemoryConsensusStorage

    class TransientStorage(InMemoryConsensusStorage):
        def __init__(self, context):
            super().__init__(context)
            self.fail_commit_once = True
            self.stale_apply_once = True

        def persist_commit(self, prepared, own_vote, base):
            if self.fail_commit_once:
                self.fail_commit_once = False
                raise ConsensusError("STORAGE_BUSY", "db locked", status_code=503)
            return super().persist_commit(prepared, own_vote, base)

        def apply_committed_block(self, finalized, base, execution_result=None):
            if self.stale_apply_once:
                self.stale_apply_once = False
                return "STALE_SNAPSHOT"
            return super().apply_committed_block(finalized, base, execution_result)

    cluster = SimulationCluster(seed=15)
    storage = TransientStorage(cluster.context)
    eng = ConsensusEngine(
        node_id="node2",
        private_key_hex=cluster.private_keys["node2"],
        context=cluster.context,
        storage=storage,
        transport=cluster.transports["node2"],
        clock=cluster.clock,
        block_validator=validate_structural_block,
    )
    eng.start()

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    eng.on_proposal(proposal, peer_id="node1")

    prep1 = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="PREPARE",
        block_hash=block["block_hash"],
        sender_id="node1",
        private_key_hex=cluster.private_keys["node1"],
    )
    prep3 = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="PREPARE",
        block_hash=block["block_hash"],
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )
    eng.on_vote(prep1, expected_phase="PREPARE", peer_id="node1")

    # 3rd PREPARE hits STORAGE_BUSY during persist_commit; node4 never votes.
    with pytest.raises(ConsensusError) as exc:
        eng.on_vote(prep3, expected_phase="PREPARE", peer_id="node3")
    assert exc.value.code == "STORAGE_BUSY"
    assert eng.state == ConsensusState.PREPARING
    assert eng.own_commit_vote is None

    # node3 re-sends the SAME PREPARE vote (duplicate): engine must retry persist_commit!
    retry_prep_res = eng.on_vote(prep3, expected_phase="PREPARE", peer_id="node3")
    assert retry_prep_res.outcome == "duplicate"
    assert eng.state == ConsensusState.COMMITTING
    assert eng.own_commit_vote is not None

    commit1 = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="COMMIT",
        block_hash=block["block_hash"],
        sender_id="node1",
        private_key_hex=cluster.private_keys["node1"],
    )
    commit3 = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="COMMIT",
        block_hash=block["block_hash"],
        sender_id="node3",
        private_key_hex=cluster.private_keys["node3"],
    )
    eng.on_vote(commit1, expected_phase="COMMIT", peer_id="node1")

    # 3rd COMMIT hits STALE_SNAPSHOT during apply_committed_block; node4 never votes.
    with pytest.raises(ConsensusError) as exc:
        eng.on_vote(commit3, expected_phase="COMMIT", peer_id="node3")
    assert exc.value.code == "CONTEXT_MISMATCH"
    assert eng.state == ConsensusState.COMMITTING
    assert eng.committed_height == 0

    # node3 re-sends the SAME COMMIT vote (duplicate): engine must retry apply and finalize!
    retry_commit_res = eng.on_vote(commit3, expected_phase="COMMIT", peer_id="node3")
    assert retry_commit_res.outcome == "applied"
    assert eng.committed_height == 1
    assert eng.tip_hash == block["block_hash"]
    assert eng.state == ConsensusState.WAIT_PROPOSAL


def test_three_validators_recover_from_transient_storage_failure_via_timer() -> None:
    """Strictly 3 validators (node4 absent): local timer tick retries pending quorum persistence."""
    from src.consensus.engine import ConsensusEngine, validate_structural_block
    from src.consensus.memory_storage import InMemoryConsensusStorage
    from src.consensus.types import TimerToken

    class TransientStorage(InMemoryConsensusStorage):
        def __init__(self, context):
            super().__init__(context)
            self.fail_commit_once = True
            self.stale_apply_once = True

        def persist_commit(self, prepared, own_vote, base):
            if self.fail_commit_once:
                self.fail_commit_once = False
                raise ConsensusError("STORAGE_BUSY", "db locked", status_code=503)
            return super().persist_commit(prepared, own_vote, base)

        def apply_committed_block(self, finalized, base, execution_result=None):
            if self.stale_apply_once:
                self.stale_apply_once = False
                return "STALE_SNAPSHOT"
            return super().apply_committed_block(finalized, base, execution_result)

    cluster = SimulationCluster(seed=16)
    storage = TransientStorage(cluster.context)
    eng = ConsensusEngine(
        node_id="node2",
        private_key_hex=cluster.private_keys["node2"],
        context=cluster.context,
        storage=storage,
        transport=cluster.transports["node2"],
        clock=cluster.clock,
        block_validator=validate_structural_block,
    )
    eng.start()

    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    eng.on_proposal(proposal, peer_id="node1")
    for sender_id in ("node1", "node3"):
        vote = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=block["block_hash"],
            sender_id=sender_id,
            private_key_hex=cluster.private_keys[sender_id],
        )
        if sender_id == "node3":
            with pytest.raises(ConsensusError):
                eng.on_vote(vote, expected_phase="PREPARE", peer_id=sender_id)
        else:
            eng.on_vote(vote, expected_phase="PREPARE", peer_id=sender_id)

    assert eng.state == ConsensusState.PREPARING
    eng.on_timer(TimerToken(height=1, view=0, kind="PREPARE", phase="PREPARE", attempt=0))
    assert eng.state == ConsensusState.COMMITTING
    assert eng.own_commit_vote is not None

    for sender_id in ("node1", "node3"):
        vote = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="COMMIT",
            block_hash=block["block_hash"],
            sender_id=sender_id,
            private_key_hex=cluster.private_keys[sender_id],
        )
        if sender_id == "node3":
            with pytest.raises(ConsensusError):
                eng.on_vote(vote, expected_phase="COMMIT", peer_id=sender_id)
        else:
            eng.on_vote(vote, expected_phase="COMMIT", peer_id=sender_id)

    assert eng.committed_height == 0
    eng.on_timer(TimerToken(height=1, view=0, kind="COMMIT", phase="COMMIT", attempt=0))
    assert eng.committed_height == 1
    assert eng.tip_hash == block["block_hash"]


def test_t16_leader_equivocation_records_evidence_and_preserves_lock() -> None:
    cluster = SimulationCluster(seed=160)
    cluster.start_all()
    leader_key = cluster.private_keys["node1"]

    block_a = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=1,
        timestamp_ms=1_763_784_000_001,
    )
    block_b = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=2,
        timestamp_ms=1_763_784_000_002,
    )
    proposal_a = make_signed_proposal(
        context=cluster.context, block=block_a, private_key_hex=leader_key
    )
    proposal_b = make_signed_proposal(
        context=cluster.context, block=block_b, private_key_hex=leader_key
    )

    # Order A -> B on node2; reverse order B -> A on node3.
    node2 = cluster.engines["node2"]
    node3 = cluster.engines["node3"]
    assert node2.on_proposal(proposal_a, peer_id="node1").outcome == "accepted"
    with pytest.raises(ConsensusError) as exc2:
        node2.on_proposal(proposal_b, peer_id="node1")
    assert exc2.value.code == "PROPOSAL_CONFLICT"
    assert node2.locked_block_hash == block_a["block_hash"]

    assert node3.on_proposal(proposal_b, peer_id="node1").outcome == "accepted"
    with pytest.raises(ConsensusError) as exc3:
        node3.on_proposal(proposal_a, peer_id="node1")
    assert exc3.value.code == "PROPOSAL_CONFLICT"
    assert node3.locked_block_hash == block_b["block_hash"]

    ev2 = node2.get_proposal_equivocations()
    ev3 = node3.get_proposal_equivocations()
    assert 1 in ev2 and 1 in ev3
    assert ev2[1] == ev3[1]
    assert {ev2[1].proposal_a["block_hash"], ev2[1].proposal_b["block_hash"]} == {
        block_a["block_hash"],
        block_b["block_hash"],
    }
    assert ev2[1].leader_id == "node1"

    # Honest leader propose_block guard rejects conflicting proposal before signing/broadcasting.
    node1 = cluster.engines["node1"]
    node1.propose_block(block_a)
    queue_before = len(cluster._queue)
    with pytest.raises(ConsensusError) as exc1:
        node1.propose_block(block_b)
    assert exc1.value.code == "PROPOSAL_CONFLICT"
    assert node1.locked_block_hash == block_a["block_hash"]
    assert len(cluster._queue) == queue_before
    assert cluster.storages["node1"].leader_proposals[1]["block_hash"] == block_a["block_hash"]


def test_t22_crash_after_persist_commit_before_send_recovers_and_commits() -> None:
    from src.consensus import build_certificate
    from src.consensus.engine import ConsensusEngine, validate_structural_block

    cluster = SimulationCluster(seed=220)
    storage2 = cluster.storages["node2"]
    snap0 = storage2.load_snapshot()
    block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    proposal = make_signed_proposal(
        context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
    )
    prep_votes = [
        make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=block["block_hash"],
            sender_id=nid,
            private_key_hex=cluster.private_keys[nid],
        )
        for nid in ("node1", "node2", "node3")
    ]
    prepared_cert = build_certificate(
        prep_votes,
        cluster.context,
        height=1,
        phase="PREPARE",
        block_hash=block["block_hash"],
    )
    own_commit = make_signed_vote(
        context=cluster.context,
        height=1,
        phase="COMMIT",
        block_hash=block["block_hash"],
        sender_id="node2",
        private_key_hex=cluster.private_keys["node2"],
    )

    storage2.persist_prepare(proposal, prep_votes[1], snap0)
    storage2.persist_commit(prepared_cert, own_commit, snap0)

    restarted = ConsensusEngine(
        node_id="node2",
        private_key_hex=cluster.private_keys["node2"],
        context=cluster.context,
        storage=storage2,
        transport=cluster.transports["node2"],
        clock=cluster.clock,
        block_validator=validate_structural_block,
    )
    restarted.start()

    assert restarted.state == ConsensusState.COMMITTING
    assert restarted.locked_block_hash == block["block_hash"]
    assert cluster.retry_sent_count["COMMIT"] == 1
    assert any(
        ev.kind == "COMMIT" and ev.payload["signature"] == own_commit["signature"]
        for ev in cluster._queue
    )

    alt_block = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=99,
    )
    alt_proposal = make_signed_proposal(
        context=cluster.context, block=alt_block, private_key_hex=cluster.private_keys["node1"]
    )
    with pytest.raises(ConsensusError) as exc_info:
        restarted.on_proposal(alt_proposal, peer_id="node1")
    assert exc_info.value.code == "PROPOSAL_CONFLICT"

    for nid in ("node1", "node3"):
        vote = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="COMMIT",
            block_hash=block["block_hash"],
            sender_id=nid,
            private_key_hex=cluster.private_keys[nid],
        )
        restarted.on_vote(vote, expected_phase="COMMIT", peer_id=nid)

    assert restarted.committed_height == 1
    assert restarted.tip_hash == block["block_hash"]


def test_t22_corrupted_recovery_vote_or_lock_halts_without_broadcasting() -> None:
    from src.consensus.engine import ConsensusEngine, validate_structural_block

    for corrupt_mode in ("signature", "lock_hash", "orphaned_follower_pending"):
        cluster = SimulationCluster(seed=221)
        storage2 = cluster.storages["node2"]
        snap0 = storage2.load_snapshot()
        block = build_sample_block(
            chain_id=cluster.context.chain_id,
            height=1,
            prev_hash=cluster.context.genesis_hash,
        )
        proposal = make_signed_proposal(
            context=cluster.context, block=block, private_key_hex=cluster.private_keys["node1"]
        )
        own_prepare = make_signed_vote(
            context=cluster.context,
            height=1,
            phase="PREPARE",
            block_hash=block["block_hash"],
            sender_id="node2",
            private_key_hex=cluster.private_keys["node2"],
        )
        if corrupt_mode == "orphaned_follower_pending":
            storage2.pending_proposals[1] = copy.deepcopy(proposal)
        else:
            storage2.persist_prepare(proposal, own_prepare, snap0)
            if corrupt_mode == "signature":
                flipped = ("a" if own_prepare["signature"][0] != "a" else "b") + own_prepare[
                    "signature"
                ][1:]
                storage2.own_votes[(1, "PREPARE")]["signature"] = flipped
            else:
                storage2.locks[1] = "f" * 64

        restarted = ConsensusEngine(
            node_id="node2",
            private_key_hex=cluster.private_keys["node2"],
            context=cluster.context,
            storage=storage2,
            transport=cluster.transports["node2"],
            clock=cluster.clock,
            block_validator=validate_structural_block,
        )
        with pytest.raises(ConsensusError) as exc_info:
            restarted.start()
        assert exc_info.value.code == "NODE_HALTED"
        assert exc_info.value.status_code == 503
        assert restarted.state == ConsensusState.SAFETY_HALT
        assert cluster._queue == []
        assert cluster.retry_sent_count["PREPARE"] == 0


def test_t16_split_vote_from_competing_leader_proposals_stalls_safely() -> None:
    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=5.0,
        prepare_timeout_s=1.0,
        commit_timeout_s=1.0,
        stalled_probe_interval_s=3.0,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    cluster = SimulationCluster(seed=1601, delay_range_s=(0.01, 0.02), runtime=runtime)
    cluster.start_all()
    leader_key = cluster.private_keys["node1"]

    block_a = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=1,
        timestamp_ms=1_763_784_000_101,
    )
    block_b = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
        nonce=2,
        timestamp_ms=1_763_784_000_102,
    )
    proposal_a = make_signed_proposal(
        context=cluster.context, block=block_a, private_key_hex=leader_key
    )
    proposal_b = make_signed_proposal(
        context=cluster.context, block=block_b, private_key_hex=leader_key
    )

    cluster.hold_predicate = lambda ev: ev.kind in ("PREPARE", "COMMIT")
    cluster.engines["node1"].on_proposal(proposal_a, peer_id="node1")
    cluster.engines["node2"].on_proposal(proposal_a, peer_id="node1")
    cluster.engines["node3"].on_proposal(proposal_b, peer_id="node1")
    cluster.engines["node4"].on_proposal(proposal_b, peer_id="node1")
    cluster.hold_predicate = None
    cluster.release_held()

    # Run past fast retries and multiple slow-probe cycles: split 2-2 must stay STALLED.
    cluster.run_until(15.0)
    assert cluster.retry_sent_count["PREPARE"] > 0
    for nid in ("node1", "node2", "node3", "node4"):
        assert cluster.engines[nid].state == ConsensusState.STALLED
        assert cluster.engines[nid].committed_height == 0
    assert cluster.engines["node1"].locked_block_hash == block_a["block_hash"]
    assert cluster.engines["node2"].locked_block_hash == block_a["block_hash"]
    assert cluster.engines["node3"].locked_block_hash == block_b["block_hash"]
    assert cluster.engines["node4"].locked_block_hash == block_b["block_hash"]

    with pytest.raises(ConsensusError) as exc_info:
        cluster.engines["node2"].on_proposal(proposal_b, peer_id="node1")
    assert exc_info.value.code == "PROPOSAL_CONFLICT"
    assert cluster.engines["node2"].locked_block_hash == block_a["block_hash"]
    assert 1 in cluster.engines["node2"].get_proposal_equivocations()


def test_t19_fixed_leader_down_stalls_without_electing_or_lowering_quorum() -> None:
    from src.consensus._wire import context_signing_bytes, sign_message

    runtime = ConsensusRuntimeConfig(
        proposal_timeout_s=2.0,
        prepare_timeout_s=1.0,
        commit_timeout_s=1.0,
        stalled_probe_interval_s=3.0,
        stalled_probe_jitter_s=0.0,
        max_fast_retries=2,
    )
    cluster = SimulationCluster(seed=1901, delay_range_s=(0.01, 0.02), runtime=runtime)
    cluster.start_all()

    block1 = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=1,
        prev_hash=cluster.context.genesis_hash,
    )
    cluster.engines["node1"].propose_block(block1)
    cluster.run_until(1.5)
    for nid in ("node1", "node2", "node3", "node4"):
        assert cluster.engines[nid].committed_height == 1

    # Take fixed leader node1 offline before height 2 proposal.
    cluster.offline_nodes.add("node1")
    req_calls: list[tuple[str, int]] = []
    for follower_id in ("node2", "node3", "node4"):
        tr = cluster.transports[follower_id]
        orig_req = tr.request_proposal

        def _spy(height: int, *, _nid: str = follower_id, _orig: Any = orig_req) -> None:
            req_calls.append((_nid, height))
            _orig(height)

        tr.request_proposal = _spy  # type: ignore[method-assign]

    cluster.run_until(10.0)
    assert all((nid, 2) in req_calls for nid in ("node2", "node3", "node4"))
    for follower_id in ("node2", "node3", "node4"):
        eng = cluster.engines[follower_id]
        assert eng.state == ConsensusState.LEADER_UNAVAILABLE
        assert eng.committed_height == 1
        assert eng.target_height == 2

    # A follower attempting to self-elect as proposer at height 2 must be rejected.
    block2 = build_sample_block(
        chain_id=cluster.context.chain_id,
        height=2,
        prev_hash=block1["block_hash"],
        nonce=2,
    )
    bad_proposal: dict[str, Any] = {
        "protocol_version": cluster.context.protocol_version,
        "chain_id": cluster.context.chain_id,
        "height": 2,
        "view": 0,
        "phase": "PROPOSE",
        "block_hash": block2["block_hash"],
        "sender_id": "node2",
    }
    bad_proposal["signature"] = sign_message(
        cluster.private_keys["node2"], context_signing_bytes(bad_proposal)
    )
    bad_proposal["block"] = block2
    with pytest.raises(ConsensusError) as exc_info:
        cluster.engines["node3"].on_proposal(bad_proposal, peer_id="node2")
    assert exc_info.value.code == "UNAUTHORIZED_VALIDATOR"

    # Even if 3 followers sign PREPARE without a valid leader proposal, height 2 cannot commit.
    for follower_id in ("node2", "node3", "node4"):
        prep = make_signed_vote(
            context=cluster.context,
            height=2,
            phase="PREPARE",
            block_hash=block2["block_hash"],
            sender_id=follower_id,
            private_key_hex=cluster.private_keys[follower_id],
        )
        res = cluster.engines["node3"].on_vote(prep, expected_phase="PREPARE", peer_id=follower_id)
        assert res.outcome == "buffered"
    assert cluster.engines["node3"].committed_height == 1
