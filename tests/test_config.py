"""Tests for MiniVoting v1 cluster topology, normalized path isolation, and runtime timeouts."""

import json
import os
from pathlib import Path

import pytest

from src.api.app import create_app
from src.network.config import (
    DEFAULT_COMMIT_TIMEOUT_S,
    DEFAULT_PEER_REQUEST_TIMEOUT_S,
    DEFAULT_PREPARE_TIMEOUT_S,
    DEFAULT_PROPOSAL_TIMEOUT_S,
    DEFAULT_STALLED_PROBE_INTERVAL_S,
    DEFAULT_STALLED_PROBE_JITTER_S,
    NodeConfig,
    RuntimeTimeouts,
    load_cluster_config,
    load_runtime_timeouts,
)


def _valid_nodes_payload() -> dict:
    return {
        "chain_id": "minivoting-dev",
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "not-generated",
        "nodes": [
            {
                "id": "node1",
                "host": "127.0.0.1",
                "port": 8001,
                "data_dir": "data/node1",
                "key_path": "keys/node1.key",
            },
            {
                "id": "node2",
                "host": "127.0.0.1",
                "port": 8002,
                "data_dir": "data/node2",
                "key_path": "keys/node2.key",
            },
            {
                "id": "node3",
                "host": "127.0.0.1",
                "port": 8003,
                "data_dir": "data/node3",
                "key_path": "keys/node3.key",
            },
            {
                "id": "node4",
                "host": "127.0.0.1",
                "port": 8004,
                "data_dir": "data/node4",
                "key_path": "keys/node4.key",
            },
        ],
    }


def _write_cfg(tmp_path: Path, payload: dict) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    cfg_file = cfg_dir / "nodes.json"
    cfg_file.write_text(json.dumps(payload), encoding="utf-8")
    return cfg_file


def test_load_cluster_config_success():
    config = load_cluster_config(environ={})
    assert config.chain_id == "minivoting-dev"
    assert config.leader_id == "node1"
    assert config.quorum == 3
    assert len(config.nodes) == 4
    assert config.runtime == RuntimeTimeouts(
        peer_request_timeout_s=DEFAULT_PEER_REQUEST_TIMEOUT_S,
        proposal_timeout_s=DEFAULT_PROPOSAL_TIMEOUT_S,
        prepare_timeout_s=DEFAULT_PREPARE_TIMEOUT_S,
        commit_timeout_s=DEFAULT_COMMIT_TIMEOUT_S,
        stalled_probe_interval_s=DEFAULT_STALLED_PROBE_INTERVAL_S,
        stalled_probe_jitter_s=DEFAULT_STALLED_PROBE_JITTER_S,
    )

    for nid in ["node1", "node2", "node3", "node4"]:
        assert nid in config.nodes
        node = config.get_node(nid)
        assert isinstance(node, NodeConfig)
        assert node.id == nid
        assert node.host == "127.0.0.1"
        assert node.port in {8001, 8002, 8003, 8004}
        assert node.data_dir.is_absolute()
        assert node.key_path.is_absolute()
        assert node.db_path.is_absolute()
        assert node.db_path == node.data_dir / "ledger.sqlite"


def test_all_nodes_have_strictly_isolated_directories_and_keys(tmp_path: Path):
    cfg_file = _write_cfg(tmp_path, _valid_nodes_payload())
    config = load_cluster_config(cfg_file, environ={})
    config.ensure_directories()

    ports = set()
    data_dirs = set()
    key_paths = set()
    db_paths = set()

    for node in config.nodes.values():
        assert node.data_dir.is_dir()
        assert node.key_path.parent.is_dir()
        ports.add(node.port)
        data_dirs.add(os.path.normcase(str(node.data_dir)))
        key_paths.add(os.path.normcase(str(node.key_path)))
        db_paths.add(os.path.normcase(str(node.db_path)))

    assert len(ports) == 4
    assert len(data_dirs) == 4
    assert len(key_paths) == 4
    assert len(db_paths) == 4


