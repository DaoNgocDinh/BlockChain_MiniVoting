"""Demo wallet CLI for key generation, address inspection, signing and submission.

Uses the exact same serialization, hashing and Ed25519 signing rules as core.
Private keys are read from/written to local files only and are never printed.
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from src.core.canonical import canonical_bytes, parse_strict_json
from src.core.keys import generate_private_key_hex, load_or_create_private_key, public_key_hex
from src.core.models import address_from_public_key, validate_transaction
from src.core.primitives import ValidationError, check_chain_id, check_hash32, check_positive_uint
from src.core.signing import build_signed_transaction

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_HTTP_RESPONSE_BYTES = 64 * 1024
HttpSender = Callable[[str, bytes, float], tuple[int, Any]]


def _read_private_key(path: Path) -> str:
    target = Path(path)
    if not target.is_file():
        raise ValidationError("KEY_NOT_FOUND", f"key file not found: {target}")
    text = target.read_text(encoding="utf-8").strip()
    return check_hash32(text, "private_key")


def _resolve_chain_id(explicit: str | None, project_root: Path) -> str:
    if explicit is not None:
        return check_chain_id(explicit)
    nodes_path = Path(project_root) / "config" / "nodes.json"
    if not nodes_path.is_file():
        raise ValidationError("MISSING_CHAIN_ID", "pass --chain-id or provide config/nodes.json")
    config = parse_strict_json(nodes_path.read_bytes())
    return check_chain_id(config.get("chain_id"))


def _validate_node_url(node_url: str) -> str:
    parsed = urllib.parse.urlsplit(node_url.strip())
    host = (parsed.hostname or "").lower()
    # Enforce HTTPS for non-local targets; allow HTTP only on local loopback for dev cluster.
    if parsed.scheme == "https":
        if not host:
            raise ValidationError("INVALID_URL", "missing host in --node-url")
    elif parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        pass
    else:
        raise ValidationError(
            "INSECURE_URL", "only https:// or loopback http://127.0.0.1 is allowed"
        )
    base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    return f"{base}/transactions"


def _read_bounded_response(stream: Any, limit: int = MAX_HTTP_RESPONSE_BYTES) -> bytes:
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValidationError("RESPONSE_TOO_LARGE", f"HTTP response exceeds {limit} bytes")
    return raw


def _default_http_post(url: str, body: bytes, timeout_s: float) -> tuple[int, Any]:
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
            raw = _read_bounded_response(response)
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = _read_bounded_response(exc)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {"raw_error": raw.decode("utf-8", errors="replace")}
        return exc.code, payload
    except urllib.error.URLError as exc:
        raise ValidationError("NETWORK_ERROR", str(exc.reason)) from exc


def cmd_keygen(key_file: Path, *, force: bool = False) -> dict[str, Any]:
    target = Path(key_file)
    if force:
        target.parent.mkdir(parents=True, exist_ok=True)
        private_hex = generate_private_key_hex()
        target.write_text(private_hex + "\n", encoding="utf-8")
        created = True
    else:
        private_hex, created = load_or_create_private_key(target)
    pub = public_key_hex(private_hex)
    return {
        "key_file": str(target),
        "created": created,
        "public_key": pub,
        "address": address_from_public_key(pub),
    }


def cmd_address(key_file: Path) -> dict[str, str]:
    pub = public_key_hex(_read_private_key(key_file))
    return {"public_key": pub, "address": address_from_public_key(pub)}


def cmd_sign(
    key_file: Path,
    *,
    recipient: str,
    amount: int,
    nonce: int,
    chain_id: str,
    output: Path | None = None,
) -> dict[str, Any]:
    private_hex = _read_private_key(key_file)
    tx = build_signed_transaction(
        private_hex,
        chain_id=check_chain_id(chain_id),
        recipient=check_hash32(recipient, "recipient"),
        amount=check_positive_uint(amount, "amount"),
        nonce=check_positive_uint(nonce, "nonce"),
    )
    validated = validate_transaction(tx, chain_id)
    if output is not None:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(validated, indent=2) + "\n", encoding="utf-8")
    return validated


def cmd_send(
    tx: dict[str, Any],
    *,
    node_url: str,
    timeout_s: float = 5.0,
    sender: HttpSender = _default_http_post,
) -> dict[str, Any]:
    validated = validate_transaction(tx)
    endpoint = _validate_node_url(node_url)
    status_code, response_body = sender(endpoint, canonical_bytes(validated), timeout_s)
    # Surface explicit finality reminder so 202 accepted is never mistaken for committed.
    if status_code == 202:
        note = "accepted_not_committed"
    elif status_code == 200:
        note = "already_committed"
    else:
        note = "rejected_or_unavailable"
    return {
        "http_status": status_code,
        "finality_note": note,
        "tx_id": validated["tx_id"],
        "response": response_body,
    }


def _parse_int_arg(raw: str) -> int:
    try:
        return int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {raw!r}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MiniVoting v1 demo wallet CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    keygen = sub.add_parser("keygen", help="Create or load an Ed25519 wallet key file")
    keygen.add_argument("--key-file", type=Path, required=True)
    keygen.add_argument("--force", action="store_true", help="Overwrite existing key file")

    addr = sub.add_parser("address", help="Print public key and address for a key file")
    addr.add_argument("--key-file", type=Path, required=True)

    sign = sub.add_parser("sign", help="Create and sign a v1 Transaction JSON")
    sign.add_argument("--key-file", type=Path, required=True)
    sign.add_argument("--recipient", required=True)
    sign.add_argument("--amount", type=_parse_int_arg, required=True)
    sign.add_argument("--nonce", type=_parse_int_arg, required=True)
    sign.add_argument("--chain-id", default=None)
    sign.add_argument("--output", type=Path, default=None)

    send = sub.add_parser("send", help="Submit a signed transaction to POST /transactions")
    send.add_argument("--node-url", default="http://127.0.0.1:8001")
    send.add_argument("--timeout", type=float, default=5.0)
    send.add_argument("--tx-file", type=Path, required=True)
    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    sender: HttpSender = _default_http_post,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            result = cmd_keygen(args.key_file, force=args.force)
        elif args.command == "address":
            result = cmd_address(args.key_file)
        elif args.command == "sign":
            chain_id = _resolve_chain_id(args.chain_id, project_root)
            result = cmd_sign(
                args.key_file,
                recipient=args.recipient,
                amount=args.amount,
                nonce=args.nonce,
                chain_id=chain_id,
                output=args.output,
            )
        else:
            if not args.tx_file.is_file():
                raise ValidationError("TX_FILE_NOT_FOUND", f"missing tx file: {args.tx_file}")
            tx = parse_strict_json(args.tx_file.read_bytes())
            result = cmd_send(tx, node_url=args.node_url, timeout_s=args.timeout, sender=sender)
            print(json.dumps(result, indent=2))
            return 0 if result["http_status"] in (200, 202) else 1
    except ValidationError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.detail}}), file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2))
    return 0
