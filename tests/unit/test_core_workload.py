"""Unit tests for deterministic workload generation and benchmark classification (Issue #17)."""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from src.core.dev_genesis import generate_dev_genesis
from src.core.execution import ChainContext, LedgerSnapshot, execute_block
from src.core.primitives import ValidationError
from src.core.workload import (
    classify_benchmark_outcome,
    generate_invalid_samples,
    generate_valid_workload,
    verify_accounts_match_expected,
)

ROOT = Path(__file__).resolve().parents[2]


def _load_cli_module():
    spec = importlib.util.spec_from_file_location(
        "generate_workload_cli", ROOT / "scripts" / "generate-workload.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generate_valid_workload_is_deterministic_by_seed_and_matches_execution(chain) -> None:
    record = {"genesis": dict(chain.context.genesis), "genesis_hash": chain.context.genesis_hash}
    wallets = {
        "alice": chain.alice.private_key,
        "bob": chain.bob.private_key,
        "carol": chain.carol.private_key,
    }
    first = generate_valid_workload(record, wallets, count=25, seed=2026, max_transfer=5)
    second = generate_valid_workload(record, wallets, count=25, seed=2026, max_transfer=5)
    other = generate_valid_workload(record, wallets, count=25, seed=9999, max_transfer=5)

    assert first == second
    assert first.transactions != other.transactions
    assert len(first.transactions) == 25

    res = execute_block(chain.snapshot, list(first.transactions), chain.context)
    assert res.state_hash == first.expected_state_hash
    assert verify_accounts_match_expected(res.accounts, first) is True
    assert sum(acc["balance"] for acc in first.expected_accounts) == 150


def test_generate_invalid_samples_are_rejected_with_expected_codes(chain) -> None:
    record = {"genesis": dict(chain.context.genesis), "genesis_hash": chain.context.genesis_hash}
    wallets = {"alice": chain.alice.private_key, "bob": chain.bob.private_key}
    samples = generate_invalid_samples(record, wallets)
    assert len(samples) == 5

    for sample in samples:
        with pytest.raises(ValidationError) as exc:
            execute_block(chain.snapshot, [sample.transaction], chain.context)
        assert exc.value.code == sample.expected_error_code


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (200, None, "committed"),
        (202, None, "accepted"),
        (400, "MALFORMED_JSON", "invalid_input"),
        (415, "UNSUPPORTED_MEDIA_TYPE", "invalid_input"),
        (415, "UNSUPPORTED_CONTENT_ENCODING", "invalid_input"),
        (422, "INVALID_SIGNATURE", "invalid_input"),
        (422, "INVALID_TRANSACTION", "invalid_input"),
        (422, "INTEGER_OUT_OF_RANGE", "invalid_input"),
        (409, "WRONG_CHAIN", "invalid_input"),
        (409, "NONCE_CONFLICT", "invalid_input"),
        (409, "INSUFFICIENT_FUNDS", "invalid_input"),
        (409, "PENDING_CONFLICT", "invalid_input"),
        (409, "CONTEXT_MISMATCH", "invalid_input"),
        (413, "PAYLOAD_TOO_LARGE", "invalid_input"),
        (429, "MEMPOOL_FULL", "system_error"),
        (503, "STORAGE_BUSY", "system_error"),
        (503, "NODE_HALTED", "system_error"),
        (500, None, "system_error"),
        (None, None, "system_error"),
    ],
)
def test_classify_benchmark_outcome_separates_invalid_input_from_system_error(
    status: int | None, code: str | None, expected: str
) -> None:
    assert classify_benchmark_outcome(status, code) == expected


def test_generate_workload_cli_outputs_public_json_without_private_keys(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "nodes.json", tmp_path / "config" / "nodes.json")
    record = generate_dev_genesis(tmp_path)

    cli = _load_cli_module()
    out_file = tmp_path / "data" / "workload.json"
    exit_code = cli.main(
        [
            "--genesis",
            str(tmp_path / "config" / "genesis.json"),
            "--wallets-dir",
            str(tmp_path / "keys" / "wallets"),
            "--count",
            "15",
            "--seed",
            "7",
            "--output",
            str(out_file),
        ]
    )
    assert exit_code == 0

    text = out_file.read_text(encoding="utf-8")
    for key_file in (tmp_path / "keys").rglob("*.key"):
        assert key_file.read_text(encoding="utf-8").strip() not in text

    payload = json.loads(text)
    assert payload["seed"] == 7
    assert payload["count"] == 15
    assert len(payload["valid_transactions"]) == 15
    assert len(payload["invalid_samples"]) == 5

    ctx = ChainContext.from_genesis_record(record)
    res = execute_block(LedgerSnapshot.genesis(ctx), payload["valid_transactions"], ctx)
    assert res.state_hash == payload["expected_final_state"]["state_hash"]


def test_generate_workload_cli_returns_clean_error_when_genesis_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _load_cli_module()
    code = cli.main(
        [
            "--genesis",
            str(tmp_path / "missing-genesis.json"),
            "--wallets-dir",
            str(tmp_path / "keys" / "wallets"),
            "--output",
            str(tmp_path / "out.json"),
        ]
    )
    assert code == 2
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "IO_ERROR"
