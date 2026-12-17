"""Recompute W5 metrics from raw CSV and draw reproducible SVG figures."""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import median
from xml.sax.saxutils import escape

from experiments.w5.measure import compare, workload
from experiments.w5.results import summarize, write_csv
from src.core.primitives import NODE_IDS

METRICS = (
    "tps",
    "p50_ms",
    "p95_ms",
    "p99_ms",
    "consensus_p95_ms",
    "sent",
    "sent_bytes",
    "retry_sent",
    "recovery_ms",
    "commit_ratio",
)


def read(root, name):
    with (root / f"{name}.csv").open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def by_run(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["run_id"]].append(row)
    return groups


def check_run(run, rows, ledgers, messages, config):
    ids = set()
    numeric = []
    for row in rows:
        if row["tx_id"] in ids:
            raise ValueError("duplicate tx_id")
        ids.add(row["tx_id"])
        item = {k: v for k, v in row.items() if v}
        for k in ("scheduled_ns", "sent_ns", "certificate_ns", "proposal_ns", "height"):
            if k in item:
                item[k] = int(item[k])
        if "certificate_ns" in item:
            seen = item["certificate_ns"]
            if not (item["sent_ns"] <= seen < int(run["window_ns"]) + config["drain"] * 10**9):
                raise ValueError("certificate outside observation interval")
            if item["proposal_ns"] > seen or row["result"] != "committed":
                raise ValueError("invalid observation")
        elif row["result"] == "committed":
            raise ValueError("missing proof")
        numeric.append(item)
    if int(run["window_ns"]) != config["count"] * 10**9 // config["rate"]:
        raise ValueError("wrong observation window")
    genesis, _, txs = workload(
        run["run_id"], int(run["seed"]), config["count"] + config["warmup"], int(run["batch"])
    )
    if genesis["genesis_hash"] != run["genesis_hash"] or [
        t["tx_id"] for t in txs[config["warmup"] :]
    ] != [row["tx_id"] for row in rows]:
        raise ValueError("workload does not match seed, chain or genesis")
    for key, value in summarize(numeric, int(run["window_ns"])).items():
        if run[key] != ("" if value is None else str(value)):
            raise ValueError(f"{run['run_id']} inconsistent {key}")
    for key in ("sent", "retry_sent", "sent_bytes"):
        if sum(int(m[key]) for m in messages) != int(run[key]):
            raise ValueError(f"inconsistent peer counter {key}")
    histories = []
    for node in NODE_IDS:
        chain = []
        for b in ledgers:
            if b["node"] != node:
                continue
            voters = set(b["signers"].split("+"))
            if (
                not voters.issubset(NODE_IDS)
                or len(voters) < 3
                or int(b["height"]) != len(chain) + 1
            ):
                raise ValueError("quorum or height mismatch")
            chain.append((b["block_hash"], b["state_hash"]))
        histories.append(chain)
    if (
        not histories[0]
        or run["converged"] != "True"
        or int(run["fork_pairs"])
        or int(run["state_divergence"])
        or compare(histories) != (0, 0)
        or not all(chain == histories[0] for chain in histories)
    ):
        raise ValueError("ledger mismatch")
    if sum("final_height" in item for item in numeric) != int(run["final_committed"]):
        raise ValueError("final count mismatch")
    for item in numeric:
        if "height" in item and histories[0][item["height"] - 1][0] != item["block_hash"]:
            raise ValueError("proof not on audited chain")


def aggregate(runs):
    summary = []
    for case in dict.fromkeys(r["case"] for r in runs):
        group = [r for r in runs if r["case"] == case]
        result = dict(case=case, runs=len(group), errors=sum(bool(r["error"]) for r in group))
        for k in (
            "submitted",
            "admitted",
            "committed_window",
            "committed",
            "rejected",
            "unfinished",
            "system_errors",
            "final_committed",
            "fork_pairs",
            "state_divergence",
        ):
            result[k] = sum(int(r[k]) for r in group) if all(r.get(k) for r in group) else None
        for k in METRICS:
            values = [float(r[k]) for r in group if r.get(k)]
            result[k + "_n"] = len(values)
            # Never silently drop a failed run or an unavailable percentile.
            if len(values) == len(group) and not result["errors"]:
                result[k] = round(median(values), 4)
                result[k + "_min"] = min(values)
                result[k + "_max"] = max(values)
        summary.append(result)
    return summary


def label(x, y, value, size=14, color="#233e54", anchor="start", weight=400):
    return (
        f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" '
        f'text-anchor="{anchor}" font-weight="{weight}">{escape(str(value))}</text>'
    )


def figure(path, title, subtitle, items, height):
    content = [
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 960 {height}" font-family="Arial, sans-serif">',
        f"<title>{escape(title)}</title>",
        '<rect width="100%" height="100%" rx="12" fill="#f4f7fa"/>',
        label(28, 38, title, 23, weight=700),
        label(28, 64, subtitle, 15),
        *items,
        "</svg>",
    ]
    path.write_text("\n".join(content) + "\n", encoding="utf-8", newline="\n")


