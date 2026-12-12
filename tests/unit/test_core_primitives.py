"""Strict JSON parsing and primitive type rules (wire-models section 1)."""

import copy
import json
from pathlib import Path

import pytest

from src.core.canonical import canonical_bytes, parse_strict_json, signing_bytes
from src.core.models import signed_context, validate_transaction
from src.core.primitives import MAX_UINT, ValidationError

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"


@pytest.fixture
def tx():
    return copy.deepcopy(parse_strict_json(FIXTURE_PATH.read_bytes())["transaction"])


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b'{"a":1,"a":2}', "DUPLICATE_KEY"),
        (b'{"a":1,"\\u0061":2}', "DUPLICATE_KEY"),
        (b'{"a":1.5}', "INVALID_INTEGER"),
        (b'{"a":1e3}', "INVALID_INTEGER"),
        (b'{"a":-0}', "INVALID_INTEGER"),
        (b'{"a":NaN}', "INVALID_JSON"),
        (b'{"a":Infinity}', "INVALID_JSON"),
        (b"\xef\xbb\xbf{}", "INVALID_JSON"),
        (b'{"a":"\xff"}', "INVALID_JSON"),
        (b"{} {}", "INVALID_JSON"),
    ],
)
def test_strict_parser_rejects_ambiguous_json(raw, code):
    with pytest.raises(ValidationError) as exc:
        parse_strict_json(raw)
    assert exc.value.code == code


def test_canonical_bytes_has_no_whitespace_and_sorted_keys():
    assert canonical_bytes({"b": 1, "a": [2, 1], "c": {"z": 0, "y": "x"}}) == (
        b'{"a":[2,1],"b":1,"c":{"y":"x","z":0}}'
    )


@pytest.mark.parametrize("value", [1.0, None, {"a": None}, [float("nan")]])
def test_canonical_bytes_rejects_non_wire_values(value):
    with pytest.raises(ValidationError):
        canonical_bytes(value)


def test_unknown_signing_domain_is_rejected():
    with pytest.raises(ValidationError) as exc:
        signing_bytes("VOTE", {})
    assert exc.value.code == "INVALID_DOMAIN"


def test_signing_domains_produce_distinct_bytes():
    fields = {"a": 1}
    produced = {signing_bytes(d, fields) for d in ("TX", "PROPOSE", "PREPARE", "COMMIT")}
    assert len(produced) == 4


@pytest.mark.parametrize("amount", [0, -1, 1.5, True, MAX_UINT + 1, "20"])
def test_transaction_rejects_invalid_amount(tx, amount):
    tx["amount"] = amount
    with pytest.raises(ValidationError):
        validate_transaction(tx)


@pytest.mark.parametrize("nonce", [0, -1, False, 2.0])
def test_transaction_rejects_invalid_nonce(tx, nonce):
    tx["nonce"] = nonce
    with pytest.raises(ValidationError):
        validate_transaction(tx)


def test_transaction_rejects_extra_and_missing_fields(tx):
    with pytest.raises(ValidationError):
        validate_transaction({**tx, "fee": 1})
    tx.pop("signature")
    with pytest.raises(ValidationError):
        validate_transaction(tx)


def test_transaction_rejects_wrong_chain(tx):
    with pytest.raises(ValidationError) as exc:
        validate_transaction(tx, chain_id="other-chain")
    assert exc.value.code == "WRONG_CHAIN"


def test_transaction_rejects_sender_not_derived_from_public_key(tx):
    tx["sender"] = "f" * 64
    with pytest.raises(ValidationError) as exc:
        validate_transaction(tx)
    assert exc.value.code == "SENDER_MISMATCH"


@pytest.mark.parametrize("bad", ["ABC" + "0" * 61, "0x" + "0" * 62, "0" * 63])
def test_hex_fields_must_be_64_lowercase_chars(tx, bad):
    tx["recipient"] = bad
    with pytest.raises(ValidationError) as exc:
        validate_transaction(tx)
    assert exc.value.code == "INVALID_HEX"


def test_parsed_fixture_roundtrips_through_strict_parser():
    data = parse_strict_json(FIXTURE_PATH.read_bytes())
    assert parse_strict_json(json.dumps(data).encode()) == data


@pytest.mark.parametrize("bad_input", [None, "not-a-dict", ["list"], 123, {"protocol_version": 1}])
def test_signed_context_rejects_non_mapping_or_missing_fields(bad_input):
    with pytest.raises(ValidationError) as exc:
        signed_context(bad_input)
    assert exc.value.code == "INVALID_SCHEMA"
