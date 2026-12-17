"""Pure aggregation and portable raw CSV export."""

import csv
from math import ceil


def write_csv(path, rows):
    fields = dict.fromkeys(k for row in rows for k in row)
    if not fields:
        return
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(fields), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def percentiles(values):
    ordered = sorted(values)
    return {
        f"p{p}_ms": round(ordered[ceil(len(ordered) * p / 100) - 1] / 1e6, 3) if ordered else None
        for p in (50, 95, 99)
    }


def summarize(rows, window_ns):
    sent = [r for r in rows if "sent_ns" in r]
    proofs = [r for r in sent if "certificate_ns" in r]
    inside = sum(r["certificate_ns"] < window_ns for r in proofs)
    rejected = sum(r["result"] == "rejected" for r in sent)
    latency = [r["certificate_ns"] - r["sent_ns"] for r in proofs]
    blocks = {
        r["height"]: r["certificate_ns"] - r["proposal_ns"] for r in proofs if "proposal_ns" in r
    }
    return dict(
        submitted=len(sent),
        admitted=sum(bool(r.get("admission")) for r in sent),
        committed_window=inside,
        committed=len(proofs),
        rejected=rejected,
        unfinished=len(sent) - len(proofs) - rejected,
        system_errors=sum(r.get("category") == "system_error" for r in sent),
        commit_ratio=round(len(proofs) / len(sent), 6) if sent else None,
        tps=round(inside * 1e9 / window_ns, 4),
        **percentiles(latency),
        blocks_timed=len(blocks),
        **{"consensus_" + k: v for k, v in percentiles(blocks.values()).items()},
    )
