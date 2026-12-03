"""Tests for MiniVoting v1 API routing, strict HTTP wire guards, GET validation, and scaffold."""

import json

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.schemas import (
    MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
    MAX_TX_OR_VOTE_BODY_BYTES,
    MAX_UINT,
)

VALID_HASH = "a" * 64
VALID_SIG = "b" * 128


def _valid_tx_payload() -> dict:
    return {
        "protocol_version": 1,
        "chain_id": "minivoting-dev",
        "sender_public_key": VALID_HASH,
        "sender": VALID_HASH,
        "recipient": "c" * 64,
        "amount": 20,
        "nonce": 1,
        "tx_id": "d" * 64,
        "signature": VALID_SIG,
    }


def _valid_vote_payload(phase: str = "PREPARE") -> dict:
    return {
        "protocol_version": 1,
        "chain_id": "minivoting-dev",
        "height": 1,
        "view": 0,
        "phase": phase,
        "block_hash": VALID_HASH,
        "sender_id": "node2",
        "signature": VALID_SIG,
    }


def _valid_proposal_payload() -> dict:
    return {
        "protocol_version": 1,
        "chain_id": "minivoting-dev",
        "height": 1,
        "view": 0,
        "phase": "PROPOSE",
        "block_hash": VALID_HASH,
        "sender_id": "node1",
        "signature": VALID_SIG,
        "block": {
            "header": {
                "protocol_version": 1,
                "chain_id": "minivoting-dev",
                "height": 1,
                "prev_hash": "0" * 64,
                "proposer_id": "node1",
                "timestamp_ms": 1763784000000,
                "tx_list_hash": VALID_HASH,
                "state_hash": VALID_HASH,
            },
            "transactions": [_valid_tx_payload()],
            "block_hash": VALID_HASH,
        },
    }


@pytest.fixture(params=["node1", "node2", "node3", "node4"])
def client(request):
    return TestClient(create_app(request.param))


def test_all_nodes_mount_health_correctly_with_no_store_header(client):
    res = client.get("/health")
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-store"
    data = res.json()
    assert data["status"] == "ok"
    assert data["node_id"] in {"node1", "node2", "node3", "node4"}
    assert data["consensus_ready"] is False


def test_all_nodes_protect_unimplemented_ledger_and_consensus_endpoints(client):
    endpoints = [
        "/status",
        "/metrics",
        "/blocks",
        "/blocks?from_height=0&limit=20",
        f"/blocks?from_height={MAX_UINT}&limit=50",
        "/blocks/0",
        f"/blocks/{MAX_UINT}",
        f"/accounts/{VALID_HASH}",
        f"/transactions/{VALID_HASH}",
        "/consensus/proposal?height=1",
        f"/consensus/proposal?height={MAX_UINT}",
        "/consensus/status?height=1",
        "/consensus/1",
        f"/consensus/{MAX_UINT}",
    ]

    for path in endpoints:
        res = client.get(path)
        assert res.status_code == 503, f"{path} returned {res.status_code} instead of 503"
        assert res.headers.get("cache-control") == "no-store"
        assert res.json()["detail"]["code"] == "CONSENSUS_NOT_READY"


def test_static_consensus_routes_are_not_shadowed_by_dynamic_height_route():
    c = TestClient(create_app("node1"))
    for static_path in ["/consensus/proposal", "/consensus/status"]:
        res = c.get(static_path)
        assert res.status_code == 422
        body = res.json()
        assert body["detail"]["code"] == "INVALID_REQUEST"
        assert any(f["path"] == "height" for f in body["detail"]["fields"])

    for static_path in ["/consensus/proposal?height=1", "/consensus/status?height=1"]:
        res = c.get(static_path)
        assert res.status_code == 503
        assert res.json()["detail"]["code"] == "CONSENSUS_NOT_READY"


