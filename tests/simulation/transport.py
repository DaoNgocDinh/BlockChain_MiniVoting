"""Deterministic simulation clock and transport for MiniVoting consensus tests."""

from __future__ import annotations

import copy
import heapq
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from src.consensus._wire import (
    NODE_IDS,
    PROTOCOL_VERSION,
    canonical_bytes,
    public_key_from_private_hex,
    sha256_hex,
)
from src.consensus.engine import ConsensusEngine, validate_structural_block
from src.consensus.errors import ConsensusError
from src.consensus.memory_storage import InMemoryConsensusStorage
from src.consensus.types import (
    BlockValidatorPort,
    ConsensusChainContext,
    ConsensusRuntimeConfig,
    TimerToken,
)

MessageKind = Literal["PROPOSE", "PREPARE", "COMMIT", "FINALIZED", "REQ_PROPOSAL", "TIMER"]


@dataclass(order=True)
class ScheduledEvent:
    deliver_at_s: float
    seq: int
    kind: MessageKind = field(compare=False)
    src: str = field(compare=False)
    dst: str = field(compare=False)
    payload: Any = field(compare=False)


class SimulationClock:
    """Deterministic monotonic & wall clock controlled by the simulator."""

    def __init__(self, start_ms: int = 1_763_784_000_000) -> None:
        self._elapsed_s: float = 0.0
        self._start_ms = start_ms

    def monotonic_s(self) -> float:
        return self._elapsed_s

    def now_ms(self) -> int:
        return self._start_ms + int(self._elapsed_s * 1000)

    def advance_to(self, target_s: float) -> None:
        if target_s > self._elapsed_s:
            self._elapsed_s = target_s


class NodeSimulationTransport:
    """Per-node ConsensusTransportPort attached to a shared SimulationCluster."""

    def __init__(self, node_id: str, cluster: SimulationCluster) -> None:
        self.node_id = node_id
        self.cluster = cluster

    def broadcast_proposal(self, proposal: dict[str, Any], *, is_retry: bool = False) -> None:
        if is_retry:
            self.cluster.retry_sent_count["PROPOSE"] += 1
        self.cluster.enqueue_broadcast("PROPOSE", self.node_id, proposal)

    def broadcast_vote(self, vote: dict[str, Any], *, is_retry: bool = False) -> None:
        kind: MessageKind = "PREPARE" if vote["phase"] == "PREPARE" else "COMMIT"
        if is_retry:
            self.cluster.retry_sent_count[kind] += 1
        self.cluster.enqueue_broadcast(kind, self.node_id, vote)

    def broadcast_finalized(self, finalized: dict[str, Any]) -> None:
        self.cluster.enqueue_broadcast("FINALIZED", self.node_id, finalized)

    def request_proposal(self, height: int) -> None:
        self.cluster.enqueue_message(
            "REQ_PROPOSAL",
            self.node_id,
            self.cluster.context.leader_id,
            {"height": height},
        )

    def schedule_timer(self, delay_s: float, token: TimerToken) -> None:
        self.cluster.enqueue_timer(self.node_id, delay_s, token)


