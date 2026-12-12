"""Opt-in TV4 W3 smoke test against an isolated four-node loopback cluster.

Set MINIVOTING_W3_TX_FILE to a fresh wallet-signed transaction JSON for the
running cluster. The test submits the transaction and verifies a duplicate retry.
"""

import os
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from src.consensus import ConsensusChainContext, verify_certificate, verify_proposal
from src.core.canonical import parse_strict_json, signing_bytes
from src.core.genesis import validate_genesis_record
from src.core.models import (
    tx_fields,
    validate_account_state,
    validate_block_shape,
    validate_transaction,
)

NODE_URLS = {f"node{i}": f"http://127.0.0.1:{8000 + i}" for i in range(1, 5)}
LEADER = "node1"
MAX_TX_BYTES = 4 * 1024
MAX_INITIAL_HEIGHT = 100
COMMIT_TIMEOUT_S = 30


def _json(
    client: httpx.Client,
    node: str,
    path: str,
    *,
    body: bytes | None = None,
    expected: int = 200,
) -> dict[str, Any]:
    url = NODE_URLS[node] + path
    if body is None:
        response = client.get(url)
    else:
        response = client.post(url, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == expected, (
        f"{node} {response.request.method} {path}: expected HTTP {expected}, "
        f"received {response.status_code}"
    )
    payload = parse_strict_json(response.content)
    assert isinstance(payload, dict), f"{node} {path}: expected a JSON object"
    return payload


def _lookup(client: httpx.Client, node: str, tx_id: str) -> dict[str, Any]:
    lookup = _json(client, node, f"/transactions/{tx_id}")
    assert lookup["tx_id"] == tx_id and lookup["observed_node_id"] == node
    return lookup


def _await_commit(client: httpx.Client, tx_id: str) -> tuple[int, str]:
    deadline = monotonic() + COMMIT_TIMEOUT_S
    states = {}
    while monotonic() < deadline:
        lookups = {node: _lookup(client, node, tx_id) for node in NODE_URLS}
        states = {node: lookup["status"] for node, lookup in lookups.items()}
        for node, state in states.items():
            assert state in {"local-unknown", "pending", "proposed", "committed"}, (
                f"{node} returned {state}: {lookups[node]['reason']}"
            )
        committed = {
            (lookup["height"], lookup["block_hash"])
            for lookup in lookups.values()
            if lookup["status"] == "committed"
        }
        assert len(committed) <= 1, f"Nodes committed the transaction in different blocks: {states}"
        if all(state == "committed" for state in states.values()):
            return committed.pop()
        sleep(0.25)
    pytest.fail(f"Transaction {tx_id} did not commit within {COMMIT_TIMEOUT_S}s: {states}")


def _account_views(
    client: httpx.Client, addresses: set[str], *, height: int, tip_hash: str
) -> dict[str, dict[str, Any]]:
    agreed = {}
    for address in sorted(addresses):
        for node in NODE_URLS:
            view = _json(client, node, f"/accounts/{address}")
            assert (view["committed_height"], view["tip_hash"]) == (height, tip_hash), (
                f"{node} returned a different snapshot for {address}"
            )
            account = validate_account_state(view["account"])
            assert account["address"] == address
            reference = agreed.setdefault(address, account)
            assert account == reference, f"{node} returned different balance or nonce for {address}"
    return agreed


def _check_decision(
    client: httpx.Client, node: str, context: ConsensusChainContext, height: int, block_hash: str
) -> None:
    view = _json(client, node, f"/consensus/{height}")
    round_status = view["round"]
    assert (round_status["node_id"], round_status["height"]) == (node, height)
    assert (round_status["consensus_state"], round_status["phase"]) == ("DECIDED", "COMMIT")
    certificate = verify_certificate(
        view["certificate"], context, height=height, phase="COMMIT", block_hash=block_hash
    )
    assert view["commit_voter_ids"] == sorted(certificate["signatures"])
    assert round_status["commit_count"] == len(certificate["signatures"])


def _check_shared_chain(
    client: httpx.Client,
    context: ConsensusChainContext,
    *,
    height: int,
    block_hash: str,
    base_hash: str,
    transaction: dict[str, Any],
) -> None:
    parent_hash = context.genesis_hash
    for current in range(1, height + 1):
        digests = set()
        for node in NODE_URLS:
            finalized = _json(client, node, f"/blocks/{current}")
            proposal = verify_proposal(finalized["proposal"], context)
            block = validate_block_shape(
                proposal["block"],
                chain_id=context.chain_id,
                max_transactions=context.max_transactions_per_block,
                max_block_bytes=context.max_block_bytes,
            )
            header = block["header"]
            assert header["height"] == current and header["prev_hash"] == parent_hash
            verify_certificate(
                finalized["certificate"],
                context,
                height=current,
                phase="COMMIT",
                block_hash=block["block_hash"],
            )
            digests.add((block["block_hash"], header["state_hash"]))
            if current == height:
                assert parent_hash == base_hash
                assert block["transactions"].count(transaction) == 1
                _check_decision(client, node, context, current, block_hash)
        assert len(digests) == 1, f"Four nodes differ at shared height {current}"
        parent_hash, _ = digests.pop()
    assert parent_hash == block_hash


def test_tv4_w3_live_four_node_commit() -> None:
    tx_path = os.environ.get("MINIVOTING_W3_TX_FILE")
    if not tx_path:
        pytest.skip("Set MINIVOTING_W3_TX_FILE to opt in to the live smoke test")

    # Read only a bounded public Transaction payload and validate it before sending anything.
    with Path(tx_path).open("rb") as file:
        tx_bytes = file.read(MAX_TX_BYTES + 1)
    assert 0 < len(tx_bytes) <= MAX_TX_BYTES, "Expected wallet-signed Transaction JSON up to 4 KiB"
    transaction = validate_transaction(parse_strict_json(tx_bytes))
    sender, recipient, tx_id = transaction["sender"], transaction["recipient"], transaction["tx_id"]
    public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(transaction["sender_public_key"]))
    public_key.verify(
        bytes.fromhex(transaction["signature"]), signing_bytes("TX", tx_fields(transaction))
    )

    with httpx.Client(timeout=2.0, trust_env=False, follow_redirects=False) as client:
        genesis = validate_genesis_record(_json(client, LEADER, "/blocks/0"))
        context = ConsensusChainContext.from_genesis_record(genesis)
        assert context.leader_id == LEADER and set(context.validators) == set(NODE_URLS)
        assert context.quorum == 3 and context.chain_id == transaction["chain_id"]
        for node in NODE_URLS:
            health = _json(client, node, "/health")
            assert health["node_id"] == node and health["consensus_ready"] is True
            assert validate_genesis_record(_json(client, node, "/blocks/0")) == genesis

        tips = set()
        for node in NODE_URLS:
            status = _json(client, node, "/status")
            assert status["node_id"] == node and status["sync_state"] == "SYNCED"
            assert status["chain_id"] == context.chain_id
            tips.add((status["committed_height"], status["tip_hash"]))
            assert _lookup(client, node, tx_id)["status"] == "local-unknown", (
                f"Use a fresh transaction for each run. {node} already knows {tx_id}"
            )
        assert len(tips) == 1, "Start from a shared committed tip on all four nodes"
        base_height, base_hash = tips.pop()
        assert 0 <= base_height <= MAX_INITIAL_HEIGHT, "Use a fresh demo ledger up to height 100"
        addresses = {sender, recipient}
        before = _account_views(client, addresses, height=base_height, tip_hash=base_hash)
        assert before[sender]["nonce"] + 1 == transaction["nonce"]
        assert before[sender]["balance"] >= transaction["amount"]

        receipt = _json(client, LEADER, "/transactions", body=tx_bytes, expected=202)
        assert receipt["tx_id"] == tx_id and receipt["observed_node_id"] == LEADER
        assert receipt["admission"] == "accepted" and receipt["status"] in {"pending", "proposed"}

        height, block_hash = _await_commit(client, tx_id)
        assert height == base_height + 1, "Run with no concurrent transactions or other workloads"
        _check_shared_chain(
            client,
            context,
            height=height,
            block_hash=block_hash,
            base_hash=base_hash,
            transaction=transaction,
        )
        after = _account_views(client, addresses, height=height, tip_hash=block_hash)
        for address in addresses:
            delta = transaction["amount"] * (int(address == recipient) - int(address == sender))
            assert after[address]["balance"] == before[address]["balance"] + delta
            assert after[address]["nonce"] == before[address]["nonce"] + int(address == sender)

        duplicate = _json(client, LEADER, "/transactions", body=tx_bytes)
        assert duplicate["tx_id"] == tx_id and duplicate["observed_node_id"] == LEADER
        assert duplicate["admission"] == "already-known" and duplicate["status"] == "committed"
        assert _account_views(client, addresses, height=height, tip_hash=block_hash) == after
