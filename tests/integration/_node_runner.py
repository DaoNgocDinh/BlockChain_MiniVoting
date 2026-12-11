"""Standalone 4-process validator node entrypoint for real multi-process W3 tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Body, FastAPI

from src.api.app import create_app
from src.api.schemas import ConsensusView, GenesisRecord, NodeId, NodeStatus, RoundStatus
from src.consensus import ConsensusNodeService
from src.network import HttpPeerTransport, load_cluster_config
from src.storage import NodeStorage


def build_wired_node_app(
    *,
    node_id: NodeId,
    config_path: Path,
    genesis_path: Path,
    key_path: Path,
) -> FastAPI:
    """Create a FastAPI node app wired with NodeStorage, HttpPeerTransport, and ConsensusEngine."""
    cluster = load_cluster_config(config_path)
    node_cfg = cluster.get_node(node_id)
    genesis_data = json.loads(genesis_path.read_text(encoding="utf-8"))
    genesis_record = GenesisRecord.model_validate(genesis_data)
    private_key_hex = key_path.read_text(encoding="utf-8").strip()

    storage = NodeStorage(
        node_cfg.db_path,
        chain_id=cluster.chain_id,
        busy_timeout_ms=2000,
    )
    http_transport = HttpPeerTransport(node_id, cluster)
    service = ConsensusNodeService.create(
        node_id=node_id,
        private_key_hex=private_key_hex,
        genesis_record=genesis_record,
        cluster_config=cluster,
        storage=storage,
        http_transport=http_transport,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        service.start(asyncio.get_running_loop())
        try:
            yield
        finally:
            await service.aclose()
            await http_transport.aclose()

    app = create_app(
        node_id=node_id,
        config_path=config_path,
        storage=storage,
        peer_ingress=service.ingress,
        transport=http_transport,
    )
    app.router.lifespan_context = lifespan
    app.state.consensus_service = service

    @app.get("/live/status", response_model=NodeStatus, tags=["Observability"])
    def live_status() -> NodeStatus:
        return service.get_node_status()

    @app.get("/live/consensus/{height}", response_model=ConsensusView | None, tags=["Consensus"])
    def live_consensus(height: int) -> ConsensusView | None:
        return service.get_consensus_view(height)

    @app.get("/live/round/{height}", response_model=RoundStatus | None, tags=["Consensus"])
    def live_round(height: int) -> RoundStatus | None:
        return service.get_round_status(height)

    @app.post("/live/propose-tx", tags=["Ledger"])
    def live_propose_tx(tx: dict[str, Any] = Body(...)) -> dict[str, Any]:
        proposal = service.propose_transactions([tx])
        return {"height": proposal["height"], "block_hash": proposal["block_hash"]}

    return app


def main() -> None:
    node_id = os.environ["NODE_ID"]
    config_path = Path(os.environ["MINIVOTING_CONFIG_PATH"])
    genesis_path = Path(os.environ["MINIVOTING_GENESIS_PATH"])
    key_path = Path(os.environ["MINIVOTING_KEY_PATH"])
    host = os.environ.get("MINIVOTING_HOST", "127.0.0.1")
    port = int(os.environ["MINIVOTING_PORT"])

    app = build_wired_node_app(
        node_id=node_id,  # type: ignore[arg-type]
        config_path=config_path,
        genesis_path=genesis_path,
        key_path=key_path,
    )
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--help":
        print("MiniVoting wired node runner")
        sys.exit(0)
    main()
