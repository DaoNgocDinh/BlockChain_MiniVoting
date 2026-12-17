"""Collect reproducible environment, commit, cluster, and fault metadata (Issue #19).

Produces a sanitized JSON metadata record for workload/fault runs and clean-machine
deployment verification. Never reads or emits validator/wallet private keys and never
exposes host-specific absolute directory paths.

Usage (repository root):
    .\\.venv\\Scripts\\python.exe scripts/collect-env-metadata.py
    .\\.venv\\Scripts\\python.exe scripts/collect-env-metadata.py --run-id w5-smoke --seed 42
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api.runtime import load_and_verify_genesis  # noqa: E402
from src.network.config import load_cluster_config  # noqa: E402
from src.network.faults import (  # noqa: E402
    FAULT_CONFIG_ENV_VAR,
    load_fault_injector_from_env,
)

TRACKED_PACKAGES: tuple[str, ...] = (
    "fastapi",
    "uvicorn",
    "httpx",
    "pydantic",
    "cryptography",
    "pytest",
    "ruff",
)


def _run_short_cmd(args: list[str], *, cwd: Path | None = None) -> str | None:
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _collect_git_metadata(project_root: Path) -> dict[str, Any]:
    commit_sha = _run_short_cmd(["git", "rev-parse", "HEAD"], cwd=project_root)
    if commit_sha is None:
        return {
            "available": False,
            "commit_sha": None,
            "short_sha": None,
            "branch": None,
            "dirty": None,
        }
    short_sha = commit_sha[:7]
    branch = _run_short_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_root)
    porcelain = _run_short_cmd(["git", "status", "--porcelain"], cwd=project_root)
    return {
        "available": True,
        "commit_sha": commit_sha,
        "short_sha": short_sha,
        "branch": branch,
        "dirty": bool(porcelain) if porcelain is not None else None,
    }


def _collect_powershell_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {"powershell": None, "pwsh": None}
    ps5 = shutil.which("powershell")
    if ps5 is not None:
        versions["powershell"] = _run_short_cmd(
            [ps5, "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"]
        )
    pwsh = shutil.which("pwsh")
    if pwsh is not None:
        versions["pwsh"] = _run_short_cmd(
            [pwsh, "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"]
        )
    return versions


def _collect_package_versions() -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for pkg in TRACKED_PACKAGES:
        try:
            result[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            result[pkg] = None
    return result


def _collect_timezone_info() -> dict[str, Any]:
    local_now = datetime.now().astimezone()
    offset = local_now.utcoffset()
    offset_hours = round(offset.total_seconds() / 3600.0, 2) if offset is not None else 0.0
    return {
        "tz_name": local_now.tzname() or "UTC",
        "utc_offset_hours": offset_hours,
    }


def _collect_genesis_metadata(genesis_path: Path, expected_chain_id: str) -> dict[str, Any]:
    if not genesis_path.is_file():
        return {
            "present": False,
            "verified": False,
            "genesis_hash": None,
            "validator_count": 0,
            "account_count": 0,
        }
    try:
        validated, genesis_model = load_and_verify_genesis(
            genesis_path,
            expected_chain_id=expected_chain_id,
        )
    except Exception as exc:
        return {
            "present": True,
            "verified": False,
            "genesis_hash": None,
            "validator_count": 0,
            "account_count": 0,
            "error": str(exc),
        }
    return {
        "present": True,
        "verified": True,
        "genesis_hash": genesis_model.genesis_hash,
        "validator_count": len(genesis_model.genesis.validators),
        "account_count": len(genesis_model.genesis.accounts),
        "max_block_bytes": int(validated["genesis"]["max_block_bytes"]),
        "max_transactions_per_block": int(validated["genesis"]["max_transactions_per_block"]),
    }


def _collect_fault_metadata() -> dict[str, Any]:
    raw_env = os.environ.get(FAULT_CONFIG_ENV_VAR, "").strip()
    try:
        injector = load_fault_injector_from_env()
    except Exception as exc:
        return {
            "env_configured": bool(raw_env),
            "enabled": False,
            "error": str(exc),
        }
    if injector is None:
        return {
            "env_configured": bool(raw_env),
            "enabled": False,
            "seed": None,
            "drop_rate": 0.0,
            "delay_ms": 0,
            "delay_jitter_ms": 0,
            "duplicate_rate": 0.0,
            "actions": None,
            "blocked_links": [],
            "partitions": [],
        }
    cfg = injector.snapshot_config()
    return {
        "env_configured": bool(raw_env),
        "enabled": cfg.enabled,
        "seed": cfg.seed,
        "drop_rate": cfg.drop_rate,
        "delay_ms": cfg.delay_ms,
        "delay_jitter_ms": cfg.delay_jitter_ms,
        "duplicate_rate": cfg.duplicate_rate,
        "actions": sorted(cfg.actions) if cfg.actions is not None else None,
        "blocked_links": [list(pair) for pair in sorted(cfg.blocked_links)],
        "partitions": [sorted(group) for group in cfg.partitions],
    }


def collect_environment_metadata(
    *,
    project_root: Path | None = None,
    config_path: Path | None = None,
    genesis_path: Path | None = None,
    run_id: str | None = None,
    seed: int | None = None,
    deployment_mode: str = "single-host-local",
    notes: str | None = None,
    probe_shells: bool = True,
) -> dict[str, Any]:
    """Build sanitized JSON-serializable metadata for deployment, workload, or fault runs."""
    root = Path(project_root).resolve() if project_root is not None else PROJECT_ROOT
    resolved_config = (
        Path(config_path).resolve() if config_path is not None else (root / "config" / "nodes.json")
    )
    resolved_genesis = (
        Path(genesis_path).resolve()
        if genesis_path is not None
        else (root / "config" / "genesis.json")
    )

    cluster = load_cluster_config(resolved_config)
    rt = cluster.runtime
    nodes_public = [
        {
            "id": node.id,
            "host": node.host,
            "port": node.port,
            "data_dir_rel": f"data/{node.id}",
            "key_path_rel": f"keys/{node.id}.key",
        }
        for node in sorted(cluster.nodes.values(), key=lambda item: item.id)
    ]

    return {
        "schema_version": 1,
        "collected_at_utc": datetime.now(UTC).isoformat(),
        "run_id": run_id,
        "seed": seed,
        "deployment_mode": deployment_mode,
        "notes": notes,
        "git": _collect_git_metadata(root),
        "environment": {
            "os": platform.system(),
            "os_release": platform.release(),
            "os_version": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "timezone": _collect_timezone_info(),
            "shells": _collect_powershell_versions() if probe_shells else None,
        },
        "packages": _collect_package_versions(),
        "cluster": {
            "chain_id": cluster.chain_id,
            "leader_id": cluster.leader_id,
            "quorum": cluster.quorum,
            "genesis_status": cluster.genesis_status,
            "runtime_timeouts": {
                "peer_request_timeout_s": rt.peer_request_timeout_s,
                "proposal_timeout_s": rt.proposal_timeout_s,
                "prepare_timeout_s": rt.prepare_timeout_s,
                "commit_timeout_s": rt.commit_timeout_s,
                "stalled_probe_interval_s": rt.stalled_probe_interval_s,
                "stalled_probe_jitter_s": rt.stalled_probe_jitter_s,
            },
            "nodes": nodes_public,
        },
        "genesis": _collect_genesis_metadata(resolved_genesis, cluster.chain_id),
        "fault_injection": _collect_fault_metadata(),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect sanitized MiniVoting environment, commit, and cluster metadata."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to cluster config JSON (default: config/nodes.json).",
    )
    parser.add_argument(
        "--genesis",
        type=Path,
        default=None,
        help="Path to public genesis JSON (default: config/genesis.json).",
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Optional experiment or verification run identifier.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional deterministic workload/fault seed.",
    )
    parser.add_argument(
        "--deployment-mode",
        type=str,
        default="single-host-local",
        help="Deployment topology label (default: single-host-local).",
    )
    parser.add_argument(
        "--notes",
        type=str,
        default=None,
        help="Optional operator note stored in metadata.",
    )
    parser.add_argument(
        "--skip-shell-probe",
        action="store_true",
        help="Skip spawning PowerShell subprocesses to query shell versions.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output JSON file path (prints to stdout when omitted).",
    )
    args = parser.parse_args(argv)

    try:
        payload = collect_environment_metadata(
            config_path=args.config,
            genesis_path=args.genesis,
            run_id=args.run_id,
            seed=args.seed,
            deployment_mode=args.deployment_mode,
            notes=args.notes,
            probe_shells=not args.skip_shell_probe,
        )
    except Exception as exc:
        print(
            json.dumps({"error": {"code": "METADATA_ERROR", "message": str(exc)}}), file=sys.stderr
        )
        return 2

    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