@pytest.mark.parametrize(
    "invalid_url",
    [
        # Block height path validation: negative, > MAX_UINT, +sign, float, non-numeric
        "/blocks/-1",
        f"/blocks/{MAX_UINT + 1}",
        "/blocks/+1",
        "/blocks/%2B1",
        "/blocks/1.0",
        "/blocks/abc",
        # Consensus height path validation: 0 forbidden, negative, > MAX_UINT, +sign, float
        "/consensus/0",
        "/consensus/-1",
        f"/consensus/{MAX_UINT + 1}",
        "/consensus/+1",
        "/consensus/1.0",
        # Consensus static query height validation
        "/consensus/proposal?height=0",
        "/consensus/proposal?height=-1",
        f"/consensus/proposal?height={MAX_UINT + 1}",
        "/consensus/proposal?height=%2B1",
        "/consensus/proposal?height=1.0",
        "/consensus/proposal?height=1&unexpected=1",
        "/consensus/status?height=0",
        "/consensus/status?height=%2B1",
        "/consensus/status?height=1.0",
        # Blocks pagination query validation
        "/blocks?limit=0",
        "/blocks?limit=51",
        "/blocks?limit=%2B20",
        "/blocks?limit=20.0",
        "/blocks?from_height=-1",
        f"/blocks?from_height={MAX_UINT + 1}",
        "/blocks?from_height=1.0",
        "/blocks?from_height=%2B1",
        "/blocks?unexpected=1",
        "/blocks?limit=10&limit=20",
        # Hash32 path validation for tx_id and address
        "/transactions/bad-id",
        f"/transactions/{'A' * 64}",
        f"/transactions/{'a' * 63}",
        "/accounts/bad-address",
        f"/accounts/{'A' * 64}",
        # Unexpected query parameters on zero-query GET routes
        "/health?unexpected=1",
        "/status?unexpected=1",
        "/metrics?unexpected=1",
        "/blocks/0?unexpected=1",
        f"/transactions/{VALID_HASH}?unexpected=1",
        f"/accounts/{VALID_HASH}?unexpected=1",
        "/consensus/1?unexpected=1",
    ],
)
def test_get_validation_rejects_out_of_contract_params(invalid_url: str):
    c = TestClient(create_app("node1"))
    res = c.get(invalid_url)
    assert res.status_code == 422, f"{invalid_url} returned {res.status_code}: {res.text}"
    body = res.json()
    assert body["detail"]["code"] == "INVALID_REQUEST"
    assert isinstance(body["detail"]["fields"], list)
    assert len(body["detail"]["fields"]) > 0


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/status",
        "/metrics",
        "/blocks",
        "/blocks/0",
        "/consensus/1",
        f"/transactions/{VALID_HASH}",
        f"/accounts/{VALID_HASH}",
    ],
)
def test_get_requests_with_body_are_rejected(path: str):
    c = TestClient(create_app("node1"))
    res = c.request("GET", path, content=b'{"unexpected":true}')
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "INVALID_REQUEST"


def test_post_rejects_negative_zero_and_float_tokens_before_handler():
    c = TestClient(create_app("node1"))
    headers = {"Content-Type": "application/json"}

    # Vote with "view": -0 must be rejected (422), NOT coerced to 0 and passed to 503 handler
    raw_vote_neg0 = json.dumps(_valid_vote_payload()).replace('"view": 0', '"view": -0')
    res_vote = c.post("/peer/prepare", content=raw_vote_neg0.encode("utf-8"), headers=headers)
    assert res_vote.status_code == 422
    assert res_vote.json()["detail"]["code"] == "INVALID_REQUEST"

    # Proposal with nested block.header.timestamp_ms = -0 must be rejected
    raw_prop_neg0 = json.dumps(_valid_proposal_payload()).replace(
        '"timestamp_ms": 1763784000000', '"timestamp_ms": -0'
    )
    res_prop = c.post("/peer/propose", content=raw_prop_neg0.encode("utf-8"), headers=headers)
    assert res_prop.status_code == 422
    assert res_prop.json()["detail"]["code"] == "INVALID_REQUEST"

    # Nested UInt with -0, float, or scientific notation must be rejected
    for bad_token in ["-0", "1.0", "1e0", "20.0", "2e1"]:
        raw_tx = json.dumps(_valid_tx_payload()).replace('"amount": 20', f'"amount": {bad_token}')
        res_tx = c.post("/transactions", content=raw_tx.encode("utf-8"), headers=headers)
        assert res_tx.status_code == 422, f"token {bad_token} returned {res_tx.status_code}"
        assert res_tx.json()["detail"]["code"] == "INVALID_REQUEST"

    # Strict boolean/float on Literal constants via HTTP must also be rejected (NOT 503)
    for bad_version in ["true", "false", "1.0", "1e0", '"1"']:
        raw_tx = json.dumps(_valid_tx_payload()).replace(
            '"protocol_version": 1', f'"protocol_version": {bad_version}'
        )
        res = c.post("/transactions", content=raw_tx.encode("utf-8"), headers=headers)
        assert res.status_code == 422, f"version={bad_version} returned {res.status_code}"
        assert res.json()["detail"]["code"] == "INVALID_REQUEST"

    for bad_view in ["false", "true", "0.0", "0e0", '"0"']:
        raw_vote = json.dumps(_valid_vote_payload()).replace('"view": 0', f'"view": {bad_view}')
        res = c.post("/peer/prepare", content=raw_vote.encode("utf-8"), headers=headers)
        assert res.status_code == 422, f"view={bad_view} returned {res.status_code}"
        assert res.json()["detail"]["code"] == "INVALID_REQUEST"

    # Valid integer payloads still reach the scaffold handler and return 503 CONSENSUS_NOT_READY
    res_valid_vote = c.post(
        "/peer/prepare",
        content=json.dumps(_valid_vote_payload()).encode("utf-8"),
        headers=headers,
    )
    assert res_valid_vote.status_code == 503
    assert res_valid_vote.json()["detail"]["code"] == "CONSENSUS_NOT_READY"

    res_valid_tx = c.post(
        "/transactions",
        content=json.dumps(_valid_tx_payload()).encode("utf-8"),
        headers=headers,
    )
    assert res_valid_tx.status_code == 503
    assert res_valid_tx.json()["detail"]["code"] == "CONSENSUS_NOT_READY"