class SimulationCluster:
    """In-memory 4-node network simulator supporting delay, duplicates, drops, and reordering."""

    def __init__(
        self,
        *,
        seed: int = 42,
        delay_range_s: tuple[float, float] = (0.01, 0.05),
        runtime: ConsensusRuntimeConfig | None = None,
        genesis_record: dict[str, Any] | None = None,
        private_keys: dict[str, str] | None = None,
        block_validator: BlockValidatorPort | None = None,
    ) -> None:
        self.rng = random.Random(seed)
        self.delay_range_s = delay_range_s
        self.clock = SimulationClock()
        self._queue: list[ScheduledEvent] = []
        self._seq = 0

        self.private_keys: dict[str, str] = private_keys or {
            nid: f"{idx + 1:064x}" for idx, nid in enumerate(NODE_IDS)
        }
        self.genesis_record = genesis_record or build_genesis_record(self.private_keys)
        self.context = ConsensusChainContext.from_genesis_record(self.genesis_record)
        self.runtime = runtime or ConsensusRuntimeConfig()
        effective_validator = block_validator or validate_structural_block

        self.storages: dict[str, InMemoryConsensusStorage] = {}
        self.engines: dict[str, ConsensusEngine] = {}
        self.transports: dict[str, NodeSimulationTransport] = {}

        for nid in NODE_IDS:
            storage = InMemoryConsensusStorage(self.context)
            transport = NodeSimulationTransport(nid, self)
            engine = ConsensusEngine(
                node_id=nid,
                private_key_hex=self.private_keys[nid],
                context=self.context,
                storage=storage,
                transport=transport,
                clock=self.clock,
                block_validator=effective_validator,
                runtime=self.runtime,
                probe_jitter_fn=lambda j: self.rng.uniform(-j, j),
            )
            self.storages[nid] = storage
            self.transports[nid] = transport
            self.engines[nid] = engine

        self.blocked_links: set[tuple[str, str]] = set()
        self.offline_nodes: set[str] = set()
        self.held_events: list[ScheduledEvent] = []
        self.hold_predicate: Callable[[ScheduledEvent], bool] | None = None
        self.drop_predicate: Callable[[MessageKind, str, str, Any], bool] | None = None
        self.duplicate_count_fn: Callable[[MessageKind, str, str, Any], int] | None = None
        self.delivered_count: dict[MessageKind, int] = {
            "PROPOSE": 0,
            "PREPARE": 0,
            "COMMIT": 0,
            "FINALIZED": 0,
            "REQ_PROPOSAL": 0,
            "TIMER": 0,
        }
        self.retry_sent_count: dict[MessageKind, int] = {
            "PROPOSE": 0,
            "PREPARE": 0,
            "COMMIT": 0,
        }
        self.rejected_errors: list[tuple[str, str, str]] = []

    def start_all(self) -> None:
        for nid in NODE_IDS:
            self.engines[nid].start()

    def set_partition(self, group_a: set[str], group_b: set[str]) -> None:
        for a in group_a:
            for b in group_b:
                self.blocked_links.add((a, b))
                self.blocked_links.add((b, a))

    def heal_partition(self) -> None:
        self.blocked_links.clear()

    def enqueue_broadcast(self, kind: MessageKind, src: str, payload: Any) -> None:
        for dst in NODE_IDS:
            if dst != src:
                self.enqueue_message(kind, src, dst, payload)

    def enqueue_message(
        self, kind: MessageKind, src: str, dst: str, payload: Any, *, delay_s: float | None = None
    ) -> None:
        if (src, dst) in self.blocked_links:
            return
        if src in self.offline_nodes or dst in self.offline_nodes:
            return
        if self.drop_predicate is not None and self.drop_predicate(kind, src, dst, payload):
            return

        copies = (
            self.duplicate_count_fn(kind, src, dst, payload)
            if self.duplicate_count_fn is not None
            else 1
        )
        for _ in range(copies):
            self._seq += 1
            lo, hi = self.delay_range_s
            actual_delay = delay_s if delay_s is not None else self.rng.uniform(lo, hi)
            event = ScheduledEvent(
                deliver_at_s=self.clock.monotonic_s() + actual_delay,
                seq=self._seq,
                kind=kind,
                src=src,
                dst=dst,
                payload=copy.deepcopy(payload),
            )
            if self.hold_predicate is not None and self.hold_predicate(event):
                self.held_events.append(event)
            else:
                heapq.heappush(self._queue, event)

    def release_held(self, *, delay_s: float = 0.01) -> None:
        while self.held_events:
            ev = self.held_events.pop(0)
            self._seq += 1
            heapq.heappush(
                self._queue,
                ScheduledEvent(
                    deliver_at_s=self.clock.monotonic_s() + delay_s,
                    seq=self._seq,
                    kind=ev.kind,
                    src=ev.src,
                    dst=ev.dst,
                    payload=ev.payload,
                ),
            )

    def enqueue_timer(self, node_id: str, delay_s: float, token: TimerToken) -> None:
        self._seq += 1
        heapq.heappush(
            self._queue,
            ScheduledEvent(
                deliver_at_s=self.clock.monotonic_s() + delay_s,
                seq=self._seq,
                kind="TIMER",
                src=node_id,
                dst=node_id,
                payload=token,
            ),
        )

    def step(self) -> bool:
        if not self._queue:
            return False
        event = heapq.heappop(self._queue)
        self.clock.advance_to(event.deliver_at_s)
        if event.dst in self.offline_nodes:
            return True
        if event.kind != "TIMER" and (event.src, event.dst) in self.blocked_links:
            return True

        self.delivered_count[event.kind] += 1
        engine = self.engines[event.dst]
        try:
            if event.kind == "PROPOSE":
                engine.on_proposal(event.payload, peer_id=event.src)
            elif event.kind == "PREPARE":
                engine.on_vote(event.payload, expected_phase="PREPARE", peer_id=event.src)
            elif event.kind == "COMMIT":
                engine.on_vote(event.payload, expected_phase="COMMIT", peer_id=event.src)
            elif event.kind == "FINALIZED":
                engine.on_finalized(event.payload, peer_id=event.src)
            elif event.kind == "REQ_PROPOSAL":
                stored = self.storages[event.dst].get_proposal(event.payload["height"])
                if stored is not None:
                    self.enqueue_message("PROPOSE", event.dst, event.src, stored)
            elif event.kind == "TIMER":
                engine.on_timer(event.payload)
        except ConsensusError as exc:
            self.rejected_errors.append((event.dst, event.kind, exc.code))
        return True

    def run_until(self, max_time_s: float, *, max_steps: int = 2000) -> int:
        steps = 0
        while self._queue and steps < max_steps:
            if self._queue[0].deliver_at_s > max_time_s:
                break
            self.step()
            steps += 1
        self.clock.advance_to(max_time_s)
        return steps

    def run_messages_only(self, *, max_steps: int = 2000) -> int:
        """Process all non-timer messages currently due or chained without firing future timers."""
        steps = 0
        while self._queue and steps < max_steps:
            if self._queue[0].kind == "TIMER":
                break
            self.step()
            steps += 1
        return steps


