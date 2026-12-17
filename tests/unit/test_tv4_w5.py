"""TV4 W5 checks independent of node timing and network availability."""

import asyncio
import json
from time import monotonic_ns
from xml.etree import ElementTree

import httpx
import pytest

from experiments.w5.measure import NS, classify, compare, submit, workload
from experiments.w5.results import percentiles, summarize, write_csv
from scripts.w5_benchmark import faults, rows_for
from scripts.w5_report import aggregate, check_run, report
from src.core.primitives import NODE_IDS
from src.network.faults import FaultConfig, FaultInjector


def test_window_excludes_right_edge_and_counts_one_consensus_sample_per_block():
    block = dict(height=3, proposal_ns=20, certificate_ns=NS, result="committed")
    rows = [
        dict(sent_ns=1, certificate_ns=NS - 1, height=2, proposal_ns=10, result="committed"),
        dict(sent_ns=2, **block),
        dict(sent_ns=3, **block),
        dict(sent_ns=4, admission="accepted", result="unfinished", final_height=4),
        dict(sent_ns=5, result="rejected"),
        dict(sent_ns=6, category="system_error", result="unfinished"),
        dict(result="unsent"),
    ]
    stats = summarize(rows, NS)
    assert stats["submitted"] == 6 and stats["admitted"] == 1
    assert stats["committed"] == 3 and stats["commit_ratio"] == 0.5
    assert stats["committed_window"] == stats["tps"] == 1
    assert stats["blocks_timed"] == 2
    assert stats["rejected"] == stats["system_errors"] == 1
    assert stats["unfinished"] == 2


def test_nearest_rank_and_no_observations():
    assert percentiles([i * 10**6 for i in range(100, 0, -1)]) == {
        "p50_ms": 50,
        "p95_ms": 95,
        "p99_ms": 99,
    }
    assert all(v is None for v in percentiles([]).values())


def test_deterministic_transfers_isolated_per_chain():
    a = workload("local-w5", 9, 6, 10)
    assert a == workload("local-w5", 9, 6, 10)
    assert a[2][0]["tx_id"] != workload("second-w5", 9, 6, 10)[2][0]["tx_id"]
    assert len({t["sender"] for t in a[2]}) == 6
    assert rows_for(a[2], 10)[1]["scheduled_ns"] == 100_000_000


@pytest.mark.parametrize(
    ("code", "status", "category"),
    [
        ("NONCE_CONFLICT", 409, "invalid_input"),
        ("MEMPOOL_FULL", 429, "backpressure"),
        ("STORAGE_BUSY", 503, "system_error"),
    ],
)
def test_admission_failure_is_not_always_rejection(code, status, category):
    assert classify(status, code) == category


@pytest.mark.parametrize("bad_id", [True, False])
def test_admission_needs_matching_id_and_is_never_proof(bad_id):
    tx = workload("local-w5", 9, 2, 10)[2][0]
    row = rows_for([tx], 10)[0]

    def response(request):
        return httpx.Response(
            202,
            json=dict(
                tx_id="bad" if bad_id else tx["tx_id"],
                observed_node_id="node1",
                admission="accepted",
                status="pending",
            ),
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            await submit(client, "http://example.test", tx, row, monotonic_ns())

    asyncio.run(run())
    assert ("admission" in row) is not bad_id
    assert "certificate_ns" not in row
    if bad_id:
        assert row["category"] == "system_error"


def test_fork_and_state_checked_at_every_shared_height():
    a = [("a", "x"), ("b", "y")]
    assert compare([a, a[:1]]) == (0, 0)
    assert compare([a, a, [("c", "z"), ("b", "y")]]) == (2, 1)


def test_fault_matrix():
    for case, blocked in [("split22", True), ("split31", False)]:
        inj = FaultInjector(FaultConfig(**faults(case, 10)["node1"]))
        assert inj.evaluate("node1", "node3", "prepare").blocked is blocked
        assert inj.evaluate("node1", "node4", "fetch_finalized").blocked
    dup = faults("duplicate", 10)
    assert set(dup) == {"node4"}
    inj = FaultInjector(FaultConfig(**dup["node4"]))
    assert inj.evaluate("node4", "node1", "commit").duplicate
    assert not inj.evaluate("node4", "node1", "finalized").duplicate


def test_zero_tps_kept_and_failed_runs_prevent_optimistic_medians():
    rows = [dict(case="b10", tps=str(i), error="", p50_ms="") for i in (0, 1, 10)]
    summary = aggregate(rows)[0]
    assert summary["tps"] == 1 and summary["tps_min"] == 0 and summary["p50_ms_n"] == 0
    rows[0]["error"] = "timeout"
    summary = aggregate(rows)[0]
    assert summary["runs"] == 3 and summary["errors"] == 1 and "tps" not in summary


def test_raw_report_rejects_duplicates_wrong_hashes_and_window_changes(tmp_path):
    config = dict(count=1, rate=1, warmup=1, drain=2, repeat=1, cases=["b10"])
    record, _, txs = workload("w5-test", 2, 2, 10)
    rows = [
        dict(
            run_id="w5-test",
            tx_id=txs[1]["tx_id"],
            sent_ns=1,
            proposal_ns=2,
            certificate_ns=3,
            height=2,
            block_hash="b",
            result="committed",
            final_height=2,
        )
    ]
    run = dict(
        run_id="w5-test",
        case="b10",
        repeat=1,
        seed=2,
        window_ns=NS,
        batch=10,
        genesis_hash=record["genesis_hash"],
        error="",
        converged=True,
        **dict.fromkeys(
            (
                "sent",
                "sent_bytes",
                "retry_sent",
                "fork_pairs",
                "state_divergence",
                "duplicated",
                "partitioned",
                "delayed",
            ),
            0,
        ),
        final_committed=1,
        **summarize(rows, NS),
    )
    ledgers = [
        dict(
            run_id="w5-test",
            node=n,
            height=h,
            block_hash=b,
            state_hash="x",
            signers="node1+node2+node3",
        )
        for n in NODE_IDS
        for h, b in enumerate("ab", 1)
    ]
    (tmp_path / "environment.json").write_text(json.dumps(dict(config=config, commit="abc")))
    for name, items in (("transactions", rows), ("runs", [run]), ("ledgers", ledgers)):
        write_csv(tmp_path / f"{name}.csv", items)
    out = tmp_path / "result"
    assert report(tmp_path, out) == 0
    assert ElementTree.parse(out / "performance.svg").getroot().tag.endswith("svg")
    with pytest.raises(ValueError, match="duplicate"):
        check_run(run, rows * 2, ledgers, [], config)
    ledgers[0]["block_hash"] = "altered"
    write_csv(tmp_path / "ledgers.csv", ledgers)
    with pytest.raises(ValueError, match="ledger mismatch"):
        report(tmp_path, out)
    with pytest.raises(ValueError, match="wrong observation window"):
        check_run(run, rows, ledgers, [], dict(config, rate=2))
