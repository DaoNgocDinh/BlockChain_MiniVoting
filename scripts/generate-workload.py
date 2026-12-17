"""CLI: generate reproducible signed benchmark workload JSON from local dev genesis & wallets.

Usage (repository root):
    .\\.venv\\Scripts\\python.exe scripts/generate-workload.py --count 20 --seed 42 `
        --output data/workload-seed42.json

Outputs ONLY public signed transactions, labeled invalid samples and expected
final state. Private keys are read from keys/wallets/*.key and never written.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.genesis import load_genesis_record  # noqa: E402
from src.core.primitives import ValidationError, check_hash32  # noqa: E402
from src.core.workload import generate_invalid_samples, generate_valid_workload  # noqa: E402


def _load_wallet_keys(wallets_dir: Path) -> dict[str, str]:
    if not wallets_dir.is_dir():
        raise ValidationError("WALLETS_NOT_FOUND", f"wallets dir not found: {wallets_dir}")
    keys: dict[str, str] = {}
    for key_file in sorted(wallets_dir.glob("*.key")):
        keys[key_file.stem] = check_hash32(
            key_file.read_text(encoding="utf-8").strip(), str(key_file)
        )
    if len(keys) < 2:
        raise ValidationError(
            "INSUFFICIENT_WALLETS", f"need at least 2 .key files in {wallets_dir}"
        )
    return keys


def build_workload_payload(
    genesis_path: Path,
    wallets_dir: Path,
    *,
    count: int,
    seed: int,
    max_transfer: int = 10,
) -> dict[str, Any]:
    sha_path = genesis_path.with_suffix(".sha256")
    trusted_hash = sha_path.read_text(encoding="utf-8").strip() if sha_path.is_file() else None
    record = load_genesis_record(genesis_path, trusted_hash)
    wallet_keys = _load_wallet_keys(wallets_dir)
    bundle = generate_valid_workload(
        record, wallet_keys, count=count, seed=seed, max_transfer=max_transfer
    )
    invalids = generate_invalid_samples(record, wallet_keys)
    return {
        "schema_version": 1,
        "chain_id": bundle.chain_id,
        "genesis_hash": bundle.genesis_hash,
        "seed": bundle.seed,
        "count": len(bundle.transactions),
        "valid_transactions": list(bundle.transactions),
        "invalid_samples": [
            {
                "label": sample.label,
                "expected_error_code": sample.expected_error_code,
                "transaction": sample.transaction,
            }
            for sample in invalids
        ],
        "expected_final_state": {
            "state_hash": bundle.expected_state_hash,
            "accounts": list(bundle.expected_accounts),
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate reproducible MiniVoting v1 workload JSON"
    )
    parser.add_argument("--genesis", type=Path, default=PROJECT_ROOT / "config" / "genesis.json")
    parser.add_argument("--wallets-dir", type=Path, default=PROJECT_ROOT / "keys" / "wallets")
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-transfer", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        payload = build_workload_payload(
            args.genesis,
            args.wallets_dir,
            count=args.count,
            seed=args.seed,
            max_transfer=args.max_transfer,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except ValidationError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.detail}}), file=sys.stderr)
        return 2
    except OSError as exc:
        print(json.dumps({"error": {"code": "IO_ERROR", "message": str(exc)}}), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "output": str(args.output),
                "seed": payload["seed"],
                "valid_count": payload["count"],
                "invalid_count": len(payload["invalid_samples"]),
                "expected_state_hash": payload["expected_final_state"]["state_hash"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
