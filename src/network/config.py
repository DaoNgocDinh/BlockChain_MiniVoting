"""Network, cluster, and runtime timeout configuration for MiniVoting nodes.

Provides strict MiniVoting v1 topology validation (fixed node1..node4 and leader
node1), OS-normalized absolute path uniqueness checks for per-node DB/key
isolation, peer discovery, and validated runtime timeout overrides
(env > config > defaults).
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXPECTED_NODE_IDS: tuple[str, ...] = ("node1", "node2", "node3", "node4")
EXPECTED_LEADER_ID: str = "node1"
EXPECTED_QUORUM: int = 3
MIN_TCP_PORT: int = 1
MAX_TCP_PORT: int = 65535
_CHAIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

DEFAULT_PEER_REQUEST_TIMEOUT_S: float = 1.0
DEFAULT_PROPOSAL_TIMEOUT_S: float = 5.0
DEFAULT_PREPARE_TIMEOUT_S: float = 2.0
DEFAULT_COMMIT_TIMEOUT_S: float = 2.0
DEFAULT_STALLED_PROBE_INTERVAL_S: float = 10.0
DEFAULT_STALLED_PROBE_JITTER_S: float = 2.0

RUNTIME_ENV_KEYS: dict[str, str] = {
    "peer_request_timeout_s": "MINIVOTING_PEER_REQUEST_TIMEOUT_S",
    "proposal_timeout_s": "MINIVOTING_PROPOSAL_TIMEOUT_S",
    "prepare_timeout_s": "MINIVOTING_PREPARE_TIMEOUT_S",
    "commit_timeout_s": "MINIVOTING_COMMIT_TIMEOUT_S",
    "stalled_probe_interval_s": "MINIVOTING_STALLED_PROBE_INTERVAL_S",
    "stalled_probe_jitter_s": "MINIVOTING_STALLED_PROBE_JITTER_S",
}


def _normalize_path_key(path: Path) -> str:
    """Return an OS-normalized comparison key (handles .., symlinks, and Windows case)."""
    resolved = path.resolve()
    return os.path.normcase(os.path.normpath(str(resolved)))


def _resolve_node_path(raw_value: Any, field_name: str, root: Path) -> Path:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError(f"Node field '{field_name}' must be a non-empty path string")
    candidate = Path(raw_value.strip())
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()


@dataclass(frozen=True)
class RuntimeTimeouts:
    """Validated operational timeouts for consensus timers and peer HTTP requests."""

    peer_request_timeout_s: float = DEFAULT_PEER_REQUEST_TIMEOUT_S
    proposal_timeout_s: float = DEFAULT_PROPOSAL_TIMEOUT_S
    prepare_timeout_s: float = DEFAULT_PREPARE_TIMEOUT_S
    commit_timeout_s: float = DEFAULT_COMMIT_TIMEOUT_S
    stalled_probe_interval_s: float = DEFAULT_STALLED_PROBE_INTERVAL_S
    stalled_probe_jitter_s: float = DEFAULT_STALLED_PROBE_JITTER_S

    def __post_init__(self) -> None:
        positive_fields = (
            "peer_request_timeout_s",
            "proposal_timeout_s",
            "prepare_timeout_s",
            "commit_timeout_s",
            "stalled_probe_interval_s",
        )
        for field_name in positive_fields:
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError(f"Runtime timeout '{field_name}' must be a finite positive number")
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"Runtime timeout '{field_name}' must be > 0 and finite")

        jitter = self.stalled_probe_jitter_s
        if isinstance(jitter, bool) or not isinstance(jitter, int | float):
            raise ValueError("Runtime timeout 'stalled_probe_jitter_s' must be a finite number")
        if not math.isfinite(jitter) or jitter < 0:
            raise ValueError("Runtime timeout 'stalled_probe_jitter_s' must be >= 0 and finite")
        if jitter >= self.stalled_probe_interval_s:
            raise ValueError(
                "Runtime timeout 'stalled_probe_jitter_s' must be strictly less than "
                "'stalled_probe_interval_s'"
            )


def _parse_timeout_value(raw: Any, key_name: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"Invalid boolean for runtime timeout '{key_name}'")
    if isinstance(raw, int | float):
        return float(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"Empty value for runtime timeout '{key_name}'")
        try:
            return float(text)
        except ValueError as exc:
            raise ValueError(f"Invalid number for runtime timeout '{key_name}': {raw!r}") from exc
    raise ValueError(f"Unsupported type for runtime timeout '{key_name}': {type(raw).__name__}")


def load_runtime_timeouts(
    runtime_data: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> RuntimeTimeouts:
    """Resolve runtime timeouts with priority: environment > config > defaults."""
    env = os.environ if environ is None else environ
    cfg = runtime_data or {}

    if not isinstance(cfg, Mapping):
        raise ValueError("Config 'runtime' section must be a JSON object")

    unknown_keys = set(cfg.keys()) - set(RUNTIME_ENV_KEYS.keys())
    if unknown_keys:
        unknown_str = ", ".join(sorted(unknown_keys))
        raise ValueError(f"Unknown key(s) in config 'runtime' section: {unknown_str}")

    defaults = {
        "peer_request_timeout_s": DEFAULT_PEER_REQUEST_TIMEOUT_S,
        "proposal_timeout_s": DEFAULT_PROPOSAL_TIMEOUT_S,
        "prepare_timeout_s": DEFAULT_PREPARE_TIMEOUT_S,
        "commit_timeout_s": DEFAULT_COMMIT_TIMEOUT_S,
        "stalled_probe_interval_s": DEFAULT_STALLED_PROBE_INTERVAL_S,
        "stalled_probe_jitter_s": DEFAULT_STALLED_PROBE_JITTER_S,
    }

    resolved: dict[str, float] = {}
    for key, env_var in RUNTIME_ENV_KEYS.items():
        if env_var in env:
            resolved[key] = _parse_timeout_value(env[env_var], env_var)
        elif key in cfg:
            resolved[key] = _parse_timeout_value(cfg[key], key)
        else:
            resolved[key] = defaults[key]

    return RuntimeTimeouts(**resolved)


@dataclass(frozen=True)
class NodeConfig:
    """Individual validator node configuration with resolved, verified paths."""

    id: str
    host: str
    port: int
    data_dir: Path
    key_path: Path
    db_path: Path

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass(frozen=True)
class ClusterConfig:
    """Cluster-wide topology, consensus, and runtime configuration."""

    chain_id: str
    leader_id: str
    quorum: int
    genesis_status: str
    nodes: dict[str, NodeConfig]
    runtime: RuntimeTimeouts = RuntimeTimeouts()
    project_root: Path | None = None

    def get_node(self, node_id: str) -> NodeConfig:
        if node_id not in self.nodes:
            valid_ids = ", ".join(EXPECTED_NODE_IDS)
            raise ValueError(f"Unknown node ID '{node_id}'. Valid IDs: {valid_ids}")
        return self.nodes[node_id]

    def get_peers(self, node_id: str) -> list[NodeConfig]:
        """Return the other 3 validator nodes (peers) excluding self."""
        self.get_node(node_id)
        return [node for nid, node in self.nodes.items() if nid != node_id]

    def is_leader(self, node_id: str) -> bool:
        return node_id == self.leader_id

    def ensure_directories(self) -> None:
        """Create the already-verified isolated data and key parent directories."""
        for node in self.nodes.values():
            node.data_dir.mkdir(parents=True, exist_ok=True)
            node.key_path.parent.mkdir(parents=True, exist_ok=True)


def _infer_project_root(resolved_config_path: Path, project_root: Path | str | None) -> Path:
    if project_root is not None:
        return Path(project_root).resolve()
    if resolved_config_path.parent.name == "config":
        return resolved_config_path.parent.parent.resolve()
    return resolved_config_path.parent.resolve()


def load_cluster_config(
    config_path: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    project_root: Path | str | None = None,
) -> ClusterConfig:
    """Load and strictly validate MiniVoting v1 cluster topology and runtime config."""
    if config_path is None:
        candidates = [
            Path("config/nodes.json"),
            Path(__file__).resolve().parent.parent.parent / "config" / "nodes.json",
        ]
        resolved_path = next((p.resolve() for p in candidates if p.is_file()), None)
        if resolved_path is None:
            raise FileNotFoundError("Could not find config/nodes.json")
    else:
        resolved_path = Path(config_path).resolve()
        if not resolved_path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {resolved_path}")

    root = _infer_project_root(resolved_path, project_root)

    with open(resolved_path, encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, Mapping):
        raise ValueError("Configuration root must be a JSON object")

    chain_id = data.get("chain_id")
    if not isinstance(chain_id, str) or not _CHAIN_ID_RE.fullmatch(chain_id):
        raise ValueError(f"Invalid chain_id '{chain_id}'; must match [a-z0-9][a-z0-9_-]{{0,63}}")

    leader_id = data.get("leader_id")
    if not isinstance(leader_id, str) or leader_id != EXPECTED_LEADER_ID:
        raise ValueError(f"MiniVoting v1 requires fixed leader_id='{EXPECTED_LEADER_ID}'")

    raw_quorum = data.get("quorum")
    if type(raw_quorum) is not int or raw_quorum != EXPECTED_QUORUM:
        raise ValueError(
            f"MiniVoting v1 requires integer quorum = {EXPECTED_QUORUM}, got {raw_quorum!r}"
        )

    genesis_status = data.get("genesis_status", "not-generated")
    if not isinstance(genesis_status, str):
        raise ValueError("genesis_status must be a string")

    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, list) or len(raw_nodes) != len(EXPECTED_NODE_IDS):
        count = len(raw_nodes) if isinstance(raw_nodes, list) else type(raw_nodes).__name__
        raise ValueError(f"MiniVoting cluster requires exactly 4 nodes, got {count}")

    nodes_dict: dict[str, NodeConfig] = {}
    seen_ports: set[int] = set()
    seen_data_dirs: set[str] = set()
    seen_db_paths: set[str] = set()
    seen_key_paths: set[str] = set()

    for item in raw_nodes:
        if not isinstance(item, Mapping):
            raise ValueError("Each entry in 'nodes' must be a JSON object")

        nid = item.get("id")
        if not isinstance(nid, str) or nid not in EXPECTED_NODE_IDS:
            valid_str = ", ".join(EXPECTED_NODE_IDS)
            raise ValueError(f"Invalid node ID {nid!r}; MiniVoting v1 allows only: {valid_str}")
        if nid in nodes_dict:
            raise ValueError(f"Duplicate node ID detected: {nid}")

        host = item.get("host")
        if not isinstance(host, str) or not host.strip():
            raise ValueError(f"Node '{nid}' must specify a non-empty host string")

        raw_port = item.get("port")
        if type(raw_port) is not int or not (MIN_TCP_PORT <= raw_port <= MAX_TCP_PORT):
            raise ValueError(
                f"Node '{nid}' port must be an integer in [{MIN_TCP_PORT}, {MAX_TCP_PORT}], "
                f"got {raw_port!r}"
            )
        if raw_port in seen_ports:
            raise ValueError(f"Port conflict detected: port {raw_port} assigned multiple times")

        data_dir = _resolve_node_path(item.get("data_dir"), "data_dir", root)
        db_path = (data_dir / "ledger.sqlite").resolve()
        key_path = _resolve_node_path(item.get("key_path"), "key_path", root)

        data_dir_key = _normalize_path_key(data_dir)
        db_path_key = _normalize_path_key(db_path)
        key_path_key = _normalize_path_key(key_path)

        if data_dir_key in seen_data_dirs:
            raise ValueError(f"Data directory conflict: '{data_dir}' assigned to multiple nodes")
        if db_path_key in seen_db_paths:
            raise ValueError(f"Database path conflict: '{db_path}' assigned to multiple nodes")
        if key_path_key in seen_key_paths:
            raise ValueError(f"Key path conflict: '{key_path}' assigned to multiple nodes")

        seen_ports.add(raw_port)
        seen_data_dirs.add(data_dir_key)
        seen_db_paths.add(db_path_key)
        seen_key_paths.add(key_path_key)

        nodes_dict[nid] = NodeConfig(
            id=nid,
            host=host.strip(),
            port=raw_port,
            data_dir=data_dir,
            key_path=key_path,
            db_path=db_path,
        )

    missing_ids = sorted(set(EXPECTED_NODE_IDS) - set(nodes_dict.keys()))
    if missing_ids:
        missing_str = ", ".join(missing_ids)
        raise ValueError(f"Missing required MiniVoting v1 validator ID(s): {missing_str}")

    runtime = load_runtime_timeouts(data.get("runtime"), environ=environ)

    return ClusterConfig(
        chain_id=chain_id,
        leader_id=leader_id,
        quorum=raw_quorum,
        genesis_status=genesis_status,
        nodes=nodes_dict,
        runtime=runtime,
        project_root=root,
    )
