"""Reproducible, sequential transfers for the isolated TV4 regression cluster."""

from dataclasses import asdict, dataclass
from random import Random

from src.core.canonical import canonical_bytes, sha256_hex
from src.core.execution import ChainContext, LedgerSnapshot, execute_block
from src.core.keys import public_key_hex
from src.core.models import address_from_public_key
from src.core.signing import build_signed_transaction


@dataclass(frozen=True)
class Load:
    seed: int = 42
    count: int = 6
    interval_ms: int = 250
    max_amount: int = 25

    def __post_init__(self):
        if any(type(value) is not int for value in asdict(self).values()):
            raise ValueError("Load parameters must be integers")
        if not (0 <= self.seed < 2**32 and 1 <= self.count <= 1000):
            raise ValueError("Expected uint32 seed and 1..1000 transfers")
        if not (0 <= self.interval_ms <= 60000 and 1 <= self.max_amount <= 2**53 - 1):
            raise ValueError("Expected 0..60000 ms interval and positive safe max amount")


def make_plan(record: dict, wallet_keys: list[str], load: Load) -> dict:
    """Same genesis, wallets and load yield identical public bytes, without wall time."""
    context = ChainContext.from_genesis_record(record)
    snapshot = LedgerSnapshot.genesis(context)
    keys = {address_from_public_key(public_key_hex(key)): key for key in wallet_keys}
    addresses = sorted(keys)
    if len(addresses) < 2 or not set(addresses) <= {a["address"] for a in snapshot.accounts}:
        raise ValueError("Need two or more distinct genesis wallets")

    rng = Random(load.seed)
    transfers = []
    for index in range(load.count):
        funded = [a for a in snapshot.accounts if a["address"] in keys and a["balance"]]
        if not funded:
            raise ValueError("No funded wallet in the supplied keys")
        sender = rng.choice(funded)
        tx = build_signed_transaction(
            keys[sender["address"]],
            chain_id=context.chain_id,
            recipient=rng.choice([a for a in addresses if a != sender["address"]]),
            amount=rng.randint(1, min(load.max_amount, sender["balance"])),
            nonce=sender["nonce"] + 1,
        )
        result = execute_block(snapshot, [tx], context)
        transfers.append(
            {
                "offset_ms": index * load.interval_ms,
                "tx": tx,
                "expected_state_hash": result.state_hash,
            }
        )
        # Only the projected accounts are needed to sign the next transfer.
        snapshot = LedgerSnapshot(
            snapshot.committed_height, snapshot.tip_hash, result.state_hash, result.accounts
        )
    plan = {
        "version": 1,
        "chain_id": context.chain_id,
        "genesis_hash": context.genesis_hash,
        "load": asdict(load),
        "transfers": transfers,
        "expected_accounts": [dict(a) for a in snapshot.accounts],
    }
    return {**plan, "digest": sha256_hex(canonical_bytes(plan))}
