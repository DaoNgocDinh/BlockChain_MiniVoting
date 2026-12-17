"""T27 and T28 use disposable loopback nodes. No access to the developer's keys/DB."""

import json
import os
import subprocess
import time
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

import httpx
import pytest
from test_four_node_e2e import (
    NODE_IDS,
    PROJECT_ROOT,
    _reserve_free_ports,
    _setup_temp_cluster,
    _spawn_live_nodes,
    _terminate_procs,
    _wait_ready,
    _wait_tx_committed,
)

from scripts.w4_workload import Load, make_plan
from src.consensus import ConsensusChainContext, verify_certificate, verify_proposal
from src.core.canonical import canonical_bytes, sha256_hex
from src.core.execution import ChainContext
from src.core.recovery import replay_chain


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    # Public, predictable test identities confined to this temporary chain only.
    # Do not derive real keys from a workload seed or export private material.
    for name in (*NODE_IDS, "wallets/alice", "wallets/bob", "wallets/carol"):
        path = tmp_path / "keys" / f"{name}.key"
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(sha256_hex(f"tv4-w4-test-only/{name}".encode()), encoding="ascii")
    monkeypatch.delenv("MINIVOTING_FAULT_CONFIG", raising=False)
    cfg = _setup_temp_cluster(tmp_path, chain_id="minivoting-tv4-w4-test")
    procs = {}
    with httpx.Client(timeout=4, trust_env=False) as client:

        def start(nodes):
            for node in nodes:
                assert node not in procs
                procs[node] = _spawn_live_nodes(cfg, (node,))[0]
            _wait_ready(client, cfg["urls"], nodes, [procs[n] for n in nodes])

        def stop(nodes):
            _terminate_procs([procs.pop(n) for n in nodes])

        try:
            yield cfg, client, start, stop
        finally:
            _terminate_procs(list(procs.values()))


def evidence(tmp_path, case, cfg, load):
    out = Path(os.getenv("MINIVOTING_W4_OUTPUT", tmp_path)) / case
    out.mkdir(parents=True, exist_ok=True)
    plan = make_plan(cfg["genesis_record"], [k for k, _ in cfg["wallets"].values()], load)
    (out / "plan.json").write_bytes(canonical_bytes(plan))
    (out / "genesis.json").write_bytes(canonical_bytes(cfg["genesis_record"]))
    (out / "topology.json").write_text(json.dumps(cfg["urls"], indent=2), encoding="utf-8")
    return out, plan


