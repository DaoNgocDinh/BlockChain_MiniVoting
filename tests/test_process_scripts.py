"""Regression tests for scripts/node-process-lib.ps1 using pure process doubles.

Verifies anti-PID-reuse, anti-unrelated-venv-task, anti-other-checkout,
unreadable-process fail-closed, and valid node stop behavior without ever
terminating real OS processes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIB_SCRIPT = PROJECT_ROOT / "scripts" / "node-process-lib.ps1"


def _discover_powershell_shells() -> list[tuple[str, str]]:
    shells: list[tuple[str, str]] = []
    for name in ("powershell", "pwsh"):
        resolved = shutil.which(name)
        if resolved is not None:
            shells.append((name, resolved))
    return shells


AVAILABLE_SHELLS: list[tuple[str, str]] = _discover_powershell_shells()
POWERSHELL_BIN = AVAILABLE_SHELLS[0][1] if AVAILABLE_SHELLS else None


def _shell_params():
    if not AVAILABLE_SHELLS:
        return [
            pytest.param(
                None,
                id="no-powershell",
                marks=pytest.mark.skip(
                    reason="PowerShell (powershell/pwsh) is not available in this environment"
                ),
            )
        ]
    return [pytest.param(path, id=name) for name, path in AVAILABLE_SHELLS]


def _run_ps_json(shell_bin: str, ps_script: str, *, tz: str | None = None) -> dict:
    env = os.environ.copy()
    if tz is not None:
        env["TZ"] = tz
    cmd = [shell_bin, "-NoProfile", "-Command", ps_script]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    assert proc.returncode == 0, (
        f"PowerShell ({shell_bin}) failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def _run_stop_double(
    tmp_path: Path,
    nodes_entries: list[dict],
    live_processes: dict[int, dict | None],
    *,
    node_ids: list[str] | None = None,
    shell_bin: str | None = None,
    tz: str | None = None,
):
    active_shell = shell_bin or POWERSHELL_BIN
    if active_shell is None:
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

    node_ids_arg = ""
    if node_ids:
        quoted = ", ".join("'" + nid.replace("'", "''") + "'" for nid in node_ids)
        node_ids_arg = f"    -NodeIds @({quoted}) `\n"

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
{node_ids_arg}    -ProcessExistsFn $existsFn `
    -InspectProcessFn $inspectFn `
    -KillProcessFn $killFn

$output = [PSCustomObject]@{{
    summary = $summary
    killed  = @($killed)
}}
$output | ConvertTo-Json -Depth 6
"""

    parsed = _run_ps_json(active_shell, ps_script, tz=tz)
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


def test_stop_selective_node_id_stops_only_verified_target_and_preserves_others(tmp_path: Path):
    entries = [
        _entry(tmp_path, node_id=f"node{i}", pid=21000 + i, port=8000 + i) for i in range(1, 5)
    ]
    live = {
        e["pid"]: {
            "Id": e["pid"],
            "StartTimeUtc": e["start_time_utc"],
            "ExecutablePath": e["interpreter"],
            "CommandLine": (
                f'"{e["interpreter"]}" -m uvicorn src.api.app:app '
                f'--app-dir "{e["workspace"]}" --host 127.0.0.1 --port {e["port"]}'
            ),
        }
        for e in entries
    }
    summary, killed, remaining = _run_stop_double(tmp_path, entries, live, node_ids=["node4"])
    assert killed == [21004]
    assert summary["StoppedCount"] == 1
    assert summary["SkippedCount"] == 0
    assert summary["PreservedCount"] == 3
    assert summary["RemainingCount"] == 3
    assert summary["UnmatchedNodeIds"] == []
    assert remaining is not None
    assert [n["id"] for n in remaining["nodes"]] == ["node1", "node2", "node3"]


def test_stop_selective_node_id_fails_closed_for_unverified_target(tmp_path: Path):
    entries = [
        _entry(tmp_path, node_id=f"node{i}", pid=22000 + i, port=8000 + i) for i in range(1, 5)
    ]
    live = {
        22004: {
            "Id": 22004,
            "StartTimeUtc": entries[3]["start_time_utc"],
            "ExecutablePath": entries[3]["interpreter"],
            "CommandLine": f'"{entries[3]["interpreter"]}" some_other_tool.py',
        }
    }
    summary, killed, remaining = _run_stop_double(
        tmp_path, entries, live, node_ids=["node4", "node9"]
    )
    assert killed == []
    assert summary["StoppedCount"] == 0
    assert summary["SkippedCount"] == 1
    assert summary["PreservedCount"] == 3
    assert summary["RemainingCount"] == 4
    assert summary["UnmatchedNodeIds"] == ["node9"]
    assert remaining is not None
    assert [n["id"] for n in remaining["nodes"]] == ["node1", "node2", "node3", "node4"]


