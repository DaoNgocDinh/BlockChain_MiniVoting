"""Unit and transport-level integration tests for BoundedEarlyVoteBuffer & HttpPeerTransport.

Covers Issue #7 acceptance criteria and docs/module-interfaces.md §4 (T15, T30):
- Bounded early-vote buffer: stale, future-height rejection, dedupe, 2 hashes/sender/phase, cap=50
- Peer timeouts and unreachable errors never crash node and include full context
- Single-attempt consensus sends routed by phase with accurate PeerCounters
- Streaming response byte limit aborts oversized responses before JSON parsing
- Per-(peer_id, height) in-flight deduplication on fetch_proposal
- Transaction forwarding retries with exponential backoff + Retry-After, stops on 4xx, blocks self
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.api.schemas import (
    MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
    MAX_TX_OR_VOTE_BODY_BYTES,
    FinalizedBlock,
    Transaction,
    Vote,
)
from src.network import (
    BoundedEarlyVoteBuffer,
    EarlyBufferFullError,
    FutureHeightRejectedError,
    HttpPeerTransport,
    load_cluster_config,
)

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"


def _load_fixture() -> dict[str, Any]:
    with open(FIXTURE_PATH, encoding="utf-8") as f:
        return json.load(f)


def _make_vote(
    base_vote: Vote,
    *,
    height: int | None = None,
    phase: str | None = None,
    sender_id: str | None = None,
    block_hash: str | None = None,
    sig_char: str = "a",
) -> Vote:
    raw = base_vote.model_dump()
    if height is not None:
        raw["height"] = height
    if phase is not None:
        raw["phase"] = phase
    if sender_id is not None:
        raw["sender_id"] = sender_id
    if block_hash is not None:
        raw["block_hash"] = block_hash
        raw["signature"] = sig_char * 128
    return Vote.model_validate(raw)


def test_early_vote_buffer_guards_duplicates_equivocation_and_capacity_t15_t30() -> None:
    fixture = _load_fixture()
    v1 = Vote.model_validate(fixture["prepare_votes"][0])

    default_buf = BoundedEarlyVoteBuffer()
    assert default_buf.max_size == 50

    buf = BoundedEarlyVoteBuffer(max_size=6, max_hashes_per_sender_phase=2)

    # 1. Stale vote is ignored without occupying buffer capacity.
    assert buf.add(v1, target_height=2) == "ignored-stale"
    assert len(buf) == 0

    # 2. Future height (> target_height) is never buffered -> HEIGHT_AHEAD.
    future_vote = _make_vote(v1, height=3)
    with pytest.raises(FutureHeightRejectedError) as future_exc:
        buf.add(future_vote, target_height=1)
    assert future_exc.value.code == "HEIGHT_AHEAD"
    assert len(buf) == 0

    # 3. First vote buffered; exact duplicate consumes zero extra slots.
    assert buf.add(v1, target_height=1) == "buffered"
    assert buf.add(v1, target_height=1) == "duplicate"
    assert len(buf) == 1

    # 4. Up to 2 distinct block_hash values per (sender_id, phase) kept for equivocation.
    v1_conflict = _make_vote(v1, block_hash="b" * 64, sig_char="b")
    assert buf.add(v1_conflict, target_height=1) == "buffered"
    assert len(buf) == 2

    # 3rd distinct block_hash from same sender & phase is rejected -> EARLY_BUFFER_FULL.
    v1_third = _make_vote(v1, block_hash="c" * 64, sig_char="c")
    with pytest.raises(EarlyBufferFullError) as per_sender_exc:
        buf.add(v1_third, target_height=1)
    assert per_sender_exc.value.code == "EARLY_BUFFER_FULL"
    assert len(buf) == 2

    # 5. Fill remaining slots across other senders/phases up to max_size=6.
    assert buf.add(_make_vote(v1, sender_id="node2"), target_height=1) == "buffered"
    assert buf.add(_make_vote(v1, sender_id="node3"), target_height=1) == "buffered"
    assert buf.add(_make_vote(v1, sender_id="node4"), target_height=1) == "buffered"
    assert buf.add(_make_vote(v1, sender_id="node2", phase="COMMIT"), target_height=1) == "buffered"
    assert len(buf) == 6

    # 7th distinct vote hits global cap -> EARLY_BUFFER_FULL.
    with pytest.raises(EarlyBufferFullError) as cap_exc:
        buf.add(_make_vote(v1, sender_id="node3", phase="COMMIT"), target_height=1)
    assert cap_exc.value.code == "EARLY_BUFFER_FULL"

    # 6. Drain returns PREPARE votes in arrival order and leaves COMMIT votes intact.
    drained_prepares = buf.drain(height=1, phase="PREPARE")
    assert len(drained_prepares) == 5
    assert [v.sender_id for v in drained_prepares] == [
        "node1",
        "node1",
        "node2",
        "node3",
        "node4",
    ]
    assert len(buf) == 1

    # 7. Advancing target height drops stale buffered entries.
    dropped = buf.advance_to(2)
    assert dropped == 1
    assert len(buf) == 0


def test_transport_timeout_and_unreachable_errors_never_crash_node() -> None:
    fixture = _load_fixture()
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal
    cluster = load_cluster_config()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8002:
            raise httpx.ReadTimeout("simulated timeout on node2", request=request)
        if request.url.port == 8003:
            raise httpx.ConnectError("simulated connection refused on node3", request=request)
        if request.url.port == 8004:
            return httpx.Response(
                200,
                json={"node_id": "node4", "height": 1, "outcome": "accepted"},
            )
        raise AssertionError(f"Unexpected peer port: {request.url.port}")

    async def scenario() -> None:
        async with HttpPeerTransport(
            "node1",
            cluster,
            transport=httpx.MockTransport(handler),
        ) as transport:
            results = await transport.broadcast_proposal(proposal)
            by_peer = {res.peer_id: res for res in results}
            assert set(by_peer.keys()) == {"node2", "node3", "node4"}

            r2 = by_peer["node2"]
            assert r2.ok is False
            assert r2.retryable is True
            assert r2.error_code == "PEER_TIMEOUT"
            assert r2.node_id == "node1"
            assert r2.action == "propose"
            assert r2.height == 1

            r3 = by_peer["node3"]
            assert r3.ok is False
            assert r3.retryable is True
            assert r3.error_code == "PEER_UNREACHABLE"
            assert r3.node_id == "node1"
            assert r3.action == "propose"
            assert r3.height == 1

            r4 = by_peer["node4"]
            assert r4.ok is True
            assert r4.status_code == 200
            assert r4.receipt is not None
            assert r4.receipt.outcome == "accepted"

            counters = transport.snapshot_peer_counters()
            assert counters.propose.sent == 3
            assert counters.propose.retry_sent == 0
            assert counters.propose.sent_bytes > 0

    asyncio.run(scenario())


def test_transport_send_vote_routes_by_phase_and_rejects_self_send() -> None:
    fixture = _load_fixture()
    prep_vote = Vote.model_validate(fixture["prepare_votes"][0])
    commit_vote = Vote.model_validate(fixture["commit_votes"][0])
    cluster = load_cluster_config()
    seen_paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"node_id": "node2", "height": 1, "outcome": "accepted"},
        )

    async def scenario() -> None:
        async with HttpPeerTransport(
            "node1",
            cluster,
            transport=httpx.MockTransport(handler),
        ) as transport:
            r_prep = await transport.send_vote("node2", prep_vote)
            r_prep_retry = await transport.send_vote("node2", prep_vote, is_retry=True)
            r_commit = await transport.send_vote("node2", commit_vote)

            assert r_prep.ok is True
            assert r_prep_retry.ok is True
            assert r_commit.ok is True
            assert seen_paths == ["/peer/prepare", "/peer/prepare", "/peer/commit"]

            counters = transport.snapshot_peer_counters()
            assert counters.prepare.sent == 2
            assert counters.prepare.retry_sent == 1
            assert counters.commit.sent == 1
            assert counters.commit.retry_sent == 0

            with pytest.raises(ValueError, match="Refusing to send peer HTTP request to self"):
                await transport.send_vote("node1", prep_vote)

    asyncio.run(scenario())


def test_transport_aborts_oversized_peer_responses() -> None:
    fixture = _load_fixture()
    prep_vote = Vote.model_validate(fixture["prepare_votes"][0])
    cluster = load_cluster_config()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/peer/prepare":
            oversized = b"x" * (MAX_TX_OR_VOTE_BODY_BYTES + 128)
            return httpx.Response(200, content=oversized)
        if request.url.path == "/consensus/proposal":
            oversized_prop = b"y" * (MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES + 128)
            return httpx.Response(200, content=oversized_prop)
        return httpx.Response(404)

    async def scenario() -> None:
        async with HttpPeerTransport(
            "node1",
            cluster,
            transport=httpx.MockTransport(handler),
        ) as transport:
            res = await transport.send_vote("node2", prep_vote)
            assert res.ok is False
            assert res.retryable is False
            assert res.error_code == "RESPONSE_TOO_LARGE"

            pulled = await transport.fetch_proposal("node2", 1)
            assert pulled is None

    asyncio.run(scenario())


def test_transport_fetch_proposal_deduplicates_inflight_requests() -> None:
    fixture = _load_fixture()
    proposal = FinalizedBlock.model_validate(fixture["finalized_block"]).proposal
    cluster = load_cluster_config()
    call_count = 0
    gate = asyncio.Event()
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        assert request.url.path == "/consensus/proposal"
        assert request.url.query == b"height=1"
        call_count += 1
        started.set()
        await gate.wait()
        return httpx.Response(200, json=proposal.model_dump())

    async def scenario() -> None:
        async with HttpPeerTransport(
            "node2",
            cluster,
            transport=httpx.MockTransport(handler),
        ) as transport:
            tasks = [asyncio.create_task(transport.fetch_proposal("node1", 1)) for _ in range(4)]
            await started.wait()
            gate.set()
            results = await asyncio.gather(*tasks)

            assert call_count == 1
            assert all(res == proposal for res in results)

            # Subsequent request after completion performs a new fetch.
            second = await transport.fetch_proposal("node1", 1)
            assert second == proposal
            assert call_count == 2

    asyncio.run(scenario())


def test_transport_forward_transaction_backoff_retry_after_and_non_retryable() -> None:
    fixture = _load_fixture()
    tx = Transaction.model_validate(fixture["transaction"])
    cluster = load_cluster_config()

    async def scenario_retry_then_succeed() -> None:
        attempts = 0
        recorded_sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            recorded_sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            assert request.url.port == 8001
            assert request.url.path == "/transactions"
            attempts += 1
            if attempts == 1:
                return httpx.Response(
                    503,
                    headers={"Retry-After": "1"},
                    json={"detail": {"code": "STORAGE_BUSY", "message": "busy"}},
                )
            if attempts == 2:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "2"},
                    json={"detail": {"code": "MEMPOOL_FULL", "message": "full"}},
                )
            return httpx.Response(
                202,
                json={
                    "tx_id": tx.tx_id,
                    "admission": "accepted",
                    "status": "pending",
                    "observed_node_id": "node1",
                },
            )

        async with HttpPeerTransport(
            "node2",
            cluster,
            transport=httpx.MockTransport(handler),
            sleep_fn=fake_sleep,
        ) as transport:
            result = await transport.forward_transaction(tx, max_retries=5)
            assert result.ok is True
            assert result.status_code == 202
            assert result.attempts == 3
            assert result.submission is not None
            assert result.submission.admission == "accepted"
            assert recorded_sleeps == [1.0, 2.0]

    async def scenario_stop_on_4xx_and_forbid_leader_self_forward() -> None:
        recorded_sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            recorded_sleeps.append(delay)

        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                409,
                json={"detail": {"code": "NONCE_TOO_LOW", "message": "stale nonce"}},
            )

        async with HttpPeerTransport(
            "node3",
            cluster,
            transport=httpx.MockTransport(handler),
            sleep_fn=fake_sleep,
        ) as follower_transport:
            result = await follower_transport.forward_transaction(tx, max_retries=5)
            assert result.ok is False
            assert result.retryable is False
            assert result.status_code == 409
            assert result.error_code == "NONCE_TOO_LOW"
            assert result.attempts == 1
            assert recorded_sleeps == []

        async with HttpPeerTransport(
            "node1",
            cluster,
            transport=httpx.MockTransport(handler),
            sleep_fn=fake_sleep,
        ) as leader_transport:
            with pytest.raises(ValueError, match="Leader must not recursively forward"):
                await leader_transport.forward_transaction(tx)

    asyncio.run(scenario_retry_then_succeed())
    asyncio.run(scenario_stop_on_4xx_and_forbid_leader_self_forward())
