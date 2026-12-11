"""CLI: generate validator/wallet dev keys and the public genesis record.

Usage (repository root):
    .\\.venv\\Scripts\\python.exe scripts/generate-genesis.py
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.dev_genesis import generate_dev_genesis  # noqa: E402


def main() -> None:
    record = generate_dev_genesis(PROJECT_ROOT)
    print("Wrote config/genesis.json and config/genesis.sha256")
    print(f"genesis_hash = {record['genesis_hash']}")
    print("Private keys are under keys/ (git-ignored). Never commit them.")


if __name__ == "__main__":
    main()
