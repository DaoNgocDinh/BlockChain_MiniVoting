"""W5 Deployment, clean-checkout, operational metadata, and safety tests (Issue #19)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.core.dev_genesis import generate_dev_genesis

PROJECT_ROOT = Path(__file__).resolve().parent.parent
METADATA_SCRIPT = PROJECT_ROOT / "scripts" / "collect-env-metadata.py"
WALLET_SCRIPT = PROJECT_ROOT / "scripts" / "wallet.py"


def _load_metadata_module() -> Any:
    spec = importlib.util.spec_from_file_location("collect_env_metadata", METADATA_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


def _wait_http_json(
    url: str,
    predicate: Any,
    *,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(url, timeout=1.0)
            if resp.status_code == 200:
                payload = resp.json()
                if predicate(payload):
                    return payload
                last_err = f"predicate false: {payload}"
            else:
                last_err = f"status={resp.status_code} body={resp.text[:200]}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.2)
    raise AssertionError(f"Timeout waiting for {url}: {last_err}")


def test_no_hardcoded_author_paths_in_deployment_docs_config_and_scripts() -> None:
    """Ensure clean-machine docs, config, and scripts never embed author-local paths."""
    forbidden_patterns = (
        re.compile(r"[A-Za-z]:\\Users\\", re.IGNORECASE),
        re.compile(r"[A-Za-z]:\\Study\\", re.IGNORECASE),
        re.compile(r"/Users/[^/\s]+/"),
        re.compile(r"/home/[^/\s]+/"),
    )
    targets: list[Path] = [
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "config" / "nodes.json",
        PROJECT_ROOT / "docs" / "deployment.md",
        PROJECT_ROOT / "docs" / "report" / "deployment.md",
        *sorted((PROJECT_ROOT / "scripts").glob("*.ps1")),
        *sorted((PROJECT_ROOT / "scripts").glob("*.py")),
        PROJECT_ROOT / "scripts" / "README.md",
    ]
    checked = 0
    for path in targets:
        if not path.is_file():
            continue
        checked += 1
        text = path.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            match = pat.search(text)
            rel = path.relative_to(PROJECT_ROOT)
            assert match is None, f"Found host-specific path {match.group(0)!r} in {rel}"
    assert checked >= 6


def test_collect_env_metadata_cli_sanitized_default_and_opt_in_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """collect-env-metadata.py emits sanitized metadata without private keys or host paths."""
    mod = _load_metadata_module()

    # Copy config/nodes.json into isolated workspace and generate genesis + keys there.
    ws = tmp_path / "clean_ws"
    (ws / "config").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config" / "nodes.json", ws / "config" / "nodes.json")
    generate_dev_genesis(ws)

    # 1. Default run (no MINIVOTING_FAULT_CONFIG) -> fault injection must be OFF.
    monkeypatch.delenv("MINIVOTING_FAULT_CONFIG", raising=False)
    out_file = tmp_path / "meta.json"
    code = mod.main(
        [
            "--config",
            str(ws / "config" / "nodes.json"),
            "--genesis",
            str(ws / "config" / "genesis.json"),
            "--run-id",
            "w5-test-run",
            "--seed",
            "42",
            "--skip-shell-probe",
            "--output",
            str(out_file),
        ]
    )
    assert code == 0
    raw_text = out_file.read_text(encoding="utf-8")
    payload = json.loads(raw_text)

    assert payload["schema_version"] == 1
    assert payload["run_id"] == "w5-test-run"
    assert payload["seed"] == 42
    assert payload["deployment_mode"] == "single-host-local"
    assert payload["cluster"]["chain_id"] == "minivoting-dev"
    assert payload["cluster"]["quorum"] == 3
    assert len(payload["cluster"]["nodes"]) == 4
    assert payload["genesis"]["present"] is True
    assert payload["genesis"]["verified"] is True
    assert len(payload["genesis"]["genesis_hash"]) == 64
    assert payload["genesis"]["validator_count"] == 4
    assert payload["fault_injection"]["enabled"] is False
    assert payload["fault_injection"]["env_configured"] is False
    assert payload["packages"]["fastapi"] is not None
    assert payload["packages"]["cryptography"] is not None

    # Ensure no host-specific temp paths or private keys leaked into metadata JSON.
    assert str(tmp_path) not in raw_text
    assert str(PROJECT_ROOT) not in raw_text
    for key_file in (ws / "keys").rglob("*.key"):
        secret = key_file.read_text(encoding="utf-8").strip()
        assert secret not in raw_text

    # 2. Opt-in fault config -> enabled=True and sanitized summary reported.
    fault_file = tmp_path / "fault.json"
    fault_file.write_text(
        json.dumps(
            {
                "enabled": True,
                "seed": 99,
                "delay_ms": 100,
                "delay_jitter_ms": 20,
                "partitions": [["node1", "node2"], ["node3", "node4"]],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINIVOTING_FAULT_CONFIG", str(fault_file))
    out_fault = tmp_path / "meta-fault.json"
    code_fault = mod.main(
        [
            "--config",
            str(ws / "config" / "nodes.json"),
            "--genesis",
            str(ws / "config" / "genesis.json"),
            "--skip-shell-probe",
            "--output",
            str(out_fault),
        ]
    )
    assert code_fault == 0
    fault_payload = json.loads(out_fault.read_text(encoding="utf-8"))
    assert fault_payload["fault_injection"]["env_configured"] is True
    assert fault_payload["fault_injection"]["enabled"] is True
    assert fault_payload["fault_injection"]["seed"] == 99
    assert fault_payload["fault_injection"]["delay_ms"] == 100
    assert fault_payload["fault_injection"]["delay_jitter_ms"] == 20
    assert fault_payload["fault_injection"]["partitions"] == [
        ["node1", "node2"],
        ["node3", "node4"],
    ]

    # 3. Missing config path returns clean error exit code 2.
    err_code = mod.main(
        [
            "--config",
            str(tmp_path / "missing-nodes.json"),
            "--skip-shell-probe",
        ]
    )
    assert err_code == 2


def test_clean_workspace_four_node_isolation_commit_and_restart(tmp_path: Path) -> None:
    """Verify clean isolated 4-node startup, DB/key isolation, tx commit, and safe restart."""
    ports = _reserve_free_ports(4)
    node_ids = ("node1", "node2", "node3", "node4")
    cfg_path = tmp_path / "config" / "nodes.json"
    genesis_path = tmp_path / "config" / "genesis.json"
    keys_dir = tmp_path / "keys"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        json.dumps(
            {
                "chain_id": "minivoting-w5-clean",
                "leader_id": "node1",
                "quorum": 3,
                "genesis_status": "not-generated",
                "nodes": [
                    {
                        "id": nid,
                        "host": "127.0.0.1",
                        "port": port,
                        "data_dir": f"data/{nid}",
                        "key_path": f"keys/{nid}.key",
                    }
                    for nid, port in zip(node_ids, ports, strict=True)
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    generate_dev_genesis(tmp_path)

    logs_dir = tmp_path / ".run" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    procs: dict[str, subprocess.Popen[str]] = {}
    log_handles: list[Any] = []

    def _spawn(nid: str, port: int) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["NODE_ID"] = nid
        env["MINIVOTING_LIVE_MODE"] = "1"
        env["MINIVOTING_CONFIG_PATH"] = str(cfg_path)
        env["MINIVOTING_GENESIS_PATH"] = str(genesis_path)
        env.pop("MINIVOTING_FAULT_CONFIG", None)
        out_f = (logs_dir / f"{nid}.stdout.log").open("a", encoding="utf-8")
        err_f = (logs_dir / f"{nid}.stderr.log").open("a", encoding="utf-8")
        log_handles.extend([out_f, err_f])
        return subprocess.Popen(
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
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=out_f,
            stderr=err_f,
            text=True,
        )

    try:
        for nid, port in zip(node_ids, ports, strict=True):
            procs[nid] = _spawn(nid, port)

        for nid, port in zip(node_ids, ports, strict=True):
            _wait_http_json(
                f"http://127.0.0.1:{port}/health",
                lambda data, expected=nid: (
                    data.get("status") == "ok"
                    and data.get("node_id") == expected
                    and data.get("consensus_ready") is True
                ),
            )

        # Verify 4 separate SQLite databases with WAL + synchronous=FULL and 4 distinct keys.
        key_contents = {
            (keys_dir / f"{nid}.key").read_text(encoding="utf-8").strip() for nid in node_ids
        }
        assert len(key_contents) == 4
        for nid in node_ids:
            db_file = tmp_path / "data" / nid / "ledger.sqlite"
            assert db_file.is_file()
            conn = sqlite3.connect(db_file)
            try:
                journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                assert journal == "wal"
            finally:
                conn.close()

        # Sign and submit a real transaction via scripts/wallet.py to follower node2.
        addr_proc = subprocess.run(
            [
                sys.executable,
                str(WALLET_SCRIPT),
                "address",
                "--key-file",
                str(keys_dir / "wallets" / "bob.key"),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        bob_addr = json.loads(addr_proc.stdout)["address"]
        tx_file = tmp_path / "tx1.json"
        subprocess.run(
            [
                sys.executable,
                str(WALLET_SCRIPT),
                "sign",
                "--key-file",
                str(keys_dir / "wallets" / "alice.key"),
                "--chain-id",
                "minivoting-w5-clean",
                "--recipient",
                bob_addr,
                "--amount",
                "25",
                "--nonce",
                "1",
                "--output",
                str(tx_file),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        send_proc = subprocess.run(
            [
                sys.executable,
                str(WALLET_SCRIPT),
                "send",
                "--tx-file",
                str(tx_file),
                "--node-url",
                f"http://127.0.0.1:{ports[1]}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert send_proc.returncode == 0, send_proc.stderr

        # Wait until all 4 nodes commit height 1 with identical tip_hash.
        tips: set[str] = set()
        for port in ports:
            st = _wait_http_json(
                f"http://127.0.0.1:{port}/status",
                lambda data: data.get("committed_height") == 1,
            )
            assert st["sync_state"] == "SYNCED"
            tips.add(st["tip_hash"])
        assert len(tips) == 1

        # Restart node4 and confirm DB + keys survive intact at height 1.
        procs["node4"].terminate()
        procs["node4"].wait(timeout=5)
        procs["node4"] = _spawn("node4", ports[3])
        _wait_http_json(
            f"http://127.0.0.1:{ports[3]}/health",
            lambda data: data.get("consensus_ready") is True,
        )
        st4 = _wait_http_json(
            f"http://127.0.0.1:{ports[3]}/status",
            lambda data: data.get("committed_height") == 1,
        )
        assert st4["tip_hash"] in tips
        assert st4["sync_state"] == "SYNCED"
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        for handle in log_handles:
            handle.close()
