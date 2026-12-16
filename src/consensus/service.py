"""High-level validator consensus service wiring TV1, TV2, and TV3 together."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from src.api.schemas import ConsensusView, GenesisRecord, NodeId, NodeStatus, RoundStatus
from src.consensus._wire import public_key_from_private_hex
from src.consensus.core_adapter import CoreBlockValidatorAdapter, build_v1_block
from src.consensus.engine import ConsensusEngine
from src.consensus.errors import ConsensusError
from src.consensus.ingress import ConsensusPeerIngress
from src.consensus.network_adapter import AsyncConsensusTransportAdapter
from src.consensus.observation import (
    SystemClock,
    build_consensus_view,
    build_node_status,
    build_round_status,
)
from src.consensus.storage_adapter import SqliteConsensusStorageAdapter
from src.consensus.types import (
    BlockValidatorPort,
    ClockPort,
    ConsensusChainContext,
    ConsensusRuntimeConfig,
)
from src.network.config import ClusterConfig
from src.network.transport import HttpPeerTransport
from src.storage.repository import NodeStorage


def runtime_config_from_cluster(cluster_config: ClusterConfig) -> ConsensusRuntimeConfig:
    """Build `ConsensusRuntimeConfig` from TV3's validated `ClusterConfig.runtime`."""
    rt = cluster_config.runtime
    return ConsensusRuntimeConfig(
        proposal_timeout_s=rt.proposal_timeout_s,
        prepare_timeout_s=rt.prepare_timeout_s,
        commit_timeout_s=rt.commit_timeout_s,
        stalled_probe_interval_s=rt.stalled_probe_interval_s,
        stalled_probe_jitter_s=rt.stalled_probe_jitter_s,
    )


class ConsensusNodeService:
    """Assembles ConsensusEngine with SQLite NodeStorage, HttpPeerTransport, and Core validation."""

    def __init__(
        self,
        *,
        context: ConsensusChainContext,
        clock: ClockPort,
        storage_adapter: SqliteConsensusStorageAdapter,
        transport_adapter: AsyncConsensusTransportAdapter,
        engine: ConsensusEngine,
        ingress: ConsensusPeerIngress,
        lock: threading.RLock,
    ) -> None:
        self.context = context
        self.clock = clock
        self.storage_adapter = storage_adapter
        self.transport_adapter = transport_adapter
        self.engine = engine
        self.ingress = ingress
        self.lock = lock

    @classmethod
    def create(
        cls,
        *,
        node_id: NodeId,
        private_key_hex: str | None,
        genesis_record: Mapping[str, Any] | GenesisRecord,
        cluster_config: ClusterConfig,
        storage: NodeStorage,
        http_transport: HttpPeerTransport,
        clock: ClockPort | None = None,
        runtime: ConsensusRuntimeConfig | None = None,
        block_validator: BlockValidatorPort | None = None,
    ) -> ConsensusNodeService:
        raw_genesis = (
            genesis_record.model_dump()
            if isinstance(genesis_record, GenesisRecord)
            else dict(genesis_record)
        )
        context = ConsensusChainContext.from_genesis_record(raw_genesis)
        if node_id not in context.validators:
            raise ConsensusError("UNAUTHORIZED_VALIDATOR", f"unknown validator {node_id!r}")
        if private_key_hex is not None:
            derived_pub = public_key_from_private_hex(private_key_hex)
            if derived_pub != context.validators[node_id]:
                raise ConsensusError(
                    "UNAUTHORIZED_VALIDATOR",
                    f"private key for {node_id} does not match genesis validator registry",
                )

        genesis_model = GenesisRecord.model_validate(raw_genesis)
        storage_adapter = SqliteConsensusStorageAdapter(storage, context)
        storage_adapter.initialize_genesis(genesis_model)

        effective_clock = clock or SystemClock()
        effective_runtime = runtime or runtime_config_from_cluster(cluster_config)
        lock = threading.RLock()
        transport_adapter = AsyncConsensusTransportAdapter(
            node_id=node_id,
            cluster_config=cluster_config,
            context=context,
            http_transport=http_transport,
        )
        engine = ConsensusEngine(
            node_id=node_id,
            private_key_hex=private_key_hex,
            context=context,
            storage=storage_adapter,
            transport=transport_adapter,
            clock=effective_clock,
            block_validator=block_validator or CoreBlockValidatorAdapter(),
            runtime=effective_runtime,
        )
        ingress = ConsensusPeerIngress(engine=engine, lock=lock)
        transport_adapter.set_callbacks(
            on_timer_fire=ingress.handle_timer,
            on_proposal_fetched=ingress.handle_fetched_proposal,
        )
        return cls(
            context=context,
            clock=effective_clock,
            storage_adapter=storage_adapter,
            transport_adapter=transport_adapter,
            engine=engine,
            ingress=ingress,
            lock=lock,
        )

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is not None:
            self.transport_adapter.attach_loop(loop)
        else:
            try:
                self.transport_adapter.attach_loop(asyncio.get_running_loop())
            except RuntimeError:
                pass
        self.ingress.start()

    def propose_block(self, block: Mapping[str, Any]) -> dict[str, Any]:
        return self.ingress.propose_block(block)

    def propose_transactions(
        self,
        transactions: Sequence[Mapping[str, Any]],
        *,
        timestamp_ms: int | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            snap = self.storage_adapter.load_snapshot()
            ts = timestamp_ms if timestamp_ms is not None else self.clock.now_ms()
            block = build_v1_block(snap, transactions, self.context, timestamp_ms=ts)
            return self.engine.propose_block(block)

    def get_node_status(self) -> NodeStatus:
        return build_node_status(self.engine, self.clock, lock=self.lock)

    def get_round_status(self, height: int) -> RoundStatus | None:
        return build_round_status(
            self.engine, self.storage_adapter, height, self.clock, lock=self.lock
        )

    def get_consensus_view(self, height: int) -> ConsensusView | None:
        return build_consensus_view(
            self.engine, self.storage_adapter, height, self.clock, lock=self.lock
        )

    async def wait_idle(self, timeout_s: float = 5.0) -> None:
        await self.transport_adapter.wait_idle(timeout_s=timeout_s)

    async def aclose(self) -> None:
        await self.transport_adapter.aclose()