def test_huge_integer_strings_return_422_never_500_across_path_query_and_json():
    """Regression: 5,000-digit ints must return 422 INVALID_REQUEST, never HTTP 500."""
    c = TestClient(create_app("node1"), raise_server_exceptions=False)
    headers = {"Content-Type": "application/json"}
    huge_digits = "9" * 5000

    # 1. Path parameters with 5,000 digits
    for url in [f"/blocks/{huge_digits}", f"/consensus/{huge_digits}"]:
        res = c.get(url)
        assert res.status_code == 422, f"{url} returned {res.status_code}"
        assert res.json()["detail"]["code"] == "INVALID_REQUEST"

    # 2. Query parameters with 5,000 digits
    for url in [
        f"/blocks?from_height={huge_digits}",
        f"/blocks?limit={huge_digits}",
        f"/consensus/proposal?height={huge_digits}",
        f"/consensus/status?height={huge_digits}",
    ]:
        res = c.get(url)
        assert res.status_code == 422, f"{url} returned {res.status_code}"
        assert res.json()["detail"]["code"] == "INVALID_REQUEST"

    # 3. Nested 5,000-digit JSON integer in POST /peer/propose (body ~6 KB < 512 KiB limit)
    raw_prop_huge = json.dumps(_valid_proposal_payload()).replace(
        '"amount": 20', f'"amount": {huge_digits}'
    )
    assert len(raw_prop_huge.encode("utf-8")) < MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES
    res_prop = c.post("/peer/propose", content=raw_prop_huge.encode("utf-8"), headers=headers)
    assert res_prop.status_code == 422
    assert res_prop.json()["detail"]["code"] == "INVALID_REQUEST"

    # Negative 5,000-digit integer in nested JSON header
    raw_prop_neg_huge = json.dumps(_valid_proposal_payload()).replace(
        '"timestamp_ms": 1763784000000', f'"timestamp_ms": -{huge_digits}'
    )
    res_neg = c.post("/peer/propose", content=raw_prop_neg_huge.encode("utf-8"), headers=headers)
    assert res_neg.status_code == 422
    assert res_neg.json()["detail"]["code"] == "INVALID_REQUEST"

    # MAX_UINT + 1 in JSON rejected with 422; MAX_UINT accepted to scaffold handler (503)
    raw_tx_overflow = json.dumps(_valid_tx_payload()).replace(
        '"amount": 20', f'"amount": {MAX_UINT + 1}'
    )
    res_overflow = c.post("/transactions", content=raw_tx_overflow.encode("utf-8"), headers=headers)
    assert res_overflow.status_code == 422
    assert res_overflow.json()["detail"]["code"] == "INVALID_REQUEST"

    raw_tx_max = json.dumps(_valid_tx_payload()).replace('"amount": 20', f'"amount": {MAX_UINT}')
    res_max = c.post("/transactions", content=raw_tx_max.encode("utf-8"), headers=headers)
    assert res_max.status_code == 503
    assert res_max.json()["detail"]["code"] == "CONSENSUS_NOT_READY"


