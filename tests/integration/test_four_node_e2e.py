"""End-to-end 4-node integration tests for MiniVoting Issue #11 ([TV3][W3]).

Spawns real Uvicorn validator processes using `src.api.app:app` with
`MINIVOTING_LIVE_MODE=1` and isolated SQLite DBs + Ed25519 keys per node to verify:
- 4-node leader & follower transaction submission, forwarding, 3/4 COMMIT, and
  identical blocks/state/balances/nonces across all four nodes.
- Retry/idempotency (T05/T11): re-submitting a committed tx returns HTTP 200
  already-known/committed with zero double-apply and unchanged metrics.
- Quorum 3/4 progress when 1 follower is offline (T18).
- Below-quorum accepted != committed distinction and PENDING_CONFLICT (T28).
- Startup fail-fast guards (placeholder key, tampered genesis.sha256) and
  SAFETY_HALT 503 behavior with GET /metrics remaining readable.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.runtime import NodeRuntime
from src.consensus import ConsensusChainContext, ConsensusState, verify_certificate, verify_proposal
from src.core.canonical import canonical_bytes
from src.core.dev_genesis import generate_dev_genesis
from src.core.keys import public_key_hex
from src.core.models import address_from_public_key
from src.core.signing import build_signed_transaction

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NODE_IDS = ("node1", "node2", "node3", "node4")


def _reserve_free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    return ports


def _setup_temp_cluster(
    tmp_path: Path,
    *,
    chain_id: str = "minivoting-w3-e2e",
) -> dict[str, Any]:
    ports = dict(zip(NODE_IDS, _reserve_free_ports(4), strict=True))
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    nodes_json = {
        "chain_id": chain_id,
        "leader_id": "node1",
        "quorum": 3,
        "genesis_status": "generated",
        "nodes": [
            {
                "id": nid,
                "host": "127.0.0.1",
                "port": ports[nid],
                "data_dir": f"data/{nid}",
                "key_path": f"keys/{nid}.key",
            }
            for nid in NODE_IDS
        ],
    }
    config_path = config_dir / "nodes.json"
    config_path.write_text(json.dumps(nodes_json, indent=2) + "\n", encoding="utf-8")

    genesis_record = generate_dev_genesis(tmp_path)
    genesis_path = config_dir / "genesis.json"

    wallets: dict[str, tuple[str, str]] = {}
    for name in ("alice", "bob", "carol"):
        priv = (tmp_path / "keys" / "wallets" / f"{name}.key").read_text(encoding="utf-8").strip()
        addr = address_from_public_key(public_key_hex(priv))
        wallets[name] = (priv, addr)

    return {
        "chain_id": chain_id,
        "ports": ports,
        "urls": {nid: f"http://127.0.0.1:{ports[nid]}" for nid in NODE_IDS},
        "config_path": config_path,
        "genesis_path": genesis_path,
        "genesis_record": genesis_record,
        "wallets": wallets,
    }


def _spawn_live_nodes(
    env_cfg: dict[str, Any],
    node_ids: tuple[str, ...],
) -> list[subprocess.Popen[str]]:
    procs: list[subprocess.Popen[str]] = []
    for nid in node_ids:
        child_env = os.environ.copy()
        child_env["NODE_ID"] = nid
        child_env["MINIVOTING_LIVE_MODE"] = "1"
        child_env["MINIVOTING_CONFIG_PATH"] = str(env_cfg["config_path"])
        child_env["MINIVOTING_GENESIS_PATH"] = str(env_cfg["genesis_path"])
        child_env["MINIVOTING_PEER_REQUEST_TIMEOUT_S"] = "1.0"
        child_env["MINIVOTING_PROPOSAL_TIMEOUT_S"] = "1.0"
        child_env["MINIVOTING_PREPARE_TIMEOUT_S"] = "0.4"
        child_env["MINIVOTING_COMMIT_TIMEOUT_S"] = "0.4"
        child_env["MINIVOTING_STALLED_PROBE_INTERVAL_S"] = "1.5"
        child_env["MINIVOTING_STALLED_PROBE_JITTER_S"] = "0.2"
        child_env["PYTHONPATH"] = str(PROJECT_ROOT)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "src.api.app:app",
                "--app-dir",
                str(PROJECT_ROOT),
                "--host",
                "127.0.0.1",
                "--port",
                str(env_cfg["ports"][nid]),
                "--log-level",
                "warning",
            ],
            cwd=str(PROJECT_ROOT),
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        procs.append(proc)
    return procs


def _terminate_procs(procs: list[subprocess.Popen[str]]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)


def _wait_ready(
    client: httpx.Client,
    urls: dict[str, str],
    node_ids: tuple[str, ...],
    procs: list[subprocess.Popen[str]],
    *,
    timeout_s: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for nid, proc in zip(node_ids, procs, strict=True):
            rc = proc.poll()
            if rc is not None:
                out, err = proc.communicate(timeout=2.0)
                raise AssertionError(
                    f"Node {nid} exited early with code {rc}\nSTDOUT:\n{out}\nSTDERR:\n{err}"
                )
        all_ok = True
        for nid in node_ids:
            try:
                resp = client.get(f"{urls[nid]}/health")
                if resp.status_code != 200:
                    all_ok = False
                    break
                body = resp.json()
                if body.get("node_id") != nid or body.get("consensus_ready") is not True:
                    all_ok = False
                    break
            except httpx.HTTPError:
                all_ok = False
                break
        if all_ok:
            return
        time.sleep(0.15)
    raise AssertionError(f"Nodes {node_ids} did not become consensus_ready within {timeout_s}s")


def _wait_tx_committed(
    client: httpx.Client,
    urls: dict[str, str],
    node_ids: tuple[str, ...],
    tx_id: str,
    *,
    timeout_s: float = 15.0,
) -> tuple[int, str]:
    deadline = time.monotonic() + timeout_s
    last_states: dict[str, Any] = {}
    while time.monotonic() < deadline:
        lookups = {}
        for nid in node_ids:
            resp = client.get(f"{urls[nid]}/transactions/{tx_id}")
            assert resp.status_code == 200
            lookups[nid] = resp.json()
        last_states = {nid: body["status"] for nid, body in lookups.items()}
        if all(status == "committed" for status in last_states.values()):
            pairs = {(body["height"], body["block_hash"]) for body in lookups.values()}
            assert len(pairs) == 1, f"Nodes committed tx at different blocks: {lookups}"
            return pairs.pop()
        time.sleep(0.15)
    raise AssertionError(f"tx {tx_id} did not commit across {node_ids} in time: {last_states}")


def test_four_real_processes_leader_and_follower_e2e_commit_and_idempotency(tmp_path: Path) -> None:
    env_cfg = _setup_temp_cluster(tmp_path, chain_id="minivoting-w3-e2e-full")
    urls = env_cfg["urls"]
    alice_priv, alice_addr = env_cfg["wallets"]["alice"]
    bob_priv, bob_addr = env_cfg["wallets"]["bob"]
    carol_priv, carol_addr = env_cfg["wallets"]["carol"]
    ctx = ConsensusChainContext.from_genesis_record(env_cfg["genesis_record"])

    procs = _spawn_live_nodes(env_cfg, NODE_IDS)
    try:
        with httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
            _wait_ready(client, urls, NODE_IDS, procs)

            # Verify identical genesis and initial status on all 4 nodes.
            for nid in NODE_IDS:
                st = client.get(f"{urls[nid]}/status")
                assert st.status_code == 200
                st_body = st.json()
                assert st_body["node_id"] == nid
                assert st_body["committed_height"] == 0
                assert st_body["tip_hash"] == env_cfg["genesis_record"]["genesis_hash"]
                assert st_body["sync_state"] == "SYNCED"

                b0 = client.get(f"{urls[nid]}/blocks/0")
                assert b0.status_code == 200
                assert b0.json() == env_cfg["genesis_record"]

            # --- Height 1: submit signed tx1 directly to leader (node1) ---
            tx1 = build_signed_transaction(
                alice_priv,
                chain_id=env_cfg["chain_id"],
                recipient=bob_addr,
                amount=25,
                nonce=1,
            )
            tx1_bytes = canonical_bytes(tx1)

            for nid in NODE_IDS:
                pre = client.get(f"{urls[nid]}/transactions/{tx1['tx_id']}")
                assert pre.status_code == 200
                assert pre.json()["status"] == "local-unknown"

            sub1 = client.post(
                f"{urls['node1']}/transactions",
                content=tx1_bytes,
                headers={"Content-Type": "application/json"},
            )
            assert sub1.status_code == 202
            sub1_body = sub1.json()
            assert sub1_body["tx_id"] == tx1["tx_id"]
            assert sub1_body["admission"] == "accepted"
            assert sub1_body["status"] in {"pending", "proposed"}
            assert sub1_body["observed_node_id"] == "node1"

            h1, hash1 = _wait_tx_committed(client, urls, NODE_IDS, tx1["tx_id"])
            assert h1 == 1

            # Verify identical ledger, accounts, consensus view, and metrics across all 4 nodes.
            state_hashes: set[str] = set()
            for nid in NODE_IDS:
                b1 = client.get(f"{urls[nid]}/blocks/1")
                assert b1.status_code == 200
                finalized = b1.json()
                verify_proposal(finalized["proposal"], ctx)
                cert = verify_certificate(
                    finalized["certificate"],
                    ctx,
                    height=1,
                    phase="COMMIT",
                    block_hash=hash1,
                )
                assert len(cert["signatures"]) >= 3
                state_hashes.add(finalized["proposal"]["block"]["header"]["state_hash"])

                cv = client.get(f"{urls[nid]}/consensus/1")
                assert cv.status_code == 200
                cv_body = cv.json()
                assert cv_body["round"]["consensus_state"] == "DECIDED"
                assert cv_body["round"]["phase"] == "COMMIT"
                assert cv_body["round"]["is_locked"] is False
                assert cv_body["commit_voter_ids"] == sorted(cert["signatures"])
                assert cv_body["round"]["commit_count"] == len(cert["signatures"])

                rs = client.get(f"{urls[nid]}/consensus/status?height=1")
                assert rs.status_code == 200
                assert rs.json()["consensus_state"] == "DECIDED"

                a_view = client.get(f"{urls[nid]}/accounts/{alice_addr}").json()
                b_view = client.get(f"{urls[nid]}/accounts/{bob_addr}").json()
                assert a_view["committed_height"] == 1 and a_view["tip_hash"] == hash1
                assert a_view["account"] == {"address": alice_addr, "balance": 975, "nonce": 1}
                assert b_view["account"] == {"address": bob_addr, "balance": 1025, "nonce": 0}

                metrics = client.get(f"{urls[nid]}/metrics").json()
                assert metrics["transactions"]["committed"] == 1
            assert len(state_hashes) == 1

            # --- T05/T11 Retry idempotency on both leader and follower (no double-apply) ---
            for target_node in ("node1", "node2"):
                dup = client.post(
                    f"{urls[target_node]}/transactions",
                    content=tx1_bytes,
                    headers={"Content-Type": "application/json"},
                )
                assert dup.status_code == 200
                dup_body = dup.json()
                assert dup_body == {
                    "tx_id": tx1["tx_id"],
                    "admission": "already-known",
                    "status": "committed",
                    "observed_node_id": target_node,
                }
            assert client.get(f"{urls['node1']}/accounts/{alice_addr}").json()["account"] == {
                "address": alice_addr,
                "balance": 975,
                "nonce": 1,
            }
            assert client.get(f"{urls['node1']}/metrics").json()["transactions"]["committed"] == 1

            # --- Height 2: submit signed tx2 to FOLLOWER (node2) -> async forward -> commit ---
            tx2 = build_signed_transaction(
                bob_priv,
                chain_id=env_cfg["chain_id"],
                recipient=carol_addr,
                amount=40,
                nonce=1,
            )
            sub2 = client.post(
                f"{urls['node2']}/transactions",
                content=canonical_bytes(tx2),
                headers={"Content-Type": "application/json"},
            )
            assert sub2.status_code == 202
            assert sub2.json() == {
                "tx_id": tx2["tx_id"],
                "admission": "accepted",
                "status": "pending",
                "observed_node_id": "node2",
            }

            h2, hash2 = _wait_tx_committed(client, urls, NODE_IDS, tx2["tx_id"])
            assert h2 == 2 and hash2 != hash1

            for nid in NODE_IDS:
                page = client.get(f"{urls[nid]}/blocks?from_height=0&limit=10").json()
                assert page["committed_height"] == 2
                assert [item["height"] for item in page["items"]] == [0, 1, 2]
                assert page["next_from_height"] is None

                c_view = client.get(f"{urls[nid]}/accounts/{carol_addr}").json()
                assert c_view["account"] == {"address": carol_addr, "balance": 40, "nonce": 0}
                b_view = client.get(f"{urls[nid]}/accounts/{bob_addr}").json()
                assert b_view["account"] == {"address": bob_addr, "balance": 985, "nonce": 1}
                assert client.get(f"{urls[nid]}/metrics").json()["transactions"]["committed"] == 2

            # --- API error contracts on live node ---
            bad_sig_tx = dict(tx2, signature="0" * 128)
            r_bad_sig = client.post(
                f"{urls['node1']}/transactions",
                content=canonical_bytes(bad_sig_tx),
                headers={"Content-Type": "application/json"},
            )
            assert r_bad_sig.status_code == 422
            assert r_bad_sig.json()["detail"]["code"] == "INVALID_SIGNATURE"

            stale_nonce_tx = build_signed_transaction(
                alice_priv,
                chain_id=env_cfg["chain_id"],
                recipient=carol_addr,
                amount=5,
                nonce=1,  # alice already used nonce 1 at height 1
            )
            r_nonce = client.post(
                f"{urls['node1']}/transactions",
                content=canonical_bytes(stale_nonce_tx),
                headers={"Content-Type": "application/json"},
            )
            assert r_nonce.status_code == 409
            assert r_nonce.json()["detail"]["code"] == "NONCE_CONFLICT"

            overspend_tx = build_signed_transaction(
                carol_priv,
                chain_id=env_cfg["chain_id"],
                recipient=alice_addr,
                amount=999_999,
                nonce=1,
            )
            r_funds = client.post(
                f"{urls['node1']}/transactions",
                content=canonical_bytes(overspend_tx),
                headers={"Content-Type": "application/json"},
            )
            assert r_funds.status_code == 409
            assert r_funds.json()["detail"]["code"] == "INSUFFICIENT_FUNDS"

            r_missing_round = client.get(f"{urls['node1']}/consensus/99")
            assert r_missing_round.status_code == 404
            assert r_missing_round.json()["detail"]["code"] == "ROUND_NOT_FOUND"

            # Rejected txs incremented rejected counter and never advanced committed height.
            m1 = client.get(f"{urls['node1']}/metrics").json()
            assert m1["transactions"]["rejected"] >= 3
            assert client.get(f"{urls['node1']}/status").json()["committed_height"] == 2
    finally:
        _terminate_procs(procs)


def test_three_of_four_quorum_commits_with_one_follower_offline(tmp_path: Path) -> None:
    env_cfg = _setup_temp_cluster(tmp_path, chain_id="minivoting-w3-quorum3")
    urls = env_cfg["urls"]
    alice_priv, alice_addr = env_cfg["wallets"]["alice"]
    _, bob_addr = env_cfg["wallets"]["bob"]
    online_nodes = ("node1", "node2", "node3")  # node4 remains offline

    procs = _spawn_live_nodes(env_cfg, online_nodes)
    try:
        with httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
            _wait_ready(client, urls, online_nodes, procs)

            tx = build_signed_transaction(
                alice_priv,
                chain_id=env_cfg["chain_id"],
                recipient=bob_addr,
                amount=50,
                nonce=1,
            )
            # Submit to follower node3 while node4 is offline -> still reaches 3/4 COMMIT.
            sub = client.post(
                f"{urls['node3']}/transactions",
                content=canonical_bytes(tx),
                headers={"Content-Type": "application/json"},
            )
            assert sub.status_code == 202
            assert sub.json()["admission"] == "accepted"

            h, block_hash = _wait_tx_committed(client, urls, online_nodes, tx["tx_id"])
            assert h == 1

            for nid in online_nodes:
                cv = client.get(f"{urls[nid]}/consensus/1").json()
                assert cv["round"]["consensus_state"] == "DECIDED"
                assert cv["commit_voter_ids"] == ["node1", "node2", "node3"]
                assert client.get(f"{urls[nid]}/accounts/{alice_addr}").json()["account"] == {
                    "address": alice_addr,
                    "balance": 950,
                    "nonce": 1,
                }
                assert client.get(f"{urls[nid]}/accounts/{bob_addr}").json()["account"] == {
                    "address": bob_addr,
                    "balance": 1050,
                    "nonce": 0,
                }
                assert client.get(f"{urls[nid]}/status").json()["tip_hash"] == block_hash
    finally:
        _terminate_procs(procs)


def test_below_quorum_accepted_is_not_committed_and_blocks_pending_conflict(tmp_path: Path) -> None:
    """T28: With only 2/4 nodes online, accepted/proposed tx never commits and blocks conflict."""
    env_cfg = _setup_temp_cluster(tmp_path, chain_id="minivoting-w3-t28")
    urls = env_cfg["urls"]
    alice_priv, alice_addr = env_cfg["wallets"]["alice"]
    _, bob_addr = env_cfg["wallets"]["bob"]
    _, carol_addr = env_cfg["wallets"]["carol"]
    online_nodes = ("node1", "node2")  # only 2 validators -> cannot reach 3/4 quorum

    procs = _spawn_live_nodes(env_cfg, online_nodes)
    try:
        with httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
            _wait_ready(client, urls, online_nodes, procs)

            tx_a = build_signed_transaction(
                alice_priv,
                chain_id=env_cfg["chain_id"],
                recipient=bob_addr,
                amount=10,
                nonce=1,
            )
            sub_a = client.post(
                f"{urls['node1']}/transactions",
                content=canonical_bytes(tx_a),
                headers={"Content-Type": "application/json"},
            )
            assert sub_a.status_code == 202
            assert sub_a.json()["admission"] == "accepted"

            # Wait until node1 proposes tx_a (status becomes proposed, never committed).
            deadline = time.monotonic() + 5.0
            lookup_a = {}
            while time.monotonic() < deadline:
                lookup_a = client.get(f"{urls['node1']}/transactions/{tx_a['tx_id']}").json()
                if lookup_a["status"] == "proposed":
                    break
                time.sleep(0.1)
            assert lookup_a["status"] == "proposed"
            assert lookup_a["height"] == 1
            assert lookup_a["block_hash"] is not None

            # Committed ledger state MUST remain completely untouched under 2/4 quorum.
            st1 = client.get(f"{urls['node1']}/status").json()
            assert st1["committed_height"] == 0
            acc_a = client.get(f"{urls['node1']}/accounts/{alice_addr}").json()
            assert acc_a["account"] == {"address": alice_addr, "balance": 1000, "nonce": 0}

            # Retrying tx_a returns 202 already-known/proposed and does NOT double-count admitted.
            retry_a = client.post(
                f"{urls['node1']}/transactions",
                content=canonical_bytes(tx_a),
                headers={"Content-Type": "application/json"},
            )
            assert retry_a.status_code == 202
            assert retry_a.json() == {
                "tx_id": tx_a["tx_id"],
                "admission": "already-known",
                "status": "proposed",
                "observed_node_id": "node1",
            }
            m1 = client.get(f"{urls['node1']}/metrics").json()
            assert m1["transactions"]["admitted"] == 1
            assert m1["transactions"]["committed"] == 0

            # Competing tx from same sender while pending/proposed must return 409 PENDING_CONFLICT.
            tx_b = build_signed_transaction(
                alice_priv,
                chain_id=env_cfg["chain_id"],
                recipient=carol_addr,
                amount=15,
                nonce=1,
            )
            sub_b = client.post(
                f"{urls['node1']}/transactions",
                content=canonical_bytes(tx_b),
                headers={"Content-Type": "application/json"},
            )
            assert sub_b.status_code == 409
            assert sub_b.json()["detail"]["code"] == "PENDING_CONFLICT"
    finally:
        _terminate_procs(procs)


def test_live_runtime_startup_rejects_placeholder_key_and_genesis_hash_mismatch(
    tmp_path: Path,
) -> None:
    env_cfg = _setup_temp_cluster(tmp_path, chain_id="minivoting-w3-guards")

    # 1. Tampered genesis.sha256 must fail fast on startup.
    sha_path = env_cfg["genesis_path"].with_suffix(".sha256")
    orig_hash = sha_path.read_text(encoding="utf-8")
    sha_path.write_text("0" * 64 + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Genesis hash mismatch"):
        NodeRuntime.from_files(
            node_id="node1",
            config_path=env_cfg["config_path"],
            genesis_path=env_cfg["genesis_path"],
        )
    sha_path.write_text(orig_hash, encoding="utf-8")

    # 2. Placeholder key file must fail fast on startup.
    key1_path = tmp_path / "keys" / "node1.key"
    orig_key = key1_path.read_text(encoding="utf-8")
    key1_path.write_text("# Dev key placeholder for node1.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="placeholder"):
        NodeRuntime.from_files(
            node_id="node1",
            config_path=env_cfg["config_path"],
            genesis_path=env_cfg["genesis_path"],
        )
    key1_path.write_text(orig_key, encoding="utf-8")


def test_safety_halt_returns_503_on_status_and_submit_while_metrics_stays_200(
    tmp_path: Path,
) -> None:
    env_cfg = _setup_temp_cluster(tmp_path, chain_id="minivoting-w3-halt")
    alice_priv, _ = env_cfg["wallets"]["alice"]
    _, bob_addr = env_cfg["wallets"]["bob"]

    runtime = NodeRuntime.from_files(
        node_id="node1",
        config_path=env_cfg["config_path"],
        genesis_path=env_cfg["genesis_path"],
    )
    app = create_app(runtime=runtime)
    tx = build_signed_transaction(
        alice_priv,
        chain_id=env_cfg["chain_id"],
        recipient=bob_addr,
        amount=10,
        nonce=1,
    )

    with TestClient(app) as client:
        assert client.get("/health").json()["consensus_ready"] is True
        assert client.get("/status").status_code == 200

        with runtime.consensus.lock:
            runtime.consensus.engine.state = ConsensusState.SAFETY_HALT

        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["consensus_ready"] is False

        st = client.get("/status")
        assert st.status_code == 503
        assert st.json()["detail"]["code"] == "NODE_HALTED"

        sub = client.post(
            "/transactions",
            content=canonical_bytes(tx),
            headers={"Content-Type": "application/json"},
        )
        assert sub.status_code == 503
        assert sub.json()["detail"]["code"] == "NODE_HALTED"

        # Metrics remain readable even when node is halted (api-contract.md §2).
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert metrics.json()["transactions"]["rejected"] == 1
