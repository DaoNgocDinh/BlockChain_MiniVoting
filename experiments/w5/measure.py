"""Signed open-loop HTTP workload, monotonic certificate observation and ledger audit."""

import asyncio
import random
from itertools import combinations
from time import monotonic_ns

import httpx

from src.consensus import ConsensusChainContext, verify_certificate, verify_proposal
from src.core.canonical import canonical_bytes, sha256_hex
from src.core.execution import ChainContext
from src.core.genesis import build_genesis
from src.core.keys import public_key_hex
from src.core.models import address_from_public_key
from src.core.primitives import NODE_IDS
from src.core.recovery import replay_chain
from src.core.signing import build_signed_transaction
from src.storage import NodeStorage

NS = 1_000_000_000
POLL = 0.025


def workload(chain_id, seed, count, batch):
    """Test-only identities. Every sender has exactly one transaction, even in a split."""

    def key(label):
        return sha256_hex(f"minivoting-w5-test-only/{seed}/{label}".encode())

    validators = {n: key(n) for n in NODE_IDS}
    wallets = [key(i) for i in range(count)]
    addresses = [address_from_public_key(public_key_hex(k)) for k in wallets]
    genesis = build_genesis(
        chain_id,
        {n: public_key_hex(k) for n, k in validators.items()},
        dict.fromkeys(addresses, 1000),
        max_transactions_per_block=batch,
    )
    rng = random.Random(seed)
    txs = [
        build_signed_transaction(
            k,
            chain_id=chain_id,
            nonce=1,
            recipient=addresses[(i + rng.randrange(1, count)) % count],
            amount=rng.randint(1, 25),
        )
        for i, k in enumerate(wallets)
    ]
    return genesis, validators, txs


def classify(status, code):
    if status in (400, 409, 413, 415, 422) and code in {
        "INVALID_SIGNATURE",
        "INVALID_SCHEMA",
        "NONCE_CONFLICT",
        "INSUFFICIENT_FUNDS",
        "INVALID_TRANSACTION",
        "INVALID_REQUEST",
        "CONTEXT_MISMATCH",
        "INVALID_AMOUNT",
        "MALFORMED_JSON",
        "INVALID_TX_ID",
        "PAYLOAD_TOO_LARGE",
    }:
        return "invalid_input"
    if status == 429 or code == "PENDING_CONFLICT":
        return "backpressure"
    return "system_error"


async def submit(client, url, tx, row, origin):
    body = canonical_bytes(tx)
    await asyncio.sleep(max(0, (origin + row["scheduled_ns"] - monotonic_ns()) / NS))
    row["sent_ns"] = monotonic_ns() - origin
    try:
        response = await client.post(
            url + "/transactions", content=body, headers={"Content-Type": "application/json"}
        )
        row.update(http=response.status_code, response_ns=monotonic_ns() - origin)
        data = response.json()
        if response.status_code in (200, 202):
            if (
                data["tx_id"] != tx["tx_id"]
                or data["observed_node_id"] != row["node"]
                or data["admission"] not in ("accepted", "already-known")
                or (response.status_code == 202 and data["status"] not in ("pending", "proposed"))
                or (response.status_code == 200 and data["status"] != "committed")
            ):
                raise ValueError("invalid receipt")
            row["admission"] = data["admission"]
        else:
            code = data.get("detail", {}).get("code", "HTTP_ERROR")
            row.update(error=code, category=classify(response.status_code, code))
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
        row.update(
            error=type(exc).__name__, category="system_error", response_ns=monotonic_ns() - origin
        )


def check_proof(data, context, height):
    block = verify_proposal(data["proposal"], context)["block"]
    if block["header"]["height"] != height:
        raise ValueError("wrong height")
    verify_certificate(
        data["certificate"], context, height=height, phase="COMMIT", block_hash=block["block_hash"]
    )
    return block


