"""Ed25519 signatures and domain separation (T02, T14 core part)."""

import copy

import pytest

from src.core.canonical import signing_bytes
from src.core.execution import ChainContext, verify_transaction
from src.core.models import compute_tx_id, signed_context
from src.core.primitives import ValidationError
from src.core.signing import (
    context_signing_bytes,
    sign_message,
    transaction_signing_bytes,
    verify_signature,
)


def _expect(code, func, *args):
    with pytest.raises(ValidationError) as exc:
        func(*args)
    assert exc.value.code == code


def test_fixture_transaction_signature_verifies(wire_fixture):
    context = ChainContext.from_genesis_record(wire_fixture["genesis_record"])
    verify_transaction(wire_fixture["transaction"], context)


def test_fixture_votes_and_proposal_verify_with_registry_keys(wire_fixture):
    context = ChainContext.from_genesis_record(wire_fixture["genesis_record"])
    proposal = wire_fixture["finalized_block"]["proposal"]
    messages = [proposal, *wire_fixture["prepare_votes"], *wire_fixture["commit_votes"]]
    for message in messages:
        key = context.validators[message["sender_id"]]
        assert verify_signature(key, context_signing_bytes(message), message["signature"])


def test_t14_signature_cannot_be_replayed_across_phase_or_domain(wire_fixture):
    context = ChainContext.from_genesis_record(wire_fixture["genesis_record"])
    prepare = wire_fixture["prepare_votes"][1]
    key = context.validators[prepare["sender_id"]]
    as_commit = {**prepare, "phase": "COMMIT"}
    assert not verify_signature(key, context_signing_bytes(as_commit), prepare["signature"])
    # Same fields, but signed bytes without the domain prefix must not verify.
    raw_fields = signing_bytes("PREPARE", signed_context(prepare)).split(b"\x00", 1)[1]
    assert not verify_signature(key, raw_fields, prepare["signature"])
    for field, value in (("height", 2), ("chain_id", "other"), ("block_hash", "1" * 64)):
        moved = {**prepare, field: value}
        assert not verify_signature(key, context_signing_bytes(moved), prepare["signature"])


def test_proposal_signature_does_not_cover_attachment(wire_fixture):
    proposal = wire_fixture["finalized_block"]["proposal"]
    context = ChainContext.from_genesis_record(wire_fixture["genesis_record"])
    with_block = {**signed_context(proposal), "block": proposal["block"]}
    wrong = signing_bytes("PROPOSE", with_block)
    assert not verify_signature(context.validators["node1"], wrong, proposal["signature"])


def test_t02_flipped_signature_byte_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    tx["signature"] = ("0" if tx["signature"][0] != "0" else "1") + tx["signature"][1:]
    _expect("INVALID_SIGNATURE", verify_transaction, tx, chain.context)


def test_t02_amount_changed_with_recomputed_tx_id_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    tx["amount"] = 99
    tx["tx_id"] = compute_tx_id(tx)
    _expect("INVALID_SIGNATURE", verify_transaction, tx, chain.context)


def test_t02_signature_by_another_key_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    tx["signature"] = sign_message(chain.bob.private_key, transaction_signing_bytes(tx))
    _expect("INVALID_SIGNATURE", verify_transaction, tx, chain.context)


def test_t02_tx_id_tamper_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    tx["tx_id"] = "a" * 64
    _expect("TX_ID_MISMATCH", verify_transaction, tx, chain.context)


def test_t04_transaction_signed_for_other_chain_is_rejected(chain):
    tx = chain.tx(chain.alice, chain.bob, 10, 1, chain_id="other-chain")
    _expect("WRONG_CHAIN", verify_transaction, tx, chain.context)


@pytest.mark.parametrize("bad", ["", "zz" * 64, "00" * 63, None])
def test_verify_signature_returns_false_on_malformed_input(chain, bad):
    tx = chain.tx(chain.alice, chain.bob, 10, 1)
    key = tx["sender_public_key"]
    assert not verify_signature(key, transaction_signing_bytes(tx), bad)


def test_valid_signature_still_verifies_after_deepcopy(chain):
    tx = copy.deepcopy(chain.tx(chain.alice, chain.bob, 10, 1))
    verify_transaction(tx, chain.context)
