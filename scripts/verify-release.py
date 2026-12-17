#!/usr/bin/env python3
"""Verify release hygiene, config safety, and required deliverables (TV3 W6 — Issue #23).

Checks that a repository checkout or release tree contains no private keys,
local SQLite databases, `.env` files, generated genesis artifacts, or
author-specific host paths, and validates `config/nodes.json`, `.gitignore`,
and required operational files.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_EXTENSIONS = (
    ".key",
    ".pem",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
    ".db",
    ".db-wal",
    ".db-shm",
)

FORBIDDEN_EXACT_FILES = frozenset(
    {
        "config/genesis.json",
        "config/genesis.sha256",
    }
)

FORBIDDEN_DIR_PREFIXES = (
    ".run/",
    "keys/",
    ".venv/",
    "venv/",
    "node_modules/",
    "frontend/node_modules/",
    "data/node1/",
    "data/node2/",
    "data/node3/",
    "data/node4/",
)

ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})

REQUIRED_RELEASE_FILES = (
    "README.md",
    "CONTRIBUTING.md",
    "requirements-lock.txt",
    "config/nodes.json",
    "docs/deployment.md",
    "docs/report/deployment.md",
    "docs/demo/w6-restart-sync-demo.md",
    "scripts/README.md",
    "scripts/generate-genesis.py",
    "scripts/wallet.py",
    "scripts/run-node.ps1",
    "scripts/start-all-nodes.ps1",
    "scripts/status-nodes.ps1",
    "scripts/stop-all-nodes.ps1",
    "scripts/node-process-lib.ps1",
    "scripts/collect-env-metadata.py",
    "scripts/verify-release.py",
    "frontend/.nvmrc",
    "frontend/package-lock.json",
)

REQUIRED_GITIGNORE_TOKENS = (
    ".venv/",
    "node_modules/",
    ".env",
    "*.key",
    "keys/",
    "data/",
    ".run/",
    "config/genesis.json",
    "config/genesis.sha256",
)

# Written with character classes so this detector script never self-matches host-path regexes.
HOST_PATH_PATTERNS = (
    ("windows_users_path", re.compile(r"[A-Za-z]:[\\/]Users[\\/]", re.IGNORECASE)),
    ("windows_study_path", re.compile(r"[A-Za-z]:[\\/]Study[\\/]", re.IGNORECASE)),
    (
        "posix_home_path",
        re.compile(r"(?:^|[\s'\"(`])/(?:Users|home)/[^/\s'\"`)]+/"),
    ),
    (
        "pem_private_key_header",
        re.compile(r"-----\s*BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY\s*-----"),
    ),
)

TEXT_SCAN_ROOTS = (
    "README.md",
    "CONTRIBUTING.md",
    "config/nodes.json",
    "docs/",
    "scripts/",
    "experiments/README.md",
    "experiments/runs/",
)

TEXT_SCAN_EXTENSIONS = frozenset({".md", ".json", ".py", ".ps1", ".mjs", ".html", ".csv", ".txt"})


def _collect_git_metadata(root: Path) -> dict[str, Any]:
    def _git(*args: str) -> str | None:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=root,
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

    commit_sha = _git("rev-parse", "HEAD")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    status = _git("status", "--porcelain")
    return {
        "commit_sha": commit_sha,
        "short_sha": commit_sha[:7] if commit_sha else None,
        "branch": branch,
        "dirty": bool(status) if commit_sha is not None and status is not None else None,
    }


def _list_release_files(root: Path, *, scan_tree: bool) -> tuple[str, list[str]]:
    if not scan_tree:
        try:
            proc = subprocess.run(
                ["git", "ls-files"],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                files = sorted(
                    line.strip().replace("\\", "/")
                    for line in proc.stdout.splitlines()
                    if line.strip()
                )
                return "git_tracked", files
        except (OSError, subprocess.SubprocessError):
            pass

    discovered: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        discovered.append(rel)
    return "filesystem_tree", sorted(discovered)


def _is_forbidden_artifact(rel_path: str) -> str | None:
    lower = rel_path.lower()
    basename = Path(rel_path).name.lower()

    if lower in FORBIDDEN_EXACT_FILES:
        return "generated_genesis_artifact"
    if basename == ".env" or (
        basename.startswith(".env.") and basename not in ALLOWED_ENV_TEMPLATES
    ):
        return "dotenv_secret_file"
    if any(lower.endswith(ext) for ext in FORBIDDEN_EXTENSIONS):
        return "secret_or_database_file"
    if basename != ".gitkeep":
        for prefix in FORBIDDEN_DIR_PREFIXES:
            if lower.startswith(prefix):
                return f"runtime_dir:{prefix.rstrip('/')}"
    return None


def _check_forbidden_artifacts(files: list[str]) -> dict[str, Any]:
    violations: list[dict[str, str]] = []
    for rel in files:
        reason = _is_forbidden_artifact(rel)
        if reason is not None:
            violations.append({"path": rel, "reason": reason})
    return {
        "ok": len(violations) == 0,
        "files_checked": len(files),
        "violations": violations,
    }


def _is_safe_relative_path(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip()
    if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text):
        return False
    parts = Path(text.replace("\\", "/")).parts
    return bool(parts) and ".." not in parts


def _check_cluster_config(root: Path) -> dict[str, Any]:
    config_path = root / "config" / "nodes.json"
    errors: list[str] = []
    if not config_path.is_file():
        return {"ok": False, "errors": ["missing config/nodes.json"]}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "errors": [f"invalid JSON in config/nodes.json: {exc}"]}

    if not isinstance(raw, dict):
        return {"ok": False, "errors": ["config/nodes.json must be a JSON object"]}

    if not isinstance(raw.get("chain_id"), str) or not raw["chain_id"].strip():
        errors.append("chain_id must be a non-empty string")
    if raw.get("leader_id") != "node1":
        errors.append(f"leader_id must be 'node1', got {raw.get('leader_id')!r}")
    if raw.get("quorum") != 3 or isinstance(raw.get("quorum"), bool):
        errors.append(f"quorum must be integer 3, got {raw.get('quorum')!r}")

    nodes = raw.get("nodes")
    if not isinstance(nodes, list):
        errors.append("nodes must be a list")
        return {"ok": False, "errors": errors}

    expected_ids = ["node1", "node2", "node3", "node4"]
    actual_ids = [n.get("id") for n in nodes if isinstance(n, dict)]
    if actual_ids != expected_ids:
        errors.append(f"nodes must be ordered {expected_ids}, got {actual_ids}")

    ports: set[int] = set()
    for node in nodes:
        if not isinstance(node, dict):
            errors.append("node entry must be an object")
            continue
        nid = str(node.get("id", "<unknown>"))
        host = node.get("host")
        if host not in ("127.0.0.1", "localhost"):
            errors.append(f"{nid}: host must be loopback, got {host!r}")
        port = node.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            errors.append(f"{nid}: invalid port {port!r}")
        elif port in ports:
            errors.append(f"{nid}: duplicate port {port}")
        else:
            ports.add(port)
        if not _is_safe_relative_path(node.get("data_dir")):
            errors.append(f"{nid}: data_dir must be a safe relative path")
        if not _is_safe_relative_path(node.get("key_path")):
            errors.append(f"{nid}: key_path must be a safe relative path")

    return {
        "ok": len(errors) == 0,
        "node_count": len(nodes),
        "ports": sorted(ports),
        "errors": errors,
    }


def _should_scan_text(rel: str) -> bool:
    if rel == "scripts/verify-release.py":
        return False
    if Path(rel).suffix.lower() not in TEXT_SCAN_EXTENSIONS:
        return False
    return any(rel == prefix or rel.startswith(prefix) for prefix in TEXT_SCAN_ROOTS)


def _check_text_hygiene(root: Path, files: list[str]) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    scanned = 0
    for rel in files:
        if not _should_scan_text(rel):
            continue
        path = root / rel
        if not path.is_file():
            continue
        scanned += 1
        text = path.read_text(encoding="utf-8", errors="replace")
        for kind, pat in HOST_PATH_PATTERNS:
            for match in pat.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                findings.append({"path": rel, "line": line_no, "kind": kind})
    return {
        "ok": len(findings) == 0,
        "files_scanned": scanned,
        "findings": findings,
    }


def _check_gitignore(root: Path) -> dict[str, Any]:
    gitignore = root / ".gitignore"
    if not gitignore.is_file():
        return {"ok": False, "missing_rules": list(REQUIRED_GITIGNORE_TOKENS)}
    lines = {line.strip() for line in gitignore.read_text(encoding="utf-8").splitlines()}
    missing = [token for token in REQUIRED_GITIGNORE_TOKENS if token not in lines]
    return {"ok": len(missing) == 0, "missing_rules": missing}


def _check_required_deliverables(root: Path) -> dict[str, Any]:
    missing = [rel for rel in REQUIRED_RELEASE_FILES if not (root / rel).is_file()]
    return {
        "ok": len(missing) == 0,
        "required_count": len(REQUIRED_RELEASE_FILES),
        "missing": missing,
    }


def verify_release(root: Path, *, scan_tree: bool = False) -> dict[str, Any]:
    resolved_root = root.resolve()
    scan_mode, files = _list_release_files(resolved_root, scan_tree=scan_tree)
    checks = {
        "no_forbidden_release_artifacts": _check_forbidden_artifacts(files),
        "cluster_config_hygiene": _check_cluster_config(resolved_root),
        "no_hardcoded_host_paths_or_private_keys": _check_text_hygiene(resolved_root, files),
        "gitignore_protection": _check_gitignore(resolved_root),
        "required_release_deliverables": _check_required_deliverables(resolved_root),
    }
    passed = all(bool(item["ok"]) for item in checks.values())
    return {
        "schema_version": 1,
        "verified_at_utc": datetime.now(UTC).isoformat(),
        "scan_mode": scan_mode,
        "git": _collect_git_metadata(resolved_root),
        "passed": passed,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify MiniVoting release hygiene, config safety, and required deliverables."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository or unpacked release directory to verify (default: repo root).",
    )
    parser.add_argument(
        "--scan-tree",
        action="store_true",
        help=(
            "Walk filesystem tree instead of git ls-files "
            "(for unpacked archives / clean checkouts)."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print sanitized JSON report to stdout.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path for the sanitized JSON report.",
    )
    args = parser.parse_args(argv)

    report = verify_release(args.root, scan_tree=args.scan_tree)
    encoded = json.dumps(report, indent=2, ensure_ascii=False) + "\n"

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8", newline="\n")

    if args.json:
        print(encoded, end="")
    else:
        status_label = "PASS" if report["passed"] else "FAIL"
        sha = report["git"].get("short_sha") or "no-git"
        mode = report["scan_mode"]
        print(
            f"=== MINIVOTING RELEASE VERIFICATION: {status_label} (commit={sha}, mode={mode}) ==="
        )
        for name, detail in report["checks"].items():
            mark = "PASS" if detail["ok"] else "FAIL"
            print(f"  [{mark}] {name}")
            if not detail["ok"]:
                print(f"         {json.dumps(detail, ensure_ascii=False)}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