async def measure(client, urls, txs, rows, *, observer, start_height, context, origin, end_ns):
    """Do not wait for each tx before submitting the next. Read proofs in height order."""
    by_id = {r["tx_id"]: r for r in rows}
    errors = []
    observed = {}

    async def watch():
        height = start_height
        while monotonic_ns() - origin < end_ns and len(observed) < len(rows):
            try:
                response = await client.get(f"{urls[observer]}/blocks/{height}")
                seen = monotonic_ns() - origin
                if seen >= end_ns:
                    break
                if (
                    response.status_code == 404
                    and response.json()["detail"]["code"] == "BLOCK_NOT_FOUND"
                ):
                    await asyncio.sleep(POLL)
                    continue
                block = check_proof(response.raise_for_status().json(), context, height)
                for tx in block["transactions"]:
                    tid = tx["tx_id"]
                    if tid not in by_id or tid in observed or seen < by_id[tid]["sent_ns"]:
                        raise ValueError("unknown or duplicate transfer in observed block")
                    by_id[tid].update(
                        certificate_ns=seen, height=height, block_hash=block["block_hash"]
                    )
                    observed[tid] = height
                height += 1
            except httpx.HTTPError as exc:
                errors.append(type(exc).__name__)
                await asyncio.sleep(POLL)

    async with asyncio.TaskGroup() as group:
        group.create_task(watch())
        for tx, row in zip(txs, rows, strict=True):
            group.create_task(submit(client, urls[row["node"]], tx, row, origin))
    if errors:
        raise RuntimeError(f"{len(errors)} observer errors, first {errors[0]}")


def compare(histories):
    """Fork count is per unordered pair and common height, divergence per height."""
    forks = 0
    divergent = set()
    for left, right in combinations(histories, 2):
        for h, (a, b) in enumerate(zip(left, right, strict=False), 1):
            forks += a[0] != b[0]
            if a[1] != b[1]:
                divergent.add(h)
    return forks, len(divergent)


def audit(cluster, record, txs, ledgers):
    """Read stopped stores, validate every certificate and replay all committed blocks."""
    context = ChainContext.from_genesis_record(record)
    consensus = ConsensusChainContext.from_genesis_record(record)
    expected = {tx["tx_id"]: tx for tx in txs}
    histories = []
    applied = {}
    for node in NODE_IDS:
        storage = NodeStorage(cluster.get_node(node).db_path, chain_id=cluster.chain_id)
        snapshot = storage.load_snapshot()
        if storage.get_block_record(0).model_dump() != record:
            raise ValueError(f"{node} genesis mismatch")
        blocks = []
        history = []
        for h in range(1, snapshot.committed_height + 1):
            data = storage.get_block_record(h).model_dump()
            block = check_proof(data, consensus, h)
            for tx in block["transactions"]:
                if expected.get(tx["tx_id"]) != tx:
                    raise ValueError(f"{node} unexpected transaction")
                if node == "node1":
                    applied[tx["tx_id"]] = (h, block["block_hash"])
            blocks.append(block)
            history.append((block["block_hash"], block["header"]["state_hash"]))
            ledgers.append(
                dict(
                    node=node,
                    height=h,
                    block_hash=block["block_hash"],
                    state_hash=block["header"]["state_hash"],
                    size=len(block["transactions"]),
                    signers="+".join(sorted(data["certificate"]["signatures"])),
                )
            )
        histories.append(history)
        replay = replay_chain(
            blocks,
            context,
            expected_height=snapshot.committed_height,
            expected_tip_hash=snapshot.tip_hash,
            expected_state_hash=snapshot.state_hash,
        )
        if [dict(a) for a in replay.snapshot.accounts] != [
            snapshot.accounts[key].model_dump() for key in sorted(snapshot.accounts)
        ]:
            raise ValueError(f"{node} replay accounts mismatch")
    forks, divergence = compare(histories)
    return applied, dict(
        fork_pairs=forks,
        state_divergence=divergence,
        converged=all(h == histories[0] for h in histories),
    )
