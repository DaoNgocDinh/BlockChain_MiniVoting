"""Run the TV4 W5 measurement matrix. See experiments/README.md."""

import argparse
import asyncio
import json
import platform
import secrets
import subprocess
import traceback
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import distributions
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns

import httpx

from experiments.w5.cluster import TIMERS, topology, workers
from experiments.w5.measure import NS, POLL, audit, measure, workload
from experiments.w5.results import summarize, write_csv
from src.consensus import ConsensusChainContext
from src.core.primitives import NODE_IDS

CASES = ("b1", "b10", "b50", "delay100", "delay300", "offline", "split22", "split31", "duplicate")
ALL = dict.fromkeys(NODE_IDS)


def faults(case, seed):
    if case.startswith("delay"):
        return dict.fromkeys(NODE_IDS, dict(enabled=True, seed=seed, delay_ms=int(case[5:])))
    if case.startswith("split"):
        n = int(case[-2])
        return dict.fromkeys(
            NODE_IDS, dict(enabled=True, seed=seed, partitions=[NODE_IDS[:n], NODE_IDS[n:]])
        )
    if case == "duplicate":
        return {
            "node4": dict(
                enabled=True, seed=seed, duplicate_rate=1.0, actions=["prepare", "commit"]
            )
        }
    return {}


