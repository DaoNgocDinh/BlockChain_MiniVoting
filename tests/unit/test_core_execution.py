"""Sequential execution and full block validation (T03, T06-T09)."""

import copy

import pytest

from src.core.execution import LedgerSnapshot, build_block, execute_block, validate_block
from src.core.primitives import ValidationError, api_error_code

TS = 1_763_784_000_000


def _expect(code, func, *args):
    with pytest.raises(ValidationError) as exc:
        func(*args)
    assert exc.value.code == code
    return exc.value


def _balances(result):
    return {acc["address"]: (acc["balance"], acc["nonce"]) for acc in result.accounts}


# ------------------------------------------------------------ execute_block --


def test_transfer_moves_coins_increments_nonce_and_creates_recipient(chain):
    result = execute_block(
        chain.snapshot, [chain.tx(chain.alice, chain.carol, 30, 1)], chain.context
    )
    balances = _balances(result)
    assert balances[chain.alice.address] == (70, 1)
    assert balances[chain.carol.address] == (30, 0)
    assert balances[chain.bob.address] == (50, 0)
    assert {acc["address"] for acc in result.changed_accounts} == {
        chain.alice.address,
        chain.carol.address,
    }


def test_consecutive_nonces_of_one_sender_in_one_block(chain):
    txs = [chain.tx(chain.alice, chain.bob, 40, 1), chain.tx(chain.alice, chain.bob, 60, 2)]
    result = execute_block(chain.snapshot, txs, chain.context)
    assert _balances(result)[chain.alice.address] == (0, 2)
    assert _balances(result)[chain.bob.address] == (150, 0)
    assert result.tx_ids == tuple(tx["tx_id"] for tx in txs)


def test_received_coins_can_be_spent_later_in_same_block(chain):
    txs = [chain.tx(chain.alice, chain.carol, 10, 1), chain.tx(chain.carol, chain.bob, 10, 1)]
    result = execute_block(chain.snapshot, txs, chain.context)
    assert _balances(result)[chain.carol.address] == (0, 1)


def test_self_transfer_needs_funds_and_bumps_nonce(chain):
    result = execute_block(chain.snapshot, [chain.tx(chain.bob, chain.bob, 50, 1)], chain.context)
    assert _balances(result)[chain.bob.address] == (50, 1)
    _expect(
        "INSUFFICIENT_FUNDS",
        execute_block,
        chain.snapshot,
        [chain.tx(chain.bob, chain.bob, 51, 1)],
        chain.context,
    )


def test_execution_does_not_mutate_snapshot(chain):
    before = copy.deepcopy([dict(acc) for acc in chain.snapshot.accounts])
    execute_block(chain.snapshot, [chain.tx(chain.alice, chain.bob, 10, 1)], chain.context)
    assert [dict(acc) for acc in chain.snapshot.accounts] == before
    with pytest.raises(TypeError):
        chain.snapshot.accounts[0]["balance"] = 1


def test_execution_is_deterministic_and_conserves_supply(chain):
    txs = [chain.tx(chain.alice, chain.carol, 25, 1), chain.tx(chain.bob, chain.alice, 5, 1)]
    first = execute_block(chain.snapshot, txs, chain.context)
    second = execute_block(chain.snapshot, copy.deepcopy(txs), chain.context)
    assert first == second
    assert sum(acc["balance"] for acc in first.accounts) == 150


@pytest.mark.parametrize("nonce", [2, 5])
def test_t06_nonce_gap_is_rejected(chain, nonce):
    tx = chain.tx(chain.alice, chain.bob, 1, nonce)
    _expect("NONCE_CONFLICT", execute_block, chain.snapshot, [tx], chain.context)


def test_t06_replay_of_committed_transaction_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    block = build_block(chain.snapshot, [tx], chain.context, timestamp_ms=TS)
    result = validate_block(block, chain.snapshot, chain.context)
    after = LedgerSnapshot.from_accounts(1, block["block_hash"], result.accounts)
    _expect("NONCE_CONFLICT", execute_block, after, [tx], chain.context)


def test_t06_overspend_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 101, 1)
    _expect("INSUFFICIENT_FUNDS", execute_block, chain.snapshot, [tx], chain.context)


def test_t06_unknown_sender_has_zero_balance(chain):
    tx = chain.tx(chain.carol, chain.bob, 1, 1)
    _expect("INSUFFICIENT_FUNDS", execute_block, chain.snapshot, [tx], chain.context)


def test_t07_cumulative_overspend_in_one_block_is_rejected(chain):
    txs = [chain.tx(chain.alice, chain.bob, 60, 1), chain.tx(chain.alice, chain.carol, 41, 2)]
    error = _expect("INSUFFICIENT_FUNDS", execute_block, chain.snapshot, txs, chain.context)
    assert "tx 1" in error.detail