def test_path_and_query_leading_zeros_and_uint_boundaries():
    c = TestClient(create_app("node1"), raise_server_exceptions=False)

    # Valid leading zeros & exact boundaries reach scaffold handler (503)
    for valid_url in [
        "/blocks/0",
        "/blocks/00",
        "/blocks/0001",
        f"/blocks/{'0' * 5000}1",
        f"/blocks/00{MAX_UINT}",
        "/blocks?from_height=00&limit=05",
        f"/blocks?from_height={'0' * 5000}",
        f"/blocks?from_height=00{MAX_UINT}&limit=050",
        "/consensus/0001",
        f"/consensus/00{MAX_UINT}",
        "/consensus/proposal?height=0001",
        "/consensus/status?height=0001",
    ]:
        res = c.get(valid_url)
        assert res.status_code == 503, f"{valid_url} returned {res.status_code}"
        assert res.json()["detail"]["code"] == "CONSENSUS_NOT_READY"

    # Leading zeros yielding out-of-range values are rejected with 422
    for invalid_url in [
        f"/blocks/00{MAX_UINT + 1}",
        "/consensus/00",
        "/consensus/proposal?height=00",
        "/consensus/status?height=00",
        "/blocks?limit=00",
        "/blocks?limit=051",
    ]:
        res = c.get(invalid_url)
        assert res.status_code == 422, f"{invalid_url} returned {res.status_code}"
        assert res.json()["detail"]["code"] == "INVALID_REQUEST"


def test_wire_guard_rejects_oversized_payloads_per_route():
    c = TestClient(create_app("node1"))

    oversized_small = b"{" + b" " * MAX_TX_OR_VOTE_BODY_BYTES + b"}"
    for route in ["/transactions", "/peer/prepare", "/peer/commit"]:
        res = c.post(
            route,
            content=oversized_small,
            headers={"Content-Type": "application/json"},
        )
        assert res.status_code == 413
        assert res.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

    oversized_large = b"{" + b" " * MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES + b"}"
    for route in ["/peer/propose", "/peer/finalized"]:
        res = c.post(
            route,
            content=oversized_large,
            headers={"Content-Type": "application/json"},
        )
        assert res.status_code == 413
        assert res.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"


def test_wire_guard_rejects_bad_content_encoding_and_media_type():
    c = TestClient(create_app("node1"))

    res_enc = c.post(
        "/transactions",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
    )
    assert res_enc.status_code == 415
    assert res_enc.json()["detail"]["code"] == "UNSUPPORTED_CONTENT_ENCODING"

    res_type = c.post(
        "/transactions",
        content=b"{}",
        headers={"Content-Type": "text/plain"},
    )
    assert res_type.status_code == 415
    assert res_type.json()["detail"]["code"] == "UNSUPPORTED_MEDIA_TYPE"


def test_wire_guard_rejects_duplicate_json_keys_bom_and_nan():
    c = TestClient(create_app("node1"))
    headers = {"Content-Type": "application/json"}

    res_dup = c.post("/peer/prepare", content=b'{"height":1,"height":2}', headers=headers)
    assert res_dup.status_code == 400
    assert res_dup.json()["detail"]["code"] == "MALFORMED_JSON"

    res_bom = c.post("/peer/prepare", content=b"\xef\xbb\xbf{}", headers=headers)
    assert res_bom.status_code == 400
    assert res_bom.json()["detail"]["code"] == "MALFORMED_JSON"

    res_nan = c.post("/peer/prepare", content=b'{"height":NaN}', headers=headers)
    assert res_nan.status_code == 400
    assert res_nan.json()["detail"]["code"] == "MALFORMED_JSON"


def test_validation_error_uses_standard_minivoting_v1_envelope():
    c = TestClient(create_app("node1"))
    res = c.post(
        "/peer/prepare",
        content=json.dumps({"protocol_version": 2}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 422
    body = res.json()
    assert body["detail"]["code"] == "INVALID_REQUEST"
    assert isinstance(body["detail"]["fields"], list)
    assert len(body["detail"]["fields"]) > 0


def test_openapi_schema_includes_all_v1_routes():
    c = TestClient(create_app("node1"))
    res = c.get("/openapi.json")
    assert res.status_code == 200
    paths = res.json()["paths"]

    expected_paths = [
        "/health",
        "/status",
        "/metrics",
        "/transactions",
        "/transactions/{tx_id}",
        "/accounts/{address}",
        "/blocks",
        "/blocks/{height}",
        "/consensus/proposal",
        "/consensus/status",
        "/consensus/{height}",
        "/peer/propose",
        "/peer/prepare",
        "/peer/commit",
        "/peer/finalized",
    ]
    for path in expected_paths:
        assert path in paths, f"Missing OpenAPI route: {path}"
