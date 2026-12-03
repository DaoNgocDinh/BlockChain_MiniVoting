"""Regression tests for scripts/node-process-lib.ps1 using pure process doubles.

Verifies anti-PID-reuse, anti-unrelated-venv-task, anti-other-checkout,
unreadable-process fail-closed, and valid node stop behavior without ever
terminating real OS processes.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIB_SCRIPT = PROJECT_ROOT / "scripts" / "node-process-lib.ps1"
POWERSHELL_BIN = shutil.which("powershell") or shutil.which("pwsh")


def _run_stop_double(tmp_path: Path, nodes_entries: list[dict], live_processes: dict[int, dict]):
    if POWERSHELL_BIN is None:
        pytest.skip("PowerShell (powershell/pwsh) is not available in this environment")

    pids_file = tmp_path / "nodes.json"
    runtime_payload = {
        "schema_version": 2,
        "started_at": "2026-11-30T15:00:00.0000000Z",
        "workspace": str(tmp_path / "repo-a"),
        "interpreter": str(tmp_path / "repo-a" / ".venv" / "Scripts" / "python.exe"),
        "nodes": nodes_entries,
    }
    pids_file.write_text(json.dumps(runtime_payload, indent=2), encoding="utf-8")

    doubles_file = tmp_path / "doubles.json"
    doubles_file.write_text(
        json.dumps({str(k): v for k, v in live_processes.items()}, indent=2),
        encoding="utf-8",
    )

    ps_script = f"""
$ErrorActionPreference = 'Stop'
. '{str(LIB_SCRIPT).replace("'", "''")}'
$doubles = Get-Content -LiteralPath '{str(doubles_file).replace("'", "''")}' -Raw | ConvertFrom-Json
$killed = [System.Collections.Generic.List[int]]::new()

$existsFn = {{
    param([int]$TargetPid)
    $key = [string]$TargetPid
    return $null -ne $doubles.PSObject.Properties[$key]
}}
$inspectFn = {{
    param([int]$TargetPid)
    $key = [string]$TargetPid
    $prop = $doubles.PSObject.Properties[$key]
    if ($null -eq $prop) {{ return $null }}
    return $prop.Value
}}
$killFn = {{
    param([int]$TargetPid, $TargetEntry)
    $killed.Add($TargetPid)
}}

$summary = Stop-MiniVotingNodes `
    -PidsFile '{str(pids_file).replace("'", "''")}' `
    -ProcessExistsFn $existsFn `
    -InspectProcessFn $inspectFn `
    -KillProcessFn $killFn

