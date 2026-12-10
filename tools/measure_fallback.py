#!/usr/bin/env python3
"""Measure how often the live service falls through to the LLM compiler.

The deterministic compiler accepts the desk phrasings used by the problem
statement's rule language. Everything else falls through to the LLM. This
script pushes one ruleset per line of natural prose, records the HTTP result
and the wall-clock time, and writes ``docs/measurements/compiler_fallback.csv``.

Usage:
    python tools/measure_fallback.py [base_url]
"""

from __future__ import annotations

import csv
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx2

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "measurements"
OUT.mkdir(parents=True, exist_ok=True)
CSV_PATH = OUT / "compiler_fallback.csv"

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("NIGHTWATCH_URL", "")
if not BASE_URL:
    raise SystemExit("Pass base_url as argv[1] or set NIGHTWATCH_URL")
RUN_ID = f"FB-{int(time.time())}"

TEXTS: dict[str, str] = {
    "p01-never-paid": (
        "If this customer has never paid this payee before and the amount is 50000 or "
        "more, then decline it as account takeover, and don't check any further rules."
    ),
    "p02-first-paid": (
        "If the payee was first paid less than 30 days ago, then hold it for the "
        "analysts as mule activity, and keep checking the rest."
    ),
    "p03-new-payee": (
        "If it's a transfer to a new payee, then hold it for the analysts as mule "
        "activity, and keep checking the rest."
    ),
    "p04-last-active": (
        "If the customer was last active 180 or more days before tonight, then decline "
        "it as dormant reactivation, and keep checking the rest."
    ),
    "p05-beneficiary": (
        "If the beneficiary was added 10 or fewer minutes ago, then decline it as "
        "social engineering scam, and keep checking the rest."
    ),
    "p06-old-device": (
        "If the transfer came in from a device that has never been seen on this account "
        "before, then hold it for the analysts as account takeover, and keep checking "
        "the rest."
    ),
    "p07-many-senders": (
        "If more than two different accounts have sent money to this same payee in the "
        "last hour, then hold it for the analysts as mule activity, and keep checking "
        "the rest."
    ),
    "p08-salary-then-out": (
        "If salary came in tonight and the customer immediately tries to send most of "
        "it out, then decline it as mule activity, and don't check any further rules."
    ),
    "p09-new-payee-big": (
        "If the payee is brand new to this customer and the amount is at least 50000 "
        "Taka, then decline it as account takeover, and keep checking the rest."
    ),
    "p10-mule-cashout": (
        "If this is an MFS cash-out at an agent the account has never used, then hold "
        "it for the analysts as mule activity, and keep checking the rest."
    ),
}


def start(session_id: str, version: str, text: str) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 10,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
            "rules": {
                "version": version,
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {"id": "R-1", "priority": 10, "enabled": True, "text": text}
                ],
            },
        },
    }


def main() -> None:
    rows: list[dict[str, Any]] = []
    with httpx2.Client(base_url=BASE_URL, timeout=30.0) as client:
        for label, text in TEXTS.items():
            session = f"{RUN_ID}-{label}"
            version = f"{RUN_ID}-{label}"
            t0 = time.perf_counter()
            resp = client.post("/decide", json=start(session, version, text))
            wall = round((time.perf_counter() - t0) * 1000.0, 2)
            try:
                body = resp.json()
            except ValueError:
                body = {}
            rows.append(
                {
                    "label": label,
                    "version": version,
                    "http_status": resp.status_code,
                    "wall_ms": wall,
                    "decision": body.get("decision", body.get("error", "-")),
                    "compiler": "",
                    "compile_ms": "",
                }
            )
            print(f"{label:20s} {resp.status_code} {wall:8.1f}ms {rows[-1]['decision']}")

    with CSV_PATH.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    failed = sum(1 for r in rows if r["http_status"] != 200)
    walls = [r["wall_ms"] for r in rows]
    print(
        json.dumps(
            {
                "run_id": RUN_ID,
                "rulesets": len(rows),
                "compiled": len(rows) - failed,
                "failed": failed,
                "mean_wall_ms": round(sum(walls) / len(walls), 2),
                "max_wall_ms": max(walls),
                "csv": str(CSV_PATH),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