def performance(out, summary, stamp):
    groups = {r["case"]: r for r in summary}
    panels = [
        ("TPS theo giới hạn batch", "tps", ["b1", "b10", "b50"], "#087e75"),
        ("p95 theo batch · ms", "p95_ms", ["b1", "b10", "b50"], "#335fba"),
        ("p95 theo độ trễ · ms", "p95_ms", ["b10", "delay100", "delay300"], "#b45024"),
    ]
    items = []
    for i, (name, k, cases, color) in enumerate(panels):
        left = 20 + i * 312
        items.append(label(left + 8, 105, name, 17, color, weight=700))
        top = max([1] + [groups.get(c, {}).get(k + "_max", 0) for c in cases])
        for j, c in enumerate(cases):
            row = groups.get(c, {})
            x = left + 52 + 96 * j
            caption = (["0 ms", "100 ms", "300 ms"] if i == 2 else ["1 tx", "10 tx", "50 tx"])[j]
            items.append(label(x, 337, caption, 14, anchor="middle"))
            if k not in row:
                items.append(label(x, 241, "—", 18, anchor="middle"))
                continue
            low, mid, high = [round(310 - 160 * row[k + s] / top, 2) for s in ("_min", "", "_max")]
            items.extend(
                [
                    f'<rect x="{x - 23}" y="{mid}" width="46" height="{310 - mid:.2f}" '
                    f'fill="{color}" opacity=".19"/>',
                    f'<path d="M{x} {low} V{high} m-6 0 h12 M{x - 6} {low} h12" '
                    f'stroke="{color}" stroke-width="2"/>',
                    f'<circle cx="{x}" cy="{mid}" r="5" fill="{color}"/>',
                    label(
                        x, high - 14, round(row[k], 2 if i == 0 else 1), 15, color, "middle", 700
                    ),
                ]
            )
        items.append(f'<path d="M{left + 10} 311 h278" stroke="#a8b7c3"/>')
    figure(
        out / "performance.svg",
        "Thông lượng và độ trễ đầu cuối",
        f"{stamp}   ·   Chấm là trung vị, vạch là min–max. Dấu — khi thiếu dữ liệu.",
        items,
        365,
    )


def timeline(out, runs, events, stamp):
    items = []
    selected = [
        r
        for r in runs
        if r["repeat"] == "1" and r["case"] in ("offline", "split22", "split31") and not r["error"]
    ]
    if not selected:
        return
    for i, r in enumerate(selected):
        rows = events[r["run_id"]]
        top = 108 + 122 * i
        duration = int(rows[-1]["at_ns"]) / 1e9
        items.extend(
            [label(26, top + 25, r["case"], 17, weight=700), label(26, top + 49, "Lượt 1", 14)]
        )
        for n in (2, 3, 4):
            y = top + (4 - n) * 32
            items.extend(
                [
                    label(134, y + 5, n, 14, anchor="end"),
                    f'<path d="M150 {y} H920" stroke="#cdd8df"/>',
                ]
            )
        for a, b in zip(rows, rows[1:], strict=False):
            x = 150 + 770 * int(a["at_ns"]) / 1e9 / duration
            end = 150 + 770 * int(b["at_ns"]) / 1e9 / duration
            for k, offset, color in [("active", -3, "#335fba"), ("leader_group", 3, "#087e75")]:
                y = top + (4 - int(a[k])) * 32 + offset
                dy = (int(a[k]) - int(b[k])) * 32
                items.append(
                    f'<path d="M{x:.2f} {y} H{end:.2f} v{dy}" stroke="{color}" '
                    'stroke-width="4" fill="none"/>'
                )
            if a["event"] == "connected":
                items.append(
                    label(
                        x - 6, top + 89, f"Nối lại {int(a['at_ns']) / 1e9:.2f} s", 13, anchor="end"
                    )
                )
        items.extend(
            [
                f'<path d="M150 {top + 32} H920" stroke="#b45024" stroke-dasharray="6 4" '
                'stroke-width="2"/>',
                label(150, top + 89, "0 s", 13),
                label(920, top + 89, f"{duration:.2f} s", 13, anchor="end"),
            ]
        )
    figure(
        out / "quorum.svg",
        "Số node hoạt động và kích thước nhóm chứa leader",
        stamp,
        [
            label(150, 84, "Tiến trình online", 14, "#335fba", weight=700),
            label(360, 84, "Nhóm leader", 14, "#087e75", weight=700),
            label(550, 84, "Quorum cố định", 14, "#b45024", weight=700),
            *items,
        ],
        100 + 122 * len(selected),
    )


def report(root, out):
    info = json.loads((root / "environment.json").read_text(encoding="utf-8"))
    config = info["config"]
    runs = read(root, "runs")
    expected = {(case, str(rep + 1)) for case in config["cases"] for rep in range(config["repeat"])}
    if {(r["case"], r["repeat"]) for r in runs} != expected or len(runs) != len(expected):
        raise ValueError("incomplete run matrix")
    groups = {
        k: by_run(read(root, k)) if (root / f"{k}.csv").exists() else defaultdict(list)
        for k in ("transactions", "messages", "ledgers", "timeline", "faults")
    }
    ids = {r["run_id"] for r in runs}
    if len(ids) != len(runs) or any(set(g) - ids for g in groups.values()):
        raise ValueError("unknown or repeated run ID")
    for run in runs:
        if run["error"]:
            continue
        rid = run["run_id"]
        for key in ("delayed", "duplicated", "partitioned"):
            if sum(int(row[key]) for row in groups["faults"][rid]) != int(run[key]):
                raise ValueError("fault counters disagree")
        rows = groups["transactions"][rid]
        if len(rows) != config["count"] or int(run["submitted"]) != config["count"]:
            raise ValueError("missing submissions")
        check_run(run, rows, groups["ledgers"][rid], groups["messages"][rid], config)
    out.mkdir(parents=True, exist_ok=True)
    summary = aggregate(runs)
    write_csv(out / "summary.csv", summary)
    stamp = (
        f"{runs[0]['run_id'][:13]}  /  {info['commit'][:7]}  ·  {config['repeat']} lượt/cấu hình"
    )
    performance(out, summary, stamp)
    timeline(out, runs, groups["timeline"], stamp)
    return int(any(r["error"] for r in runs))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(report(args.root, args.out))
