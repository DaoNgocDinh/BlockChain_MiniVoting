"""Generate a local development genesis from config/nodes.json.

Private keys stay under keys/ (git-ignored). Only the public GenesisRecord and
its hash are written to config/. Every node process loads the same record, so
all four compute the same genesis_hash.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from src.core.canonical import parse_strict_json
from src.core.genesis import build_genesis
from src.core.keys import load_or_create_private_key, public_key_hex
from src.core.models import address_from_public_key
from src.core.primitives import NODE_IDS, ValidationError

DEFAULT_WALLETS: Mapping[str, int] = {"alice": 1_000, "bob": 1_000, "carol": 0}


def _node_key_paths(nodes_config: Mapping[str, Any]) -> dict[str, str]:
    paths = {node["id"]: node["key_path"] for node in nodes_config["nodes"]}
    if sorted(paths) != list(NODE_IDS):
        raise ValidationError("INVALID_CONFIG", "nodes.json must list node1..node4")
    return paths


def generate_dev_genesis(
    project_root: Path,
    *,
    wallets: Mapping[str, int] = DEFAULT_WALLETS,
    output: Path | None = None,
) -> dict[str, Any]:
    root = Path(project_root)
    nodes_config = parse_strict_json((root / "config" / "nodes.json").read_bytes())
    validator_keys = {}
    for node_id, key_path in _node_key_paths(nodes_config).items():
        private_hex, _ = load_or_create_private_key(root / key_path)
        validator_keys[node_id] = public_key_hex(private_hex)

    balances = {}
    for name, balance in wallets.items():
        private_hex, _ = load_or_create_private_key(root / "keys" / "wallets" / f"{name}.key")
        balances[address_from_public_key(public_key_hex(private_hex))] = balance

    record = build_genesis(nodes_config["chain_id"], validator_keys, balances)
    target = output or root / "config" / "genesis.json"
    target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    target.with_suffix(".sha256").write_text(record["genesis_hash"] + "\n", encoding="utf-8")
    return record