def log_event(out, **event):
    with (out / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"utc_ms": time.time_ns() // 1_000_000, **event}) + "\n")


def read(client, url):
    return client.get(url).raise_for_status().json()


def verify_ledgers(cfg, client, out, plan):
    """Validate against planned transfers, not just the majority or final height."""
    record = cfg["genesis_record"]
    context = ChainContext.from_genesis_record(record)
    consensus = ConsensusChainContext.from_genesis_record(record)
    height = len(plan["transfers"])
    reference = None
    for node, url in cfg["urls"].items():
        assert read(client, url + "/blocks/0") == record
        status = read(client, url + "/status")
        log_event(out, node=node, status=status)
        assert status["node_id"] == node and status["committed_height"] == height
        assert status["chain_id"] == context.chain_id
        blocks = []
        for h, step in enumerate(plan["transfers"], 1):
            data = read(client, f"{url}/blocks/{h}")
            log_event(out, node=node, height=h, finalized=data)
            block = verify_proposal(data["proposal"], consensus)["block"]
            verify_certificate(
                data["certificate"],
                consensus,
                height=h,
                phase="COMMIT",
                block_hash=block["block_hash"],
            )
            assert block["transactions"] == [step["tx"]]
            assert block["header"]["state_hash"] == step["expected_state_hash"]
            blocks.append(block)
        hashes = [b["block_hash"] for b in blocks]
        if reference is None:
            reference = hashes
        assert hashes == reference, f"{node} diverged at an intermediate height"
        replay = replay_chain(
            blocks, context, expected_height=height, expected_tip_hash=status["tip_hash"]
        )
        assert [dict(a) for a in replay.snapshot.accounts] == plan["expected_accounts"]
        for expected in plan["expected_accounts"]:
            view = read(client, f"{url}/accounts/{expected['address']}")
            log_event(out, node=node, account_view=view)
            assert view["committed_height"] == height and view["tip_hash"] == hashes[-1]
            assert view["account"] == expected, f"Balance/nonce mismatch at {node}"


def test_t27_reproducible_workload_and_four_ledgers(cluster, tmp_path):
    cfg, client, start, _ = cluster
    load = Load(**json.loads(os.getenv("MINIVOTING_W4_LOAD", "{}")))
    out, plan = evidence(tmp_path, "T27", cfg, load)
    start(NODE_IDS)
    origin = time.monotonic_ns()
    for h, step in enumerate(plan["transfers"], 1):
        scheduled = origin + step["offset_ms"] * 1_000_000
        delay = scheduled - time.monotonic_ns()
        if delay > 0:
            time.sleep(delay / 1e9)  # Pace inputs only. Completion is polled below.
        tx = step["tx"]
        sent = time.monotonic_ns()
        log_event(out, tx_id=tx["tx_id"], event="submitted", offset_ns=sent - origin)
        response = client.post(
            cfg["urls"]["node1"] + "/transactions",
            content=canonical_bytes(tx),
            headers={"Content-Type": "application/json"},
        )
        log_event(
            out,
            tx_id=tx["tx_id"],
            event="accepted" if response.status_code == 202 else "unexpected-response",
            http=response.status_code,
            receipt=response.text,
            elapsed_ns=time.monotonic_ns() - sent,
        )
        assert response.status_code == 202
        receipt = response.json()
        assert receipt["tx_id"] == tx["tx_id"] and receipt["observed_node_id"] == "node1"
        assert receipt["admission"] == "accepted" and receipt["status"] in {"pending", "proposed"}
        try:
            height, digest = _wait_tx_committed(client, cfg["urls"], NODE_IDS, tx["tx_id"])
        except (AssertionError, httpx.HTTPError, pytest.fail.Exception):
            log_event(
                out, tx_id=tx["tx_id"], event="unfinished", elapsed_ns=time.monotonic_ns() - sent
            )
            raise
        log_event(
            out,
            tx_id=tx["tx_id"],
            event="committed",
            height=height,
            block_hash=digest,
            elapsed_ns=time.monotonic_ns() - sent,
        )
        assert height == h
    verify_ledgers(cfg, client, out, plan)


@contextmanager
def dashboard(cfg, client, out):
    from playwright.sync_api import sync_playwright

    port = _reserve_free_ports(1)[0]
    origin = f"http://127.0.0.1:{port}"
    ports = ",".join(str(cfg["ports"][node]) for node in NODE_IDS)
    vite = ["node", "node_modules/vite/bin/vite.js"]
    frontend = PROJECT_ROOT / "frontend"
    with (out / "vite.log").open("w", encoding="utf-8") as log:
        subprocess.run(
            [*vite, "build"], cwd=frontend, check=True, stdout=log, stderr=log, timeout=60
        )
        proc = subprocess.Popen(
            [*vite, "preview", "--host", "127.0.0.1", "--port", str(port), "--strictPort"],
            cwd=frontend,
            env={**os.environ, "MINIVOTING_W4_PORTS": ports},
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                assert proc.poll() is None, "Vite preview exited; see vite.log"
                try:
                    if client.get(origin).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail("Dashboard startup timed out")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=os.getenv("W4_BROWSER", "chrome"))
                try:
                    log_event(
                        out,
                        node_version=subprocess.check_output(["node", "-v"], text=True).strip(),
                        playwright=version("playwright"),
                        browser=browser.version,
                    )
                    page = browser.new_page(viewport={"width": 1440, "height": 960})
                    page.set_default_timeout(20000)
                    page.goto(origin)
                    yield page
                finally:
                    browser.close()
        finally:
            _terminate_procs([proc])


@pytest.mark.skipif(os.getenv("MINIVOTING_W4_UI") != "1", reason="T28 requires --ui")
def test_t28_dashboard_below_quorum_then_commit(cluster, tmp_path):
    cfg, client, start, stop = cluster
    load = Load(**json.loads(os.getenv("MINIVOTING_W4_LOAD", "{}")))
    out, plan = evidence(tmp_path, "T28", cfg, Load(load.seed, 1, 0, load.max_amount))
    tx = plan["transfers"][0]["tx"]
    leader = cfg["urls"]["node1"]
    start(NODE_IDS)
    with dashboard(cfg, client, out) as page:
        page.locator(".node .hash").nth(3).wait_for()
        stop(NODE_IDS[2:])
        log_event(out, stopped=NODE_IDS[2:])
        page.get_by_text("Mất kết nối", exact=True).nth(1).wait_for()
        for card in page.locator(".node").all()[2:]:
            assert card.locator(".hash").count() == 0
        page.screenshot(path=out / "offline.png", full_page=True)
        page.get_by_role("button", name="Giao dịch", exact=True).click()
        page.get_by_label("JSON giao dịch").fill(json.dumps(tx, indent=2))
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/node1/transactions")
        ) as sent:
            page.get_by_role("button", name="Gửi tới node1").click()
        receipt = sent.value.json()
        log_event(out, http=sent.value.status, receipt=receipt)
        assert sent.value.status == 202 and receipt["admission"] == "accepted"
        assert receipt["tx_id"] == tx["tx_id"] and receipt["status"] in ("pending", "proposed")
        page.get_by_text("Node đã tiếp nhận · HTTP 202", exact=True).wait_for()
        page.locator('[data-tx-state="proposed"] .badge').filter(has_text="STALLED").wait_for()
        assert page.get_by_text("Đã chốt", exact=True).count() == 0
        for node in NODE_IDS[:2]:
            url = cfg["urls"][node]
            lookup = read(client, f"{url}/transactions/{tx['tx_id']}")
            status = read(client, url + "/status")
            log_event(out, node=node, lookup=lookup, status=status)
            assert lookup["status"] in ("pending", "proposed")
            assert status["committed_height"] == 0
            for account in cfg["genesis_record"]["genesis"]["accounts"]:
                before = read(client, f"{url}/accounts/{account['address']}")
                log_event(out, node=node, account_view=before)
                assert before["account"] == account and before["committed_height"] == 0
        page.screenshot(path=out / "proposed.png", full_page=True)
        log_event(out, starting=NODE_IDS[2:])
        start(NODE_IDS[2:])
        height, digest = _wait_tx_committed(
            client, cfg["urls"], NODE_IDS, tx["tx_id"], timeout_s=30
        )
        page.locator('[data-tx-state="committed"]').get_by_text("Đã chốt", exact=True).wait_for()
        lookup = read(client, f"{leader}/transactions/{tx['tx_id']}")
        log_event(out, lookup=lookup)
        assert lookup["status"] == "committed" and (height, digest) == (1, lookup["block_hash"])
        assert digest in page.locator(".hash code").first.text_content()
        page.screenshot(path=out / "committed.png", full_page=True)
        verify_ledgers(cfg, client, out, plan)

        page.get_by_role("button", name="Vote timeline", exact=True).click()
        page.get_by_role("button", name="Xem height đã chốt · 1").click()
        page.get_by_role("heading", name="Certificate COMMIT").wait_for()
        # The current round and the historical round must not retain two forms.
        height_input = page.get_by_label("Height", exact=True)
        assert height_input.count() == 1 and height_input.input_value() == "1"
        view = read(client, leader + "/consensus/1")
        log_event(out, consensus=view)
        signers = view["certificate"]["signatures"]
        assert len(signers) >= 3
        assert view["certificate"]["block_hash"] == digest
        assert view["commit_voter_ids"] == sorted(signers)
        for node in signers:
            page.locator(".signatures summary").filter(has_text=node).click()
        assert page.locator(".signatures code").all_text_contents() == [
            signers[node] for node in sorted(signers)
        ]
        page.screenshot(path=out / "certificate.png", full_page=True)