@pytest.mark.parametrize("shell_bin", _shell_params())
def test_json_roundtrip_verifies_four_nodes_and_rejects_reused_pid_in_utc_plus_7(
    tmp_path: Path, shell_bin: str
):
    """Real ConvertFrom-Json round-trip against live UTC DateTime in UTC+7 (PS 5.1 & pwsh 7)."""
    entries = [
        {
            **_entry(tmp_path, node_id=f"node{i}", pid=30000 + i, port=8000 + i),
            "start_time_utc": f"2026-11-30T15:00:0{i}.7500000Z",
        }
        for i in range(1, 5)
    ]
    # Add a 5th entry simulating a reused PID whose live process started 5 minutes later.
    reused_entry = {
        **_entry(tmp_path, node_id="node-reused", pid=30099, port=8099),
        "start_time_utc": "2026-11-30T15:00:01.7500000Z",
    }

    pids_file = tmp_path / "nodes-roundtrip.json"
    pids_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "started_at": "2026-11-30T15:00:00.0000000Z",
                "workspace": entries[0]["workspace"],
                "interpreter": entries[0]["interpreter"],
                "nodes": [*entries, reused_entry],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    workspace_ps = entries[0]["workspace"].replace("'", "''")
    interp_ps = entries[0]["interpreter"].replace("'", "''")
    pids_ps = str(pids_file).replace("'", "''")
    lib_ps = str(LIB_SCRIPT).replace("'", "''")

    # Simulate Get-MiniVotingLiveProcessInfo returning real [System.DateTime] (Kind=Utc) values
    # while Stop-MiniVotingNodes loads nodes.json through real ConvertFrom-Json under UTC+7.
    ps_script = f"""
$ErrorActionPreference = 'Stop'
. '{lib_ps}'
$killed = [System.Collections.Generic.List[int]]::new()
$ws = '{workspace_ps}'
$py = '{interp_ps}'

function New-LiveProc([int]$Id, [int]$Port, [datetime]$Utc) {{
    return [PSCustomObject]@{{
        Id             = $Id
        StartTimeUtc   = $Utc
        ExecutablePath = $py
        CommandLine    = (
            "`"$py`" -m uvicorn src.api.app:app " +
            "--app-dir `"$ws`" --host 127.0.0.1 --port $Port"
        )
    }}
}}

$utcKind = [System.DateTimeKind]::Utc
$liveMap = @{{
    30001 = New-LiveProc 30001 8001 ([datetime]::new(2026, 11, 30, 15, 0, 1, 900, $utcKind))
    30002 = New-LiveProc 30002 8002 ([datetime]::new(2026, 11, 30, 15, 0, 2, 750, $utcKind))
    30003 = New-LiveProc 30003 8003 ([datetime]::new(2026, 11, 30, 15, 0, 4, 500, $utcKind))
    30004 = New-LiveProc 30004 8004 ([datetime]::new(2026, 11, 30, 15, 0, 4, 800, $utcKind))
    30099 = New-LiveProc 30099 8099 ([datetime]::new(2026, 11, 30, 15, 5, 1, 750, $utcKind))
}}

$summary = Stop-MiniVotingNodes `
    -PidsFile '{pids_ps}' `
    -ProcessExistsFn {{ param([int]$TargetPid) return $liveMap.ContainsKey($TargetPid) }} `
    -InspectProcessFn {{ param([int]$TargetPid) return $liveMap[$TargetPid] }} `
    -KillProcessFn {{ param([int]$TargetPid, $TargetEntry) $killed.Add($TargetPid) }}

[PSCustomObject]@{{
    summary = $summary
    killed  = @($killed)
}} | ConvertTo-Json -Depth 6
"""

    parsed = _run_ps_json(shell_bin, ps_script, tz="Asia/Ho_Chi_Minh")
    summary = parsed["summary"]
    assert parsed["killed"] == [30001, 30002, 30003, 30004]
    assert summary["StoppedCount"] == 4
    assert summary["SkippedCount"] == 1
    assert summary["RemainingCount"] == 1
    assert summary["PidsFileExists"] is True

    by_pid = {item["Pid"]: item for item in summary["Results"]}
    for pid in (30001, 30002, 30003, 30004):
        assert by_pid[pid]["Action"] == "STOPPED"
        assert by_pid[pid]["Reason"] == "VERIFIED"
    assert by_pid[30099]["Action"] == "SKIPPED"
    assert by_pid[30099]["Reason"] == "START_TIME_MISMATCH"

    remaining = json.loads(pids_file.read_text(encoding="utf-8"))
    assert [n["pid"] for n in remaining["nodes"]] == [30099]