def test_normalized_path_conflict_rejects_dotdot_and_abs_relative_duplicates(tmp_path: Path):
    # Case 1: data/node1 and data/node1/../node1 collide after resolution
    payload_dotdot_data = _valid_nodes_payload()
    payload_dotdot_data["nodes"][1]["data_dir"] = "data/node1/../node1"
    with pytest.raises(ValueError, match="Data directory conflict"):
        load_cluster_config(_write_cfg(tmp_path, payload_dotdot_data), environ={})

    # Case 2: keys/node1.key and keys/../keys/node1.key collide after resolution
    payload_dotdot_key = _valid_nodes_payload()
    payload_dotdot_key["nodes"][2]["key_path"] = "keys/../keys/node1.key"
    with pytest.raises(ValueError, match="Key path conflict"):
        load_cluster_config(_write_cfg(tmp_path, payload_dotdot_key), environ={})

    # Case 3: relative data/node1 and absolute <root>/data/node1 collide
    payload_abs_rel = _valid_nodes_payload()
    payload_abs_rel["nodes"][3]["data_dir"] = str((tmp_path / "data" / "node1").resolve())
    with pytest.raises(ValueError, match="Data directory conflict"):
        load_cluster_config(_write_cfg(tmp_path, payload_abs_rel), environ={})

    # Case 4: relative keys/node2.key and absolute <root>/keys/node2.key collide
    payload_abs_key = _valid_nodes_payload()
    payload_abs_key["nodes"][3]["key_path"] = str((tmp_path / "keys" / "node2.key").resolve())
    with pytest.raises(ValueError, match="Key path conflict"):
        load_cluster_config(_write_cfg(tmp_path, payload_abs_key), environ={})


@pytest.mark.skipif(os.name != "nt", reason="Case-insensitive filesystem path check for Windows")
def test_normalized_path_conflict_rejects_case_variants_on_windows(tmp_path: Path):
    payload_case_data = _valid_nodes_payload()
    payload_case_data["nodes"][1]["data_dir"] = "DATA/NODE1"
    with pytest.raises(ValueError, match="Data directory conflict"):
        load_cluster_config(_write_cfg(tmp_path, payload_case_data), environ={})

    payload_case_key = _valid_nodes_payload()
    payload_case_key["nodes"][1]["key_path"] = "KEYS/Node1.KEY"
    with pytest.raises(ValueError, match="Key path conflict"):
        load_cluster_config(_write_cfg(tmp_path, payload_case_key), environ={})


def test_peer_discovery_returns_the_other_three_validators():
    config = load_cluster_config(environ={})

    for nid in ["node1", "node2", "node3", "node4"]:
        peers = config.get_peers(nid)
        peer_ids = {p.id for p in peers}
        assert len(peers) == 3
        assert nid not in peer_ids
        assert peer_ids == {"node1", "node2", "node3", "node4"} - {nid}


def test_leader_identification():
    config = load_cluster_config(environ={})
    assert config.is_leader("node1") is True
    assert config.is_leader("node2") is False
    assert config.is_leader("node3") is False
    assert config.is_leader("node4") is False


def test_unknown_node_query_raises_value_error():
    config = load_cluster_config(environ={})
    with pytest.raises(ValueError, match="Unknown node ID 'node99'"):
        config.get_node("node99")
    with pytest.raises(ValueError, match="Unknown node ID 'node99'"):
        config.get_peers("node99")


