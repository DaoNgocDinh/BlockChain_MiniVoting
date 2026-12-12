"""Genesis rules, dev genesis generation and four-node hash agreement."""

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from src.core.canonical import parse_strict_json
from src.core.dev_genesis import generate_dev_genesis
from src.core.genesis import (
    check_node_key_matches,
    load_genesis_record,
    validate_genesis,
    validate_genesis_record,
)
from src.core.keys import public_key_hex
from src.core.primitives import MAX_UINT, NODE_IDS, ValidationError

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "docs" / "fixtures" / "wire-v1.json"


@pytest.fixture
def genesis():
    data = parse_strict_json(FIXTURE_PATH.read_bytes())
    return copy.deepcopy(data["genesis_record"]["genesis"])


@pytest.fixture
def project(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "nodes.json", tmp_path / "config" / "nodes.json")
    return tmp_path


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda g: g.update(height=1), "INVALID_GENESIS"),
        (lambda g: g.update(prev_hash="1" * 64), "INVALID_GENESIS"),
        (lambda g: g.update(leader_id="node2"), "INVALID_GENESIS"),
        (lambda g: g.update(quorum=2), "INVALID_GENESIS"),
        (lambda g: g["validators"].pop(), "INVALID_GENESIS"),
        (lambda g: g["validators"].reverse(), "INVALID_GENESIS"),
        (
            lambda g: g["validators"][1].update(public_key=g["validators"][0]["public_key"]),
            "INVALID_GENESIS",
        ),
        (lambda g: g["accounts"].reverse(), "INVALID_ACCOUNT_ORDER"),
        (lambda g: g["accounts"][0].update(nonce=1), "INVALID_GENESIS"),
        (lambda g: g.update(max_block_bytes=262_145), "INVALID_GENESIS"),
        (lambda g: g.update(max_transactions_per_block=129), "INVALID_GENESIS"),
        (lambda g: g.update(protocol_version=2), "UNSUPPORTED_VERSION"),
        (lambda g: g.update(chain_id="Bad Chain"), "INVALID_CHAIN_ID"),
        (lambda g: g.update(extra=1), "INVALID_SCHEMA"),
    ],
)
def test_invalid_genesis_is_rejected(genesis, mutate, code):
    mutate(genesis)
    with pytest.raises(ValidationError) as exc:
        validate_genesis(genesis)
    assert exc.value.code == code


def test_total_supply_cannot_exceed_max_uint(genesis):
    genesis["accounts"][0]["balance"] = MAX_UINT
    genesis["accounts"][1]["balance"] = 1
    with pytest.raises(ValidationError):
        validate_genesis(genesis)


def test_tampered_genesis_record_and_untrusted_hash_are_rejected(genesis):
    record = {"genesis": genesis, "genesis_hash": "0" * 64}
    with pytest.raises(ValidationError) as exc:
        validate_genesis_record(record)
    assert exc.value.code == "GENESIS_HASH_MISMATCH"
    data = parse_strict_json(FIXTURE_PATH.read_bytes())["genesis_record"]
    with pytest.raises(ValidationError) as exc:
        validate_genesis_record(data, trusted_hash="1" * 64)
    assert exc.value.code == "UNTRUSTED_GENESIS"


def test_four_nodes_load_the_same_genesis_hash(project):
    record = generate_dev_genesis(project)
    path = project / "config" / "genesis.json"
    trusted = (project / "config" / "genesis.sha256").read_text().strip()
    hashes = {node: load_genesis_record(path, trusted)["genesis_hash"] for node in NODE_IDS}
    assert set(hashes.values()) == {record["genesis_hash"]}


def test_each_node_key_matches_registry_and_keys_are_distinct(project):
    record = generate_dev_genesis(project)
    for node in NODE_IDS:
        private_hex = (project / "keys" / f"{node}.key").read_text().strip()
        check_node_key_matches(record["genesis"], node, public_key_hex(private_hex))
    other = (project / "keys" / "node2.key").read_text().strip()
    with pytest.raises(ValidationError) as exc:
        check_node_key_matches(record["genesis"], "node1", public_key_hex(other))
    assert exc.value.code == "KEY_MISMATCH"


def test_regeneration_reuses_existing_keys(project):
    first = generate_dev_genesis(project)
    second = generate_dev_genesis(project)
    assert first["genesis_hash"] == second["genesis_hash"]


def test_tv3_placeholder_key_file_is_replaced(project):
    key_file = project / "keys" / "node1.key"
    key_file.parent.mkdir()
    key_file.write_text("# Dev key placeholder for node1. Replaced during genesis generation.\n")
    generate_dev_genesis(project)
    assert len(key_file.read_text().strip()) == 64


def test_public_genesis_contains_no_private_key(project):
    generate_dev_genesis(project)
    text = (project / "config" / "genesis.json").read_text()
    for key_file in (project / "keys").rglob("*.key"):
        assert key_file.read_text().strip() not in text


def test_generated_genesis_and_keys_are_git_ignored():
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("git checkout not available")
    paths = ["config/genesis.json", "config/genesis.sha256", "keys/node1.key"]
    result = subprocess.run(
        ["git", "check-ignore", *paths], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert sorted(result.stdout.split()) == sorted(paths)


def test_generated_record_is_strict_json(project):
    generate_dev_genesis(project)
    raw = (project / "config" / "genesis.json").read_bytes()
    assert parse_strict_json(raw) == json.loads(raw)
