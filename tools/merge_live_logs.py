#!/usr/bin/env python3
"""Merge container logs into the live measurement CSVs.

Inputs
------
* ``docs/measurements/live_vps_requests.csv`` written by ``tools/measure_live.py``
* a text dump of ``docker logs nightwatch-backend-api``

Outputs
-------
* rewrites ``live_vps_requests.csv`` with ``server_latency_ms`` and ``compiler``
* writes ``compiler_split.csv``
* writes ``latency_summary.csv``

Usage:
    python tools/merge_live_logs.py /path/to/nightwatch.log
"""

from __future__ import annotations

import csv
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "measurements"

DECIDE_RE = re.compile(
    r"decide status=(?P<status>\d+) session=(?P<session>\S+) seq=(?P<seq>\d+) "
    r"type=(?P<type>\S+) (?:decision|error)=(?P<decision>\S+) latency_ms=(?P<ms>[\d.]+)"
)
COMPILE_RE = re.compile(
    r"ruleset_compiled version=(?P<version>\S+) compiler=(?P<compiler>\S+)"
    r"(?: model=\S+)? latency_ms=(?P<ms>[\d.]+)"
)
FAIL_RE = re.compile(r"ruleset_compile_failed version=(?P<version>\S+)")


def pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((p / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def main() -> None:
    log_path = Path(sys.argv[1])
    text = log_path.read_text(encoding="utf-8", errors="replace")

    server: dict[tuple[str, int], dict[str, Any]] = {}
    for m in DECIDE_RE.finditer(text):
        server[(m["session"], int(m["seq"]))] = {
            "status": int(m["status"]),
            "type": m["type"],
            "decision": m["decision"],
            "ms": float(m["ms"]),
        }

    compiler: dict[str, tuple[str, float]] = {}
    for m in COMPILE_RE.finditer(text):
        compiler[m["version"]] = (m["compiler"], float(m["ms"]))
    failed: set[str] = {m["version"] for m in FAIL_RE.finditer(text)}

    rows = list(csv.DictReader((OUT / "live_vps_requests.csv").open(encoding="utf-8")))
    for row in rows:
        key = (row["session"], int(row["seq"]))
        hit = server.get(key)
        if hit is not None:
            row["server_latency_ms"] = f"{hit['ms']:.2f}"
        comp = compiler.get(row["version"])
        if comp is not None:
            row["compiler"] = comp[0]
        elif row["version"] in failed:
            row["compiler"] = "llm_failed"

    fields = list(rows[0].keys())
    with (OUT / "live_vps_requests.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    # The fallback batch is written by tools/measure_fallback.py.
    fallback_path = OUT / "compiler_fallback.csv"
    if fallback_path.exists():
        fb_rows = list(csv.DictReader(fallback_path.open(encoding="utf-8")))
        for row in fb_rows:
            comp = compiler.get(row["version"])
            if comp is not None:
                row["compiler"] = comp[0]
                row["compile_ms"] = f"{comp[1]:.2f}"
            elif row["version"] in failed:
                row["compiler"] = "llm_failed"
        with fallback_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(fb_rows[0].keys()))
            writer.writeheader()
            writer.writerows(fb_rows)

    # Compiler split: one row per ruleset (SESSION_START row).
    split_rows = []
    for row in rows:
        if row["phase"] != "A_compiler" or row["seq"] != "1":
            continue
        comp = compiler.get(row["version"])
        split_rows.append(
            {
                "label": row["label"],
                "version": row["version"],
                "http_status": row["http_status"],
                "compiler": row["compiler"] or "unknown",
                "compile_ms": f"{comp[1]:.2f}" if comp else "",
                "client_wall_ms": row["wall_ms"],
                "server_request_ms": row["server_latency_ms"],
                "decision": row["decision"],
            }
        )
    with (OUT / "compiler_split.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(split_rows[0].keys()))
        writer.writeheader()
        writer.writerows(split_rows)

    # Latency summary per phase, server side and client side.
    by_phase: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        by_phase[row["phase"]].append(row)

    summary = []
    for phase, items in by_phase.items():
        server_ms = [float(r["server_latency_ms"]) for r in items if r["server_latency_ms"]]
        wall_ms = [float(r["wall_ms"]) for r in items]
        summary.append(
            {
                "phase": phase,
                "requests": len(items),
                "non_200": sum(1 for r in items if r["http_status"] != "200"),
                "server_mean_ms": round(statistics.mean(server_ms), 2) if server_ms else "",
                "server_p50_ms": pct(server_ms, 50) if server_ms else "",
                "server_p95_ms": pct(server_ms, 95) if server_ms else "",
                "server_p99_ms": pct(server_ms, 99) if server_ms else "",
                "server_max_ms": round(max(server_ms), 2) if server_ms else "",
                "client_mean_ms": round(statistics.mean(wall_ms), 2),
                "client_p50_ms": pct(wall_ms, 50),
                "client_p95_ms": pct(wall_ms, 95),
                "client_p99_ms": pct(wall_ms, 99),
                "client_max_ms": round(max(wall_ms), 2),
            }
        )
    with (OUT / "latency_summary.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(summary[0].keys()))
        writer.writeheader()
        writer.writerows(summary)

    print(f"matched {len(server)} decide log lines, {len(compiler)} compiles")
    print(f"wrote {OUT/'live_vps_requests.csv'}")
    print(f"wrote {OUT/'compiler_split.csv'}")
    print(f"wrote {OUT/'latency_summary.csv'}")


if __name__ == "__main__":
    main()
