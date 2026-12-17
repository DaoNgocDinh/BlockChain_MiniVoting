"""Contract tests for workload replay and honest matrix reporting."""

from types import SimpleNamespace

import pytest

from scripts.w4_regression import Matrix, case_ids, outcome
from scripts.w4_workload import Load, make_plan
from src.core.canonical import canonical_bytes
from src.core.execution import execute_block


def test_reproducible_plan_is_public_and_replays(chain):
    record = {"genesis": dict(chain.context.genesis), "genesis_hash": chain.context.genesis_hash}
    keys = [chain.alice.private_key, chain.bob.private_key]
    load = Load(seed=100, count=8, interval_ms=30, max_amount=150)
    plan = make_plan(record, keys, load)
    encoded = canonical_bytes(plan)
    assert encoded == canonical_bytes(make_plan(record, keys[::-1], load))
    assert all(key.encode() not in encoded for key in keys)
    changed = make_plan(record, keys, Load(seed=101, count=8, interval_ms=30, max_amount=150))
    assert plan["transfers"] != changed["transfers"]
    assert [item["offset_ms"] for item in plan["transfers"]] == list(range(0, 240, 30))
    result = execute_block(
        chain.snapshot, [item["tx"] for item in plan["transfers"]], chain.context
    )
    assert list(result.accounts) == plan["expected_accounts"]
    assert result.state_hash == plan["transfers"][-1]["expected_state_hash"]
    with pytest.raises(ValueError, match="distinct genesis wallets"):
        make_plan(record, keys + [chain.carol.private_key], load)


@pytest.mark.parametrize(
    "kwargs",
    [{"count": 0}, {"seed": -1}, {"max_amount": True}, {"interval_ms": -1}, {"max_amount": 0}],
)
def test_load_limits(kwargs):
    with pytest.raises(ValueError):
        Load(**kwargs)


def test_case_mapping_handles_shared_and_parametrized_tests():
    assert case_ids("test_t13_and_t14_check[t26]") == {"T13", "T14"}
    assert case_ids("test_p2_t26_ledger") == {"T26"}
    assert not case_ids("test_t000_t31_at10")


def test_incomplete_or_failed_test_never_counts_as_pass():
    assert outcome([]) == "not-run"
    assert outcome(["pass", "not-run"]) == "not-run"
    assert outcome(["fail", "pass", "not-run"]) == "fail"
    matrix = Matrix(["T28"])
    matrix.tests["T28"] = {"backend": "pass", "ui": "not-run"}
    assert matrix.results()["T28"]["result"] == "not-run"
    matrix.pytest_runtest_logreport(
        SimpleNamespace(nodeid="ui", when="call", failed=False, skipped=False)
    )
    assert matrix.results()["T28"]["result"] == "pass"
    matrix.pytest_runtest_logreport(SimpleNamespace(nodeid="ui", when="teardown", failed=True))
    assert matrix.results()["T28"]["result"] == "fail"