def test_topology_v1_rejects_foreign_ids_duplicate_ids_and_wrong_leader(tmp_path: Path):
    # Foreign node ID (node5 instead of node4) must fail before app creation
    foreign_payload = _valid_nodes_payload()
    foreign_payload["nodes"][3]["id"] = "node5"
    foreign_cfg = _write_cfg(tmp_path, foreign_payload)
    with pytest.raises(ValueError, match="Invalid node ID 'node5'"):
        load_cluster_config(foreign_cfg, environ={})
    with pytest.raises(ValueError, match="Invalid node ID 'node5'"):
        create_app("node5", config_path=foreign_cfg)

    # Duplicate node ID (missing node4)
    dup_payload = _valid_nodes_payload()
    dup_payload["nodes"][3]["id"] = "node1"
    with pytest.raises(ValueError, match="Duplicate node ID"):
        load_cluster_config(_write_cfg(tmp_path, dup_payload), environ={})

    # Leader other than fixed v1 leader node1
    wrong_leader = _valid_nodes_payload()
    wrong_leader["leader_id"] = "node2"
    wrong_leader_cfg = _write_cfg(tmp_path, wrong_leader)
    with pytest.raises(ValueError, match="leader_id='node1'"):
        load_cluster_config(wrong_leader_cfg, environ={})
    with pytest.raises(ValueError, match="leader_id='node1'"):
        create_app("node1", config_path=wrong_leader_cfg)


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda p: p.update(quorum=2), "quorum = 3"),
        (lambda p: p.update(quorum=True), "quorum = 3"),
        (lambda p: p.update(quorum=3.0), "quorum = 3"),
        (lambda p: p.update(quorum="3"), "quorum = 3"),
        (lambda p: p["nodes"][0].update(port=True), "port must be an integer"),
        (lambda p: p["nodes"][0].update(port=8001.0), "port must be an integer"),
        (lambda p: p["nodes"][0].update(port="8001"), "port must be an integer"),
        (lambda p: p["nodes"][0].update(port=0), "port must be an integer"),
        (lambda p: p["nodes"][0].update(port=65536), "port must be an integer"),
        (lambda p: p["nodes"][1].update(port=8001), "Port conflict"),
        (lambda p: p["nodes"].pop(), "requires exactly 4 nodes"),
        (lambda p: p.update(chain_id="Invalid Chain"), "Invalid chain_id"),
    ],
)
def test_config_validation_rejects_invalid_topology_types_and_ranges(
    tmp_path: Path, mutator, match: str
):
    payload = _valid_nodes_payload()
    mutator(payload)
    cfg_file = _write_cfg(tmp_path, payload)
    with pytest.raises(ValueError, match=match):
        load_cluster_config(cfg_file, environ={})


def test_runtime_timeouts_priority_env_over_config_over_default():
    cfg_runtime = {
        "peer_request_timeout_s": 1.5,
        "proposal_timeout_s": 6.0,
        "stalled_probe_jitter_s": 0.0,
    }
    env = {
        "MINIVOTING_PEER_REQUEST_TIMEOUT_S": "2.5",
        "MINIVOTING_COMMIT_TIMEOUT_S": "3.5",
    }
    resolved = load_runtime_timeouts(cfg_runtime, environ=env)
    assert resolved.peer_request_timeout_s == 2.5
    assert resolved.proposal_timeout_s == 6.0
    assert resolved.prepare_timeout_s == DEFAULT_PREPARE_TIMEOUT_S
    assert resolved.commit_timeout_s == 3.5
    assert resolved.stalled_probe_interval_s == DEFAULT_STALLED_PROBE_INTERVAL_S
    assert resolved.stalled_probe_jitter_s == 0.0


@pytest.mark.parametrize(
    "cfg_runtime,env,match",
    [
        ({"peer_request_timeout_s": 0}, {}, "> 0"),
        ({"proposal_timeout_s": -1}, {}, "> 0"),
        ({"prepare_timeout_s": True}, {}, "boolean"),
        ({"stalled_probe_interval_s": 5.0, "stalled_probe_jitter_s": 5.0}, {}, "strictly less"),
        ({"stalled_probe_jitter_s": -0.1}, {}, ">= 0"),
        ({"unknown_key": 1.0}, {}, "Unknown key"),
        ({}, {"MINIVOTING_PEER_REQUEST_TIMEOUT_S": "nan"}, "> 0 and finite"),
        ({}, {"MINIVOTING_PEER_REQUEST_TIMEOUT_S": "inf"}, "> 0 and finite"),
        ({}, {"MINIVOTING_COMMIT_TIMEOUT_S": "abc"}, "Invalid number"),
    ],
)
def test_runtime_timeouts_rejects_invalid_values(cfg_runtime, env, match):
    with pytest.raises(ValueError, match=match):
        load_runtime_timeouts(cfg_runtime, environ=env)
