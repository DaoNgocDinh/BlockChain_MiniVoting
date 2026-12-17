"""W6 release hygiene and clean-checkout readiness tests (Issue #23)."""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VERIFY_SCRIPT = PROJECT_ROOT / "scripts" / "verify-release.py"


def _load_verify_module() -> Any:
    spec = importlib.util.spec_from_file_location("verify_release", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_minimal_release_tree(dest: Path) -> None:
    """Copy required release files from the repo into a clean isolated directory."""
    mod = _load_verify_module()
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PROJECT_ROOT / ".gitignore", dest / ".gitignore")
    for rel in mod.REQUIRED_RELEASE_FILES:
        src = PROJECT_ROOT / rel
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)


def test_verify_release_passes_on_real_repository_and_sanitizes_json(tmp_path: Path) -> None:
    mod = _load_verify_module()
    out_file = tmp_path / "release-check.json"
    code = mod.main(["--root", str(PROJECT_ROOT), "--output", str(out_file)])
    assert code == 0

    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["passed"] is True
    assert report["checks"]["no_forbidden_release_artifacts"]["ok"] is True
    assert report["checks"]["cluster_config_hygiene"]["ok"] is True
    assert report["checks"]["no_hardcoded_host_paths_or_private_keys"]["ok"] is True
    assert report["checks"]["gitignore_protection"]["ok"] is True
    assert report["checks"]["required_release_deliverables"]["ok"] is True

    # Output JSON must never embed the host absolute repository path.
    raw = out_file.read_text(encoding="utf-8")
    assert str(PROJECT_ROOT) not in raw
    assert str(PROJECT_ROOT).replace("\\", "/") not in raw


@pytest.mark.parametrize(
    ("rel_path", "content", "expected_reason"),
    [
        ("keys/node1.key", "0" * 64, "secret_or_database_file"),
        ("data/node1/ledger.sqlite", "sqlite-bytes", "secret_or_database_file"),
        (".env", "SECRET=1\n", "dotenv_secret_file"),
        ("config/genesis.json", "{}\n", "generated_genesis_artifact"),
        ("config/genesis.sha256", "abc\n", "generated_genesis_artifact"),
        (".run/nodes.json", "{}\n", "runtime_dir:.run"),
    ],
)
def test_verify_release_rejects_forbidden_artifacts_in_unpacked_tree(
    tmp_path: Path,
    rel_path: str,
    content: str,
    expected_reason: str,
) -> None:
    mod = _load_verify_module()
    tree = tmp_path / "release-pkg"
    _build_minimal_release_tree(tree)

    leaked = tree / rel_path
    leaked.parent.mkdir(parents=True, exist_ok=True)
    leaked.write_text(content, encoding="utf-8")

    report = mod.verify_release(tree, scan_tree=True)
    assert report["passed"] is False
    art_check = report["checks"]["no_forbidden_release_artifacts"]
    assert art_check["ok"] is False
    assert any(
        v["path"] == rel_path and v["reason"] == expected_reason for v in art_check["violations"]
    )


def test_verify_release_rejects_absolute_paths_in_config_and_docs(tmp_path: Path) -> None:
    mod = _load_verify_module()
    tree = tmp_path / "release-bad-paths"
    _build_minimal_release_tree(tree)

    # 1. Mutate config/nodes.json to embed an absolute key_path.
    cfg_path = tree / "config" / "nodes.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["nodes"][0]["key_path"] = "/opt/minivoting/node1.key"
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    # 2. Embed a host-specific path and PEM header in a doc file.
    doc_path = tree / "docs" / "deployment.md"
    doc_path.write_text(
        doc_path.read_text(encoding="utf-8")
        + "\nLeaked host path: /home/demo-user/minivoting/\n-----BEGIN PRIVATE KEY-----\n",
        encoding="utf-8",
    )

    report = mod.verify_release(tree, scan_tree=True)
    assert report["passed"] is False
    assert report["checks"]["cluster_config_hygiene"]["ok"] is False
    text_check = report["checks"]["no_hardcoded_host_paths_or_private_keys"]
    assert text_check["ok"] is False
    kinds = {f["kind"] for f in text_check["findings"]}
    assert "posix_home_path" in kinds
    assert "pem_private_key_header" in kinds


def test_verify_release_clean_unpacked_tree_passes(tmp_path: Path) -> None:
    mod = _load_verify_module()
    tree = tmp_path / "release-clean"
    _build_minimal_release_tree(tree)
    assert mod.main(["--root", str(tree), "--scan-tree", "--json"]) == 0
