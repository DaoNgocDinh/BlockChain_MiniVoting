"""CLI entry point for the MiniVoting v1 demo wallet.

Examples (repository root):
    .\\.venv\\Scripts\\python.exe scripts/wallet.py keygen --key-file keys/wallets/alice.key
    .\\.venv\\Scripts\\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key
    .\\.venv\\Scripts\\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key `
        --recipient <bob_address> --amount 25 --nonce 1 --output data/tx1.json
    .\\.venv\\Scripts\\python.exe scripts/wallet.py send --tx-file data/tx1.json `
        --node-url http://127.0.0.1:8001
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.wallet_cli import run_cli  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(run_cli())