def test_t07_same_nonce_twice_in_one_block_is_rejected(chain):
    txs = [chain.tx(chain.alice, chain.bob, 10, 1), chain.tx(chain.alice, chain.carol, 10, 1)]
    _expect("NONCE_CONFLICT", execute_block, chain.snapshot, txs, chain.context)


def test_duplicate_transaction_in_block_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    _expect("DUPLICATE_TX", execute_block, chain.snapshot, [tx, tx], chain.context)


@pytest.mark.parametrize("amount", [0, -5, 2.5, True, 2**53])
def test_t03_invalid_amount_is_rejected_before_execution(chain, amount):
    tx = chain.tx(chain.alice, chain.bob, 1, 1)
    tx["amount"] = amount
    with pytest.raises(ValidationError):
        execute_block(chain.snapshot, [tx], chain.context)


def test_empty_or_oversized_transaction_list_is_rejected(chain):
    _expect("INVALID_BLOCK_SIZE", execute_block, chain.snapshot, [], chain.context)
    limit = chain.context.max_transactions_per_block
    txs = [chain.tx(chain.alice, chain.bob, 1, 1)] * (limit + 1)
    _expect("INVALID_BLOCK_SIZE", execute_block, chain.snapshot, txs, chain.context)


# ----------------------------------------------------------- validate_block --


def test_fixture_block_validates_against_fixture_genesis(wire_fixture):
    from src.core.execution import ChainContext

    context = ChainContext.from_genesis_record(wire_fixture["genesis_record"])
    block = wire_fixture["finalized_block"]["proposal"]["block"]
    result = validate_block(block, LedgerSnapshot.genesis(context), context)
    assert [dict(acc) for acc in result.accounts] == wire_fixture["post_state"]


def test_built_block_round_trips_through_validation(chain):
    txs = [chain.tx(chain.alice, chain.bob, 10, 1)]
    block = build_block(chain.snapshot, txs, chain.context, timestamp_ms=TS)
    result = validate_block(block, chain.snapshot, chain.context)
    assert result.state_hash == block["header"]["state_hash"]


@pytest.mark.parametrize(
    ("field", "value", "code", "expected_api"),
    [
        ("height", 2, "BAD_HEIGHT", "INVALID_BLOCK"),
        ("prev_hash", "1" * 64, "BAD_PREV_HASH", "INVALID_BLOCK"),
        ("proposer_id", "node2", "BAD_PROPOSER", "UNAUTHORIZED_VALIDATOR"),
        ("state_hash", "2" * 64, "STATE_HASH_MISMATCH", "INVALID_BLOCK"),
    ],
)
def test_t08_t09_header_commitments_are_enforced(chain, field, value, code, expected_api):
    from src.core.models import compute_block_hash

    block = build_block(
        chain.snapshot, [chain.tx(chain.alice, chain.bob, 1, 1)], chain.context, timestamp_ms=TS
    )
    block["header"][field] = value
    # Re-hash so the only defect is the semantic one under test.
    block["block_hash"] = compute_block_hash(block["header"])
    error = _expect(code, validate_block, block, chain.snapshot, chain.context)
    assert api_error_code(error.code) == expected_api


def test_build_block_enforces_max_block_bytes(chain):
    from dataclasses import replace

    tiny_context = replace(chain.context, max_block_bytes=128)
    with pytest.raises(ValidationError) as exc:
        build_block(
            chain.snapshot,
            [chain.tx(chain.alice, chain.bob, 1, 1)],
            tiny_context,
            timestamp_ms=TS,
        )
    assert exc.value.code == "BLOCK_TOO_LARGE"


def test_block_with_invalid_transaction_signature_is_rejected(chain):
    from src.core.models import compute_block_hash, compute_tx_list_hash

    tx = chain.tx(chain.alice, chain.bob, 1, 1)
    block = build_block(chain.snapshot, [tx], chain.context, timestamp_ms=TS)
    bad = dict(tx, signature="0" * 128)
    block["transactions"] = [bad]
    block["header"]["tx_list_hash"] = compute_tx_list_hash([bad])
    block["block_hash"] = compute_block_hash(block["header"])
    _expect("INVALID_SIGNATURE", validate_block, block, chain.snapshot, chain.context)


def test_api_error_code_mapping():
    assert api_error_code("NONCE_CONFLICT") == "NONCE_CONFLICT"
    assert api_error_code("BAD_PROPOSER") == "UNAUTHORIZED_VALIDATOR"
    assert api_error_code("WRONG_CHAIN") == "CONTEXT_MISMATCH"
    assert api_error_code("TX_ID_MISMATCH") == "INVALID_TRANSACTION"
    assert api_error_code("TX_ID_MISMATCH", in_block=True) == "INVALID_BLOCK"
