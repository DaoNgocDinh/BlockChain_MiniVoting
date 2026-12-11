"""Cross-module compatibility with docs/fixtures/wire-v1.json, including T01."""

import copy
import json
import random
from pathlib import Path

import pytest

from src.core.canonical import canonical_bytes, parse_strict_json, sha256_hex, signing_bytes
from src.core.genesis import validate_genesis_record
from src.core.models import (
    compute_block_hash,
    compute_state_hash,
    compute_tx_id,
    signed_context,
    tx_fields,
    validate_block_shape,
    validate_transaction,
)
from src.core.primitives import ValidationError

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"


@pytest.fixture(scope="module")
def fixture():
    return parse_strict_json(FIXTURE_PATH.read_bytes())


def _shuffle_keys(value, rng):
    """Recursively rebuild dicts with random key order (arrays keep their order)."""
    if isinstance(value, dict):
        items = list(value.items())
        rng.shuffle(items)
        return {key: _shuffle_keys(item, rng) for key, item in items}
    if isinstance(value, list):
        return [_shuffle_keys(item, rng) for item in value]
    return value


def test_t01_key_order_does_not_change_canonical_bytes_or_hash(fixture):
    rng = random.Random(20261129)
    targets = [
        fixture["genesis_record"]["genesis"],
        fixture["transaction"],
        fixture["finalized_block"]["proposal"]["block"],
    ]
    for original in targets:
        expected = canonical_bytes(original)
        for _ in range(20):
            shuffled = _shuffle_keys(copy.deepcopy(original), rng)
            assert canonical_bytes(shuffled) == expected
            assert sha256_hex(canonical_bytes(shuffled)) == sha256_hex(expected)


def test_t01_whitespace_and_key_order_in_raw_json_are_irrelevant(fixture):
    tx = fixture["transaction"]
    pretty = json.dumps(dict(reversed(list(tx.items()))), indent=4).encode()
    assert canonical_bytes(parse_strict_json(pretty)) == canonical_bytes(tx)


def test_array_order_is_preserved(fixture):
    accounts = fixture["post_state"]
    assert canonical_bytes(accounts) != canonical_bytes(list(reversed(accounts)))


def test_genesis_record_hash_matches_fixture(fixture):
    record = validate_genesis_record(fixture["genesis_record"])
    assert record["genesis_hash"] == fixture["genesis_record"]["genesis_hash"]


def test_transaction_canonical_bytes_and_tx_id_match_fixture(fixture):
    tx = fixture["transaction"]
    expected = fixture["expected"]["txn_unsigned_canonical_utf8"].encode()
    assert canonical_bytes(tx_fields(tx)) == expected
    assert compute_tx_id(tx) == tx["tx_id"]
    validate_transaction(tx, fixture["genesis_record"]["genesis"]["chain_id"])


def test_signing_bytes_match_fixture_for_every_domain(fixture):
    expected = fixture["expected"]
    proposal = fixture["finalized_block"]["proposal"]
    prepare = next(v for v in fixture["prepare_votes"] if v["sender_id"] == "node2")
    commit = next(v for v in fixture["commit_votes"] if v["sender_id"] == "node2")
    tx = fixture["transaction"]
    assert signing_bytes("TX", tx_fields(tx)).hex() == expected["tx_signing_bytes_hex"]
    assert (
        signing_bytes("PROPOSE", signed_context(proposal)).hex()
        == expected["proposal_signing_bytes_hex"]
    )
    assert (
        signing_bytes("PREPARE", signed_context(prepare)).hex()
        == expected["prepare_node2_signing_bytes_hex"]
    )
    assert (
        signing_bytes("COMMIT", signed_context(commit)).hex()
        == expected["commit_node2_signing_bytes_hex"]
    )


def test_proposal_projection_excludes_block_and_signature(fixture):
    proposal = fixture["finalized_block"]["proposal"]
    context = signed_context(proposal)
    assert "block" not in context and "signature" not in context
    assert len(context) == 7


def test_block_hashes_and_post_state_match_fixture(fixture):
    block = fixture["finalized_block"]["proposal"]["block"]
    validated = validate_block_shape(block, chain_id=block["header"]["chain_id"])
    assert compute_block_hash(validated["header"]) == block["block_hash"]
    expected_header = fixture["expected"]["block_header_canonical_utf8"].encode()
    assert canonical_bytes(block["header"]) == expected_header
    expected_state = fixture["expected"]["post_state_canonical_utf8"].encode()
    assert canonical_bytes(fixture["post_state"]) == expected_state
    assert compute_state_hash(fixture["post_state"]) == block["header"]["state_hash"]


def test_tampered_block_attachment_is_rejected(fixture):
    block = copy.deepcopy(fixture["finalized_block"]["proposal"]["block"])
    block["transactions"][0]["amount"] = 21
    with pytest.raises(ValidationError) as exc:
        validate_block_shape(block)
    assert exc.value.code == "TX_ID_MISMATCH"


def test_tampered_header_breaks_block_hash(fixture):
    block = copy.deepcopy(fixture["finalized_block"]["proposal"]["block"])
    block["header"]["timestamp_ms"] += 1
    with pytest.raises(ValidationError) as exc:
        validate_block_shape(block)
    assert exc.value.code == "BLOCK_HASH_MISMATCH"
