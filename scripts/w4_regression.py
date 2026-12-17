"""Run the MiniVoting matrix once, retaining all pytest outcomes, including skips."""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

import pytest

from scripts.w4_workload import Load

ROOT = Path(__file__).resolve().parents[1]
CASES = tuple(f"T{i:02}" for i in range(1, 31))
# Related integration and fault tests without explicit case IDs in their names.
EXTRA = {
    "test_four_real_processes_leader_and_follower_e2e_commit_and_idempotency": {"T05", "T11"},
    "test_below_quorum_accepted_is_not_committed_and_blocks_pending_conflict": {"T28"},
    "test_three_of_four_quorum_commits_with_one_follower_offline": {"T18"},
    "test_p1_sync_storage_unavailable_keeps_safety_halt_and_storage_busy_recovers": {"T24"},
    "test_p1_concurrent_propose_vote_and_fetched_proposal_blocked_during_sync": {"T24"},
    "test_p2_verified_gap_never_reports_synced_until_missing_block_commits": {"T24"},
    "test_p2_sync_request_budget_enforced_across_probe_fallback_and_fetch": {"T30"},
    "test_p2_sync_run_deadline_aborts_hung_probe_and_releases_sync_lock": {"T30"},
    "test_p2_startup_integrity_reraises_storage_busy_without_halting": {"T26"},
    "test_p2_sync_finally_recovers_from_storage_busy_and_reports_node_halted": {"T24"},
}


def case_ids(name):
    name = name.split("[", 1)[0]
    return {token.upper() for token in name.split("_") if token.upper() in CASES} | EXTRA.get(
        name, set()
    )


def outcome(results):
    if "fail" in results:
        return "fail"
    if not results or "not-run" in results:
        return "not-run"
    return "pass"


class Matrix:
    def __init__(self, selected):
        self.selected = set(selected)
        self.tests = {key: {} for key in CASES}
        self.errors = []

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, config, items):
        keep, drop = [], []
        for item in items:
            ids = case_ids(item.name) & self.selected
            (keep if ids else drop).append(item)
            for key in ids:
                self.tests[key][item.nodeid] = "not-run"
        config.hook.pytest_deselected(items=drop)
        items[:] = keep

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(report.nodeid)

    def pytest_runtest_logreport(self, report):
        for group in self.tests.values():
            if report.nodeid not in group or group[report.nodeid] == "fail":
                continue
            if report.failed:
                group[report.nodeid] = "fail"
            elif report.skipped or hasattr(report, "wasxfail"):
                group[report.nodeid] = "not-run"
            elif report.when == "call":
                group[report.nodeid] = "pass"

    def results(self):
        return {
            key: {"result": outcome(group.values()), "tests": group}
            for key, group in self.tests.items()
        }


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=CASES)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--count", type=int, default=6)
    parser.add_argument("--interval-ms", type=int, default=250)
    parser.add_argument("--max-amount", type=int, default=25)
    parser.add_argument("--ui", action="store_true", help="Run T28 with Playwright and Chrome")
    parser.add_argument("--runner", default=os.getenv("GITHUB_ACTOR", "local"))
    args = parser.parse_args()
    try:
        load = Load(args.seed, args.count, args.interval_ms, args.max_amount)
    except ValueError as exc:
        parser.error(str(exc))
    os.chdir(ROOT)
    sha = git("rev-parse", "HEAD")
    target = ROOT / ".run" / "w4" / (datetime.now().strftime("%Y%m%d-%H%M%S-%f-") + sha[:8])
    target.mkdir(parents=True)
    print(f"Evidence: {target}", flush=True)
    matrix = Matrix(args.cases)
    meta = {
        "run_id": target.name,
        "commit": sha,
        "dirty": bool(git("status", "--porcelain")),
        "runner": args.runner,
        "started_at": timestamp(),
        "load": asdict(load),
        "command": ["python", "-m", "scripts.w4_regression", *sys.argv[1:]],
        "environment": {
            "os": platform.platform(),
            "cpu": platform.processor(),
            "python": platform.python_version(),
            "packages": {
                pkg: version(pkg)
                for pkg in ("pytest", "httpx", "cryptography", "fastapi", "uvicorn")
            },
        },
        "matrix": "docs/test-matrix.md",
        "log": "pytest.log",
    }
    if shutil.which("node"):
        info = "JSON.stringify({node:process.version,ram_bytes:require('node:os').totalmem()})"
        meta["environment"].update(json.loads(subprocess.check_output(["node", "-p", info])))
    os.environ["MINIVOTING_W4_OUTPUT"] = str(target)
    os.environ["MINIVOTING_W4_LOAD"] = json.dumps(meta["load"])
    os.environ["MINIVOTING_W4_UI"] = "1" if args.ui else "0"
    # Keep unrelated flags (including -x or -k) from silently shrinking the matrix.
    os.environ.pop("PYTEST_ADDOPTS", None)
    with (target / "pytest.log").open("w", encoding="utf-8") as log:
        with redirect_stdout(log), redirect_stderr(log):
            code = pytest.main(["tests", "-v", "--tb=short", "--color=no"], plugins=[matrix])
    results = matrix.results()
    for key in ("T27", "T28"):
        results[key]["artifacts"] = sorted(
            path.relative_to(target).as_posix() for path in (target / key).glob("*")
        )
    meta.update(
        ended_at=timestamp(), pytest_exit=int(code), collection_errors=matrix.errors, cases=results
    )
    (target / "report.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    for state in ("pass", "fail", "not-run"):
        print(state, " ".join(k for k in CASES if results[k]["result"] == state))
    incomplete = any(results[k]["result"] != "pass" for k in args.cases)
    return int(code) or (2 if incomplete else 0)


if __name__ == "__main__":
    raise SystemExit(main())