def build_genesis_record(private_keys: Mapping[str, str]) -> dict[str, Any]:
    validators = [
        {"node_id": nid, "public_key": public_key_from_private_hex(private_keys[nid])}
        for nid in NODE_IDS
    ]
    genesis = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": "minivoting-sim-1",
        "height": 0,
        "prev_hash": "0" * 64,
        "validators": validators,
        "leader_id": "node1",
        "quorum": 3,
        "accounts": [
            {"address": "a" * 64, "balance": 1000, "nonce": 0},
        ],
        "max_block_bytes": 262144,
        "max_transactions_per_block": 128,
    }
    return {"genesis": genesis, "genesis_hash": sha256_hex(canonical_bytes(genesis))}


def build_sample_block(
    *,
    chain_id: str,
    height: int,
    prev_hash: str,
    nonce: int = 1,
    timestamp_ms: int = 1_763_784_000_000,
) -> dict[str, Any]:
    tx = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": chain_id,
        "sender_public_key": "1" * 64,
        "sender": "a" * 64,
        "recipient": "b" * 64,
        "amount": 10,
        "nonce": nonce,
        "tx_id": sha256_hex(f"tx-{height}-{nonce}".encode("ascii")),
        "signature": "2" * 128,
    }
    txs = [tx]
    header = {
        "protocol_version": PROTOCOL_VERSION,
        "chain_id": chain_id,
        "height": height,
        "prev_hash": prev_hash,
        "proposer_id": "node1",
        "timestamp_ms": timestamp_ms,
        "tx_list_hash": sha256_hex(canonical_bytes(txs)),
        "state_hash": sha256_hex(f"state-{height}-{nonce}".encode("ascii")),
    }
    return {
        "header": header,
        "transactions": txs,
        "block_hash": sha256_hex(canonical_bytes(header)),
    }