def rows_for(txs, rate):
    return [
        dict(tx_id=t["tx_id"], node="node1", amount=t["amount"], scheduled_ns=i * NS // rate)
        for i, t in enumerate(txs)
    ]


def heights(stats):
    return {n: s["status"]["committed_height"] for n, s in stats.items()}


async def wait_height(call, target, timeout=12):
    deadline = monotonic_ns() + timeout * NS
    while True:
        stats = call("stats", ALL)
        if min(heights(stats).values()) >= target:
            return stats
        if monotonic_ns() >= deadline:
            raise TimeoutError(f"target {target}, heights {heights(stats)}")
        await asyncio.sleep(POLL)


def counters(before, after, tables, run):
    for node, state in after.items():
        tables["faults"].append(dict(node=node, **state["faults"]))
        for phase, values in state["metrics"]["peer"].items():
            base = before[node]["metrics"]["peer"][phase]
            tables["messages"].append(
                dict(node=node, phase=phase, **{k: v - base[k] for k, v in values.items()})
            )
    for field in ("sent", "sent_bytes", "retry_sent"):
        run[field] = sum(r[field] for r in tables["messages"])
    for field in ("delayed", "partitioned", "duplicated"):
        run[field] = sum(r[field] for r in tables["faults"])


async def drive(call, args, run, tables, cluster, record, keys, txs):
    setup = {n: (cluster, record, keys[n]) for n in NODE_IDS}
    urls = {n: cluster.get_node(n).base_url for n in NODE_IDS}
    context = ConsensusChainContext.from_genesis_record(record)
    case = run["case"]
    rows = tables["transactions"]
    async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
        call("start", setup)
        for i in range(args.warmup):
            warm = [txs[i]]
            receipts = rows_for(warm, 1)
            await measure(
                client,
                urls,
                warm,
                receipts,
                observer="node1",
                start_height=i + 1,
                context=context,
                origin=monotonic_ns(),
                end_ns=10 * NS,
            )
            if not receipts[0].get("certificate_ns"):
                raise RuntimeError(f"warm-up failed: {receipts}")
        await wait_height(call, args.warmup)
        await asyncio.sleep(0.15)
        before = call("stats", ALL)
        changes = faults(case, run["seed"])
        active = ALL if case != "offline" else dict.fromkeys(NODE_IDS[:3])
        group = int(case[-2]) if case.startswith("split") else len(active)
        timeline = tables["timeline"]
        start = monotonic_ns()

        def mark(event, stats, connected):
            timeline.append(
                dict(
                    event=event,
                    at_ns=monotonic_ns() - start,
                    active=len(stats),
                    leader_group=connected,
                    quorum=cluster.quorum,
                    **heights(stats),
                )
            )

        mark("before", before, 4)
        if case == "offline":
            call("stop", {"node4": None})
        call("fault", changes)
        prepared = call("stats", active)
        mark("ready", prepared, group)
        origin = monotonic_ns()
        run["offset_ns"] = origin - start
        end = run["window_ns"] + args.drain * NS
        await measure(
            client,
            urls,
            txs[args.warmup :],
            rows,
            observer="node1",
            start_height=args.warmup + 1,
            context=context,
            origin=origin,
            end_ns=end,
        )
        await asyncio.sleep(max(0, (origin + run["window_ns"] - monotonic_ns()) / NS))
        after = call("stats", active)
        mark("measured", after, group)
        counters(before, after, tables, run)
        for row in rows:
            if "height" in row:
                row["proposal_ns"] = after["node1"]["proposals"][row["height"]] - origin
        target = heights(after)["node1"]
        run["target"] = target
        if case == "offline":
            call("start", {"node4": setup["node4"]})
        call("fault", {n: {} for n in changes})
        healed = monotonic_ns()
        mark("connected", call("stats", ALL), 4)
        if case == "split22":
            target = args.warmup + 1
        ready = await wait_height(call, target)
        mark("caught_up", ready, 4)
        if case in ("offline", "split31", "split22"):
            run["recovery_target"] = target
            run["recovery_ms"] = round((monotonic_ns() - healed) / 1e6, 3)
        # Let already admitted work settle outside the measurement. Never add
        # these commits to the measured counts, even if they complete quickly.
        deadline = monotonic_ns() + 60 * NS
        expected = args.warmup + sum(bool(row.get("admission")) for row in rows)
        while (
            ready["node1"]["metrics"]["transactions"]["committed"] < expected
            and monotonic_ns() < deadline
        ):
            await asyncio.sleep(0.1)
            ready = call("stats", ALL)
        await asyncio.sleep(0.3)
        mark("final", await wait_height(call, heights(ready)["node1"]), 4)


async def trial(call, args, run, tables, root):
    cluster = topology(root, run["run_id"])
    record, keys, txs = workload(
        cluster.chain_id, run["seed"], args.count + args.warmup, run["batch"]
    )
    run["genesis_hash"] = record["genesis_hash"]
    rows = rows_for(txs[args.warmup :], args.rate)
    tables["transactions"] = rows
    try:
        await drive(call, args, run, tables, cluster, record, keys, txs)
    except Exception as exc:
        run["error"] = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        call("stop", ALL)
    applied, checks = audit(cluster, record, txs, tables["ledgers"])
    run.update(checks)
    for row in rows:
        final = applied.get(row["tx_id"])
        row["final_height"] = final[0] if final else None
        if "certificate_ns" in row and final != (row["height"], row["block_hash"]):
            raise ValueError("observed proof missing in final ledger")
    run["final_committed"] = sum(bool(row["final_height"]) for row in rows)
    if checks["fork_pairs"] or checks["state_divergence"] or not checks["converged"]:
        raise ValueError("final ledgers disagree")
    if run["case"] == "split22" and run["target"] != args.warmup:
        raise ValueError("progress during 2-2 partition")
    if run["case"] == "duplicate" and not run["duplicated"]:
        raise ValueError("duplicate fault not injected")


def metadata(args):
    def output(*cmd):
        return subprocess.check_output(cmd, text=True).strip()

    hardware = json.loads(
        output(
            "node",
            "-p",
            "JSON.stringify({node:process.version,cpu:require('os').cpus()[0].model,ram_bytes:require('os').totalmem()})",
        )
    )
    return dict(
        commit=output("git", "rev-parse", "HEAD"),
        dirty=bool(output("git", "status", "--porcelain")),
        os=platform.platform(),
        python=platform.python_version(),
        **hardware,
        versions={d.name: d.version for d in distributions()},
        config={k: v for k, v in vars(args).items() if k != "out"},
        timeouts=asdict(TIMERS),
        poll_s=POLL,
        observer="node1",
        network="IPv4 loopback",
        quorum=3,
        faults={c: faults(c, args.seed) for c in args.cases},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=CASES)
    for key, default in dict(count=500, rate=10, repeat=3, warmup=2, drain=5, seed=4200).items():
        parser.add_argument("--" + key, type=int, default=default)
    args = parser.parse_args()
    if (
        min(args.count, args.rate, args.repeat, args.warmup) < 1
        or args.drain < 0
        or len(set(args.cases)) != len(args.cases)
    ):
        parser.error("positive count, rate, warmup and repeat; drain >= 0; unique cases")
    info = metadata(args)
    series = secrets.token_hex(5)
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "environment.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    data = defaultdict(list)
    with workers() as call:
        for rep in range(args.repeat):
            for case in args.cases:
                rid = f"w5-{series}-{case}-{rep + 1}"
                run = dict(
                    run_id=rid,
                    case=case,
                    repeat=rep + 1,
                    seed=args.seed + rep,
                    batch=int(case[1:]) if case.startswith("b") else 10,
                    window_ns=args.count * NS // args.rate,
                    started=datetime.now(UTC).isoformat(),
                    error="",
                )
                tables = defaultdict(list)
                try:
                    with TemporaryDirectory() as folder:
                        asyncio.run(trial(call, args, run, tables, Path(folder)))
                except Exception as exc:
                    traceback.print_exc()
                    run["error"] += f" {type(exc).__name__}: {exc}"
                for row in tables["transactions"]:
                    row["result"] = (
                        "committed"
                        if "certificate_ns" in row
                        else "rejected"
                        if row.get("category") in ("backpressure", "invalid_input")
                        else "unfinished"
                        if "sent_ns" in row
                        else "unsent"
                    )
                run.update(summarize(tables["transactions"], run["window_ns"]))
                data["runs"].append(run)
                for table, items in tables.items():
                    data[table].extend(dict(run_id=rid, **r) for r in items)
                for table, items in data.items():
                    write_csv(args.out / f"{table}.csv", items)
                print(rid, run["committed"], run["tps"], run["p95_ms"], run["error"], flush=True)
    return int(any(r["error"] for r in data["runs"]))


if __name__ == "__main__":
    raise SystemExit(main())