@pytest.mark.parametrize("shell_bin", _shell_params())
def test_start_time_normalization_handles_datetime_datetimeoffset_iso_and_fail_closed(
    tmp_path: Path, shell_bin: str
):
    """Verify UTC normalization for DateTime (Utc/Local), DateTimeOffset, ISO strings & rejects."""
    entry = _entry(tmp_path, node_id="node1", pid=40001, port=8001)
    workspace_ps = entry["workspace"].replace("'", "''")
    interp_ps = entry["interpreter"].replace("'", "''")
    lib_ps = str(LIB_SCRIPT).replace("'", "''")

    ps_script = f"""
$ErrorActionPreference = 'Stop'
. '{lib_ps}'

$ws = '{workspace_ps}'
$py = '{interp_ps}'
$utcKind = [System.DateTimeKind]::Utc
$unspecKind = [System.DateTimeKind]::Unspecified
$liveUtc = [datetime]::new(2026, 11, 30, 15, 0, 1, 800, $utcKind)
$procInfo = [PSCustomObject]@{{
    Id             = 40001
    StartTimeUtc   = $liveUtc
    ExecutablePath = $py
    CommandLine    = (
        "`"$py`" -m uvicorn src.api.app:app " +
        "--app-dir `"$ws`" --host 127.0.0.1 --port 8001"
    )
}}

function Test-Case($StartVal) {{
    $e = [PSCustomObject]@{{
        id             = 'node1'
        pid            = 40001
        start_time_utc = $StartVal
        interpreter    = $py
        workspace      = $ws
        host           = '127.0.0.1'
        port           = 8001
    }}
    return Test-MiniVotingNodeProcess -Entry $e -ProcessInfo $procInfo
}}

$dtUtc = [datetime]::new(2026, 11, 30, 15, 0, 1, 750, $utcKind)
$dtoPlus7 = [System.DateTimeOffset]::new(
    2026, 11, 30, 22, 0, 1, 750, [TimeSpan]::FromHours(7)
)
$dtUnspec = [datetime]::new(2026, 11, 30, 15, 0, 1, 800, $unspecKind)

$cases = [ordered]@{{
    datetime_utc_exact      = Test-Case $dtUtc
    datetime_local_same     = Test-Case ($liveUtc.ToLocalTime())
    datetimeoffset_plus7    = Test-Case $dtoPlus7
    iso_string_z            = Test-Case '2026-11-30T15:00:01.7500000Z'
    iso_string_plus7        = Test-Case '2026-11-30T22:00:01.7500000+07:00'
    within_2s_tolerance     = Test-Case ($liveUtc.AddSeconds(-1.9))
    beyond_2s_tolerance     = Test-Case ($liveUtc.AddSeconds(-2.5))
    datetime_unspecified    = Test-Case $dtUnspec
    string_without_timezone = Test-Case '2026-11-30T15:00:01.800'
    invalid_string          = Test-Case 'not-a-timestamp'
}}

$cases | ConvertTo-Json -Depth 4
"""

    results = _run_ps_json(shell_bin, ps_script, tz="Asia/Ho_Chi_Minh")
    for ok_key in (
        "datetime_utc_exact",
        "datetime_local_same",
        "datetimeoffset_plus7",
        "iso_string_z",
        "iso_string_plus7",
        "within_2s_tolerance",
    ):
        assert results[ok_key]["Verified"] is True, f"{ok_key} failed: {results[ok_key]}"
        assert results[ok_key]["Reason"] == "VERIFIED"

    assert results["beyond_2s_tolerance"]["Verified"] is False
    assert results["beyond_2s_tolerance"]["Reason"] == "START_TIME_MISMATCH"

    for bad_key in ("datetime_unspecified", "string_without_timezone", "invalid_string"):
        assert results[bad_key]["Verified"] is False, f"{bad_key} should fail closed"
        assert results[bad_key]["Reason"] == "UNREADABLE_START_TIME"
