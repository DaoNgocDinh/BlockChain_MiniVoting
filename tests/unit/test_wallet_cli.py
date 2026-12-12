"""Unit tests for the MiniVoting v1 demo wallet CLI."""

import json
import shutil
from pathlib import Path

import pytest

from src.core.canonical import canonical_bytes
from src.core.execution import execute_block, verify_transaction
from src.core.wallet_cli import run_cli

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def cli_project(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "nodes.json", tmp_path / "config" / "nodes.json")
    return tmp_path


def test_keygen_creates_key_without_leaking_private_seed_and_is_idempotent(
    cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = cli_project / "keys" / "wallets" / "alice.key"
    assert run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project) == 0
    first_out = capsys.readouterr().out
    first = json.loads(first_out)
    private_seed = key_file.read_text(encoding="utf-8").strip()

    assert first["created"] is True
    assert private_seed not in first_out
    assert len(first["address"]) == 64

    assert run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["created"] is False
    assert second["address"] == first["address"]

    assert (
        run_cli(["keygen", "--key-file", str(key_file), "--force"], project_root=cli_project) == 0
    )
    forced = json.loads(capsys.readouterr().out)
    assert forced["created"] is True
    assert forced["address"] != first["address"]


def test_address_matches_keygen_and_missing_key_returns_error(
    cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = cli_project / "keys" / "wallets" / "bob.key"
    run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project)
    created = json.loads(capsys.readouterr().out)

    assert run_cli(["address", "--key-file", str(key_file)], project_root=cli_project) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected == {"public_key": created["public_key"], "address": created["address"]}

    missing = cli_project / "keys" / "wallets" / "missing.key"
    assert run_cli(["address", "--key-file", str(missing)], project_root=cli_project) == 2
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "KEY_NOT_FOUND"


def test_sign_produces_valid_executable_transaction(
    chain, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    alice_key = tmp_path / "alice.key"
    alice_key.write_text(chain.alice.private_key + "\n", encoding="utf-8")
    tx_file = tmp_path / "tx.json"

    exit_code = run_cli(
        [
            "sign",
            "--key-file",
            str(alice_key),
            "--recipient",
            chain.bob.address,
            "--amount",
            "25",
            "--nonce",
            "1",
            "--chain-id",
            chain.context.chain_id,
            "--output",
            str(tx_file),
        ],
        project_root=tmp_path,
    )
    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    saved = json.loads(tx_file.read_text(encoding="utf-8"))
    assert printed == saved

    verify_transaction(saved, chain.context)
    result = execute_block(chain.snapshot, [saved], chain.context)
    balances = {acc["address"]: acc["balance"] for acc in result.accounts}
    assert balances[chain.alice.address] == 75
    assert balances[chain.bob.address] == 75


def test_sign_uses_default_chain_id_from_nodes_config(
    cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = cli_project / "keys" / "wallets" / "alice.key"
    run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project)
    capsys.readouterr()

    exit_code = run_cli(
        [
            "sign",
            "--key-file",
            str(key_file),
            "--recipient",
            "b" * 64,
            "--amount",
            "10",
            "--nonce",
            "1",
        ],
        project_root=cli_project,
    )
    assert exit_code == 0
    tx = json.loads(capsys.readouterr().out)
    assert tx["chain_id"] == "minivoting-dev"


@pytest.mark.parametrize(
    ("recipient", "amount", "nonce", "expected_code"),
    [
        ("b" * 64, "0", "1", "INTEGER_OUT_OF_RANGE"),
        ("b" * 64, "-5", "1", "INTEGER_OUT_OF_RANGE"),
        ("b" * 64, "10", "0", "INTEGER_OUT_OF_RANGE"),
        ("BAD_HEX", "10", "1", "INVALID_HEX"),
    ],
)
def test_sign_rejects_invalid_inputs(
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    recipient: str,
    amount: str,
    nonce: str,
    expected_code: str,
) -> None:
    key_file = cli_project / "keys" / "wallets" / "alice.key"
    run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project)
    capsys.readouterr()

    code = run_cli(
        [
            "sign",
            "--key-file",
            str(key_file),
            "--recipient",
            recipient,
            "--amount",
            amount,
            "--nonce",
            nonce,
        ],
        project_root=cli_project,
    )
    assert code == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == expected_code


def test_send_posts_canonical_bytes_and_distinguishes_accepted_from_committed(
    cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = cli_project / "keys" / "wallets" / "alice.key"
    tx_file = cli_project / "tx.json"
    run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project)
    run_cli(
        [
            "sign",
            "--key-file",
            str(key_file),
            "--recipient",
            "c" * 64,
            "--amount",
            "15",
            "--nonce",
            "1",
            "--output",
            str(tx_file),
        ],
        project_root=cli_project,
    )
    capsys.readouterr()
    tx = json.loads(tx_file.read_text(encoding="utf-8"))

    captured: dict[str, object] = {}

    def fake_sender(url: str, body: bytes, timeout_s: float) -> tuple[int, dict[str, str]]:
        captured["url"] = url
        captured["body"] = body
        captured["timeout"] = timeout_s
        return 202, {"tx_id": tx["tx_id"], "status": "accepted"}

    code = run_cli(
        ["send", "--tx-file", str(tx_file), "--node-url", "http://127.0.0.1:8001"],
        project_root=cli_project,
        sender=fake_sender,
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert captured["url"] == "http://127.0.0.1:8001/transactions"
    assert captured["body"] == canonical_bytes(tx)
    assert out["finality_note"] == "accepted_not_committed"


def test_send_handles_api_rejection_and_blocks_non_loopback_http(
    cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = cli_project / "keys" / "wallets" / "alice.key"
    tx_file = cli_project / "tx.json"
    run_cli(["keygen", "--key-file", str(key_file)], project_root=cli_project)
    run_cli(
        [
            "sign",
            "--key-file",
            str(key_file),
            "--recipient",
            "d" * 64,
            "--amount",
            "5",
            "--nonce",
            "1",
            "--output",
            str(tx_file),
        ],
        project_root=cli_project,
    )
    capsys.readouterr()

    def reject_sender(_url: str, _body: bytes, _timeout: float) -> tuple[int, dict[str, object]]:
        return 409, {"detail": {"code": "NONCE_CONFLICT"}}

    code = run_cli(
        ["send", "--tx-file", str(tx_file), "--node-url", "https://validator.example.org"],
        project_root=cli_project,
        sender=reject_sender,
    )
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["finality_note"] == "rejected_or_unavailable"

    bad_url = run_cli(
        ["send", "--tx-file", str(tx_file), "--node-url", "http://192.168.1.10:8001"],
        project_root=cli_project,
        sender=reject_sender,
    )
    assert bad_url == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "INSECURE_URL"


def test_bounded_http_response_reader_enforces_size_limit() -> None:
    import io

    from src.core.primitives import ValidationError
    from src.core.wallet_cli import MAX_HTTP_RESPONSE_BYTES, _read_bounded_response

    ok_payload = b"a" * MAX_HTTP_RESPONSE_BYTES
    assert _read_bounded_response(io.BytesIO(ok_payload)) == ok_payload

    oversized = b"a" * (MAX_HTTP_RESPONSE_BYTES + 1)
    with pytest.raises(ValidationError) as exc:
        _read_bounded_response(io.BytesIO(oversized))
    assert exc.value.code == "RESPONSE_TOO_LARGE"