$output = [PSCustomObject]@{{
    summary = $summary
    killed  = @($killed)
}}
$output | ConvertTo-Json -Depth 6
"""

    cmd = [POWERSHELL_BIN, "-NoProfile", "-Command", ps_script]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"PowerShell failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    parsed = json.loads(proc.stdout)
    remaining_payload = (
        json.loads(pids_file.read_text(encoding="utf-8")) if pids_file.exists() else None
    )
    return parsed["summary"], parsed["killed"], remaining_payload


def _entry(tmp_path: Path, *, node_id: str = "node1", pid: int = 10001, port: int = 8001) -> dict:
    repo_a = (tmp_path / "repo-a").resolve()
    interp = (repo_a / ".venv" / "Scripts" / "python.exe").resolve()
    return {
        "id": node_id,
        "pid": pid,
        "start_time_utc": "2026-11-30T15:00:01.0000000Z",
        "interpreter": str(interp),
        "workspace": str(repo_a),
        "host": "127.0.0.1",
        "port": port,
        "data_dir": str(repo_a / "data" / node_id),
    }


def test_stop_kills_verified_minivoting_node_and_cleans_pid_file(tmp_path: Path):
    entry = _entry(tmp_path, pid=10001, port=8001)
    live = {
        10001: {
            "Id": 10001,
            "StartTimeUtc": "2026-11-30T15:00:01.1000000Z",
            "ExecutablePath": entry["interpreter"],
            "CommandLine": (
                f'"{entry["interpreter"]}" -m uvicorn src.api.app:app '
                f'--app-dir "{entry["workspace"]}" --host 127.0.0.1 --port 8001'
            ),
        }
    }
    summary, killed, remaining = _run_stop_double(tmp_path, [entry], live)
    assert killed == [10001]
    assert summary["StoppedCount"] == 1
    assert summary["SkippedCount"] == 0
    assert summary["PidsFileExists"] is False
    assert remaining is None


def test_stop_refuses_to_kill_unrelated_script_using_same_venv_python(tmp_path: Path):
    entry = _entry(tmp_path, pid=10002, port=8002)
    live = {
        10002: {
            "Id": 10002,
            "StartTimeUtc": "2026-11-30T15:00:01.0000000Z",
            "ExecutablePath": entry["interpreter"],
            "CommandLine": f'"{entry["interpreter"]}" unrelated_long_running_report.py',
        }
    }
    summary, killed, remaining = _run_stop_double(tmp_path, [entry], live)
    assert killed == []
    assert summary["SkippedCount"] == 1
    assert summary["Results"][0]["Reason"] == "CMDLINE_NOT_MINIVOTING_NODE"
    assert summary["PidsFileExists"] is True
    assert remaining is not None
    assert len(remaining["nodes"]) == 1
    assert remaining["nodes"][0]["pid"] == 10002


def test_stop_refuses_to_kill_reused_pid_with_different_start_time(tmp_path: Path):
    entry = _entry(tmp_path, pid=10003, port=8003)
    live = {
        10003: {
            "Id": 10003,
            "StartTimeUtc": "2026-11-30T15:05:30.0000000Z",  # Created 5+ min later (reused PID)
            "ExecutablePath": entry["interpreter"],
            "CommandLine": (
                f'"{entry["interpreter"]}" -m uvicorn src.api.app:app '
                f'--app-dir "{entry["workspace"]}" --host 127.0.0.1 --port 8003'
            ),
        }
    }
    summary, killed, remaining = _run_stop_double(tmp_path, [entry], live)
    assert killed == []
    assert summary["SkippedCount"] == 1
    assert summary["Results"][0]["Reason"] == "START_TIME_MISMATCH"
    assert remaining is not None and len(remaining["nodes"]) == 1


def test_stop_refuses_to_kill_node_from_second_checkout(tmp_path: Path):
    entry = _entry(tmp_path, pid=10004, port=8004)
    other_checkout = (tmp_path / "repo-b").resolve()
    live = {
        10004: {
            "Id": 10004,
            "StartTimeUtc": "2026-11-30T15:00:01.0000000Z",
            "ExecutablePath": entry["interpreter"],
            "CommandLine": (
                f'"{entry["interpreter"]}" -m uvicorn src.api.app:app '
                f'--app-dir "{other_checkout}" --host 127.0.0.1 --port 8004'
            ),
        }
    }
    summary, killed, remaining = _run_stop_double(tmp_path, [entry], live)
    assert killed == []
    assert summary["SkippedCount"] == 1
    assert summary["Results"][0]["Reason"] == "WORKSPACE_MISMATCH"
    assert remaining is not None and len(remaining["nodes"]) == 1


def test_stop_fails_closed_when_process_info_is_unreadable(tmp_path: Path):
    entry = _entry(tmp_path, pid=10005, port=8001)
    # Process exists in OS table, but inspection returns null / missing fields
    live = {10005: None}
    summary, killed, remaining = _run_stop_double(tmp_path, [entry], live)
    assert killed == []
    assert summary["SkippedCount"] == 1
    assert summary["Results"][0]["Reason"] == "UNREADABLE_PROCESS_INFO"
    assert remaining is not None and len(remaining["nodes"]) == 1


def test_stop_preserves_only_skipped_entries_in_mixed_batch(tmp_path: Path):
    e1 = _entry(tmp_path, node_id="node1", pid=20001, port=8001)  # valid
    e2 = _entry(tmp_path, node_id="node2", pid=20002, port=8002)  # already exited
    e3 = _entry(tmp_path, node_id="node3", pid=20003, port=8003)  # unrelated task

    live = {
        20001: {
            "Id": 20001,
            "StartTimeUtc": e1["start_time_utc"],
            "ExecutablePath": e1["interpreter"],
            "CommandLine": (
                f'"{e1["interpreter"]}" -m uvicorn src.api.app:app '
                f'--app-dir "{e1["workspace"]}" --host 127.0.0.1 --port 8001'
            ),
        },
        20003: {
            "Id": 20003,
            "StartTimeUtc": e3["start_time_utc"],
            "ExecutablePath": e3["interpreter"],
            "CommandLine": f'"{e3["interpreter"]}" some_other_script.py',
        },
    }
    summary, killed, remaining = _run_stop_double(tmp_path, [e1, e2, e3], live)
    assert killed == [20001]
    assert summary["StoppedCount"] == 1
    assert summary["AlreadyExitedCount"] == 1
    assert summary["SkippedCount"] == 1
    assert summary["RemainingCount"] == 1
    assert remaining is not None
    assert [n["id"] for n in remaining["nodes"]] == ["node3"]
