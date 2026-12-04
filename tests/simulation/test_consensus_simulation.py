"""Simulation tests covering TV2-W2 acceptance criteria (T08, T10, T12-T15, E4, T17)."""

from __future__ import annotations

import copy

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
