"""Shared fixtures for core unit tests: a fresh chain with funded demo wallets."""

from dataclasses import dataclass
from pathlib import Path

import pytest

from src.core.canonical import parse_strict_json
from src.core.execution import ChainContext, LedgerSnapshot
from src.core.genesis import build_genesis
from src.core.keys import generate_private_key_hex, public_key_hex
from src.core.models import address_from_public_key
from src.core.primitives import NODE_IDS
from src.core.signing import build_signed_transaction

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs" / "fixtures" / "wire-v1.json"
CHAIN_ID = "minivoting-unit"


@dataclass
class Wallet:
    private_key: str
    address: str


@dataclass
class Chain:
    context: ChainContext
    snapshot: LedgerSnapshot
    alice: Wallet
    bob: Wallet
    carol: Wallet

    def tx(self, sender: Wallet, recipient: Wallet, amount: int, nonce: int, **overrides):
        return build_signed_transaction(
            sender.private_key,
            chain_id=overrides.get("chain_id", self.context.chain_id),
            recipient=recipient.address,
            amount=amount,
            nonce=nonce,
        )


def _wallet() -> Wallet:
    private = generate_private_key_hex()
    return Wallet(private, address_from_public_key(public_key_hex(private)))


@pytest.fixture
def chain() -> Chain:
    """alice=100, bob=50, carol not in genesis (balance 0, nonce 0)."""
    alice, bob, carol = _wallet(), _wallet(), _wallet()
    validators = {node: public_key_hex(generate_private_key_hex()) for node in NODE_IDS}
    record = build_genesis(CHAIN_ID, validators, {alice.address: 100, bob.address: 50})
    context = ChainContext.from_genesis_record(record)
    return Chain(context, LedgerSnapshot.genesis(context), alice, bob, carol)


@pytest.fixture(scope="session")
def wire_fixture():
    return parse_strict_json(FIXTURE_PATH.read_bytes())
