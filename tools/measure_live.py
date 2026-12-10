#!/usr/bin/env python3
"""Measure the deployed Night Watch service.

Phases
------
A. Compiler split. Twelve fresh rulesets are pushed as SESSION_START, then one
   probe transfer each. Eight use the plain desk conventions that the
   deterministic compiler should handle; four are legitimate paraphrases that
   are expected to fall through to the LLM fallback.
B. Steady-state latency. One session, mixed event types, synchronous calls.
C. Burst. Five sessions, thirty concurrent events each.

Writes ``docs/measurements/live_vps_requests.csv``. Server-side ``latency_ms``
and the chosen compiler are merged in later from the container logs
(``tools/merge_live_logs.py``), because the HTTP body does not expose them.

Usage:
    python tools/measure_live.py [base_url]
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "docs" / "measurements"
OUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("NIGHTWATCH_URL", "")
if not BASE_URL:
    raise SystemExit("Pass base_url as argv[1] or set NIGHTWATCH_URL")
RUN_ID = f"MEAS-{int(time.time())}"
CSV_PATH = OUT_DIR / "live_vps_requests.csv"

CUSTOMER: dict[str, Any] = {
    "id": "C-M1",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 900,
    "last_active_days": 2,
    "avg_monthly_out": 30000,
    "home_geo": "Dhaka",
}


@dataclass(slots=True)
class Row:
    phase: str
    session: str
    version: str
    seq: int
    event_type: str
    status: int
    wall_ms: float
    decision: str
    note: str
    label: str = ""


@dataclass(slots=True)
class Run:
    rows: list[Row] = field(default_factory=list)


def _rule(rid: str, priority: int, text: str, enabled: bool = True) -> dict[str, Any]:
    return {"id": rid, "priority": priority, "enabled": enabled, "text": text}


# Each entry: (label, rule texts). All texts follow the desk conventions; the
# "expected" column in the report says which compiler should win.
RULESETS: list[tuple[str, list[dict[str, Any]]]] = [
    (
        "det-01-simple-threshold",
        [
            _rule(
                "R-1",
                10,
                "If the transaction amount is 50000 Taka or more, then decline it "
                "as card testing, and don't check any further rules.",
            )
        ],
    ),
    (
        "det-02-night0-ato",
        [
            _rule(
                "R-ATO-02",
                10,
                "If the customer's SIM was swapped 60 minutes ago or less, and it's a "
                "transfer to a payee they have never paid before, and on top of both of "
                "those either the amount is 50000 Taka or more or the account has already "
                "sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments "
                "or bill payments) in the 10 minutes before this one, then decline it as "
                "an account takeover, freeze the account, and don't check any further rules.",
            )
        ],
    ),
    (
        "det-03-outcome-first",
        [
            _rule(
                "R-2",
                10,
                "Hold it for the analysts as mule activity when the customer has failed "
                "to log in 2 or more times in the 30 minutes before this event. "
                "Keep checking the rest.",
            )
        ],
    ),
    (
        "det-04-both-and",
        [
            _rule(
                "R-3",
                10,
                'If both the customer is elderly and the memo contains any of these, '
                'ignoring case: "prize", "lottery", then hold it for the analysts as a '
                "social engineering scam, and keep checking the rest.",
            )
        ],
    ),
    (
        "det-05-either-or",
        [
            _rule(
                "R-4",
                10,
                "If either the customer is a student or the customer is aged 18-25, then "
                "approve it with no fraud reason, and keep checking the rest.",
            )
        ],
    ),
    (
        "det-06-all-of-these-list",
        [
            _rule(
                "R-5",
                10,
                "Decline it as dormant reactivation when all of these: the customer's "
                "last active days before tonight is 180 or more, and the transaction "
                "amount percentage of monthly average is at least 300. Don't check any "
                "further rules.",
            )
        ],
    ),
    (
        "det-07-three-things",
        [
            _rule(
                "R-6",
                10,
                "Decline it as account takeover when three things come together: the "
                "customer's latest SIM swap was 60 minutes ago or less, it's a transfer "
                "to a payee this customer has never paid before, and the account has "
                "already sent 1 or more outgoing payments (transfers, MFS cash-outs, card "
                "payments or bill payments) in the 10 minutes before this one. Once that "
                "matches, don't check any further rules.",
            )
        ],
    ),
    (
        "det-08-not-the-case",
        [
            _rule(
                "R-7",
                10,
                "If it is not the case that the memo is missing or null, then hold it "
                "for the analysts as social engineering scam, and keep checking the rest.",
            )
        ],
    ),
    (
        "det-09-none-of-quoted",
        [
            _rule(
                "R-8",
                10,
                'If the merchant\'s country is none of these: "BD", then decline it as '
                "card testing, and keep checking the rest.",
            )
        ],
    ),
    (
        "det-10-is-one-of-quoted",
        [
            _rule(
                "R-9",
                10,
                "If the payee's bank is one of these: \"City Bank\", \"Eastern Bank\", "
                "then hold it for the analysts as mule activity, and keep checking the rest.",
            )
        ],
    ),
    (
        "paraphrase-11-never-paid",
        [
            _rule(
                "R-10",
                10,
                "If this customer has never paid this payee before and the amount is "
                "50000 or more, then decline it as account takeover, and don't check any "
                "further rules.",
            )
        ],
    ),
    (
        "paraphrase-12-first-paid-days",
        [
            _rule(
                "R-11",
                10,
                "If the payee was first paid less than 30 days ago, then hold it for the "
                "analysts as mule activity, and keep checking the rest.",
            )
        ],
    ),
]


def session_start(
    session_id: str, version: str, rules: list[dict[str, Any]], seq: int = 1
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 10,
            "gap_timeout_ms": 1500,
            "accounts": [
                {"account_id": "A-M1", "customer_id": "C-M1", "balance": 500000},
                {"account_id": "A-M2", "customer_id": "C-M2", "balance": 500000},
            ],
            "rules": {
                "version": version,
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": rules,
            },
        },
    }


def _ts(seq: int) -> str:
    minute = 10 + seq // 60
    second = seq % 60
    return f"2026-12-10T22:{minute:02d}:{second:02d}+06:00"


def transfer(
    session_id: str,
    seq: int,
    amount: int = 60000,
    cp: str = "X-NEW",
    bank: str = "Eastern Bank",
) -> dict[str, Any]:
    ts = _ts(seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": CUSTOMER,
        "account_id": "A-M1",
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-M1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp,
            "bank": bank,
            "name": "Payee",
            "first_seen": None,
        },
    }


def login(session_id: str, seq: int, success: bool = False) -> dict[str, Any]:
    ts = _ts(seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "received_at": ts,
        "customer": CUSTOMER,
        "device_id": "D-M1",
        "geo": "Dhaka",
        "success": success,
    }


def salary(session_id: str, seq: int, amount: int = 40000) -> dict[str, Any]:
    ts = _ts(seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": ts,
        "customer": CUSTOMER,
        "account_id": "A-M1",
        "amount": amount,
        "source": "Employer",
    }


def card_txn(session_id: str, seq: int, amount: int = 90) -> dict[str, Any]:
    ts = _ts(seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "CARD_TXN",
        "ts": ts,
        "received_at": ts,
        "customer": CUSTOMER,
        "account_id": "A-M1",
        "amount": amount,
        "card_id": "CARD-M1",
        "merchant": {"id": "M-M1", "category": "DIGITAL", "country": "US"},
        "entry_mode": "ONLINE",
    }


async def post(
    client: httpx2.AsyncClient, run: Run, phase: str, label: str, session: str,
    version: str, payload: dict[str, Any], note: str = "",
) -> httpx2.Response:
    t0 = time.perf_counter()
    resp = await client.post("/decide", json=payload)
    wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    decision = "-"
    try:
        decision = str(resp.json().get("decision", resp.json().get("error", "-")))
    except Exception:  # noqa: BLE001 - metrics must never fail the run
        decision = "?"
    run.rows.append(
        Row(
            phase=phase,
            session=session,
            version=version,
            seq=payload["seq"],
            event_type=payload["type"],
            status=resp.status_code,
            wall_ms=wall_ms,
            decision=decision,
            note=note,
            label=label,
        )
    )
    return resp


async def phase_a(client: httpx2.AsyncClient, run: Run) -> None:
    for idx, (label, rules) in enumerate(RULESETS, start=1):
        session = f"{RUN_ID}-A{idx}"
        version = f"{RUN_ID}-{label}"
        r = await post(
            client, run, "A_compiler", label, session, version,
            session_start(session, version, rules), note="ruleset compile",
        )
        if r.status_code != 200:
            continue
        # Probe: amount 60000, brand-new payee, bank Eastern Bank.
        await post(
            client, run, "A_compiler", label, session, version,
            transfer(session, 2), note="probe transfer",
        )


async def phase_b(client: httpx2.AsyncClient, run: Run) -> None:
    session = f"{RUN_ID}-B"
    version = f"{RUN_ID}-B"
    rules = [
        _rule(
            "R-B",
            10,
            "If the number of outgoing payments (transfers, MFS cash-outs, card "
            "payments or bill payments) from the same account in the 10 minutes "
            "before this one is 1 or more, then hold it for the analysts as mule "
            "activity, and keep checking the rest.",
        )
    ]
    await post(
        client, run, "B_steady", "steady", session, version,
        session_start(session, version, rules), note="start",
    )
    seq = 2
    for i in range(20):
        payload = login(session, seq) if i % 2 == 0 else salary(session, seq)
        await post(client, run, "B_steady", "steady", session, version, payload)
        seq += 1
    for _ in range(20):
        await post(
            client, run, "B_steady", "steady", session, version,
            transfer(session, seq, amount=1000),
        )
        seq += 1
    for _ in range(20):
        await post(
            client, run, "B_steady", "steady", session, version,
            card_txn(session, seq, amount=90),
        )
        seq += 1

    # Gap wait: skip one seq, the next one must wait gap_timeout_ms (1500 ms).
    seq += 1
    await post(
        client, run, "B_steady", "gap-wait", session, version,
        transfer(session, seq, amount=500), note="seq after a missing seq",
    )
    seq += 1
    # Late copy of the given-up seq -> STALE_SEQ.
    await post(
        client, run, "B_steady", "gap-wait", session, version,
        transfer(session, seq - 2, amount=500), note="late copy of given-up seq",
    )


async def phase_c(client: httpx2.AsyncClient, run: Run) -> None:
    sessions: list[tuple[str, str]] = []
    rules = [
        _rule(
            "R-C",
            10,
            "If the transaction amount is 100000 Taka or more, then decline it as "
            "card testing, and don't check any further rules.",
        )
    ]
    for s in range(5):
        session = f"{RUN_ID}-C{s}"
        version = f"{RUN_ID}-C{s}"
        sessions.append((session, version))
        await post(
            client, run, "C_burst", "burst-start", session, version,
            session_start(session, version, rules), note="start",
        )

    async def one(session: str, version: str, seq: int) -> None:
        await post(
            client, run, "C_burst", "burst", session, version,
            transfer(session, seq, amount=500),
        )

    await asyncio.gather(
        *(one(session, version, seq) for session, version in sessions for seq in range(2, 32))
    )


def write_csv(run: Run) -> None:
    fields = [
        "phase", "label", "session", "version", "seq", "event_type",
        "http_status", "wall_ms", "server_latency_ms", "compiler", "decision", "note",
    ]
    with CSV_PATH.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in run.rows:
            writer.writerow(
                {
                    "phase": row.phase,
                    "label": row.label,
                    "session": row.session,
                    "version": row.version,
                    "seq": row.seq,
                    "event_type": row.event_type,
                    "http_status": row.status,
                    "wall_ms": row.wall_ms,
                    "server_latency_ms": "",
                    "compiler": "",
                    "decision": row.decision,
                    "note": row.note,
                }
            )


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


async def main() -> None:
    run = Run()
    limits = httpx2.Limits(max_connections=100, max_keepalive_connections=50)
    async with httpx2.AsyncClient(
        base_url=BASE_URL, timeout=20.0, limits=limits
    ) as client:
        health = await client.get("/health")
        print(f"health {health.status_code} {health.text}")
        await phase_a(client, run)
        await phase_b(client, run)
        await phase_c(client, run)

    write_csv(run)

    walls = [r.wall_ms for r in run.rows]
    errors = [r for r in run.rows if r.status != 200]
    summary = {
        "base_url": BASE_URL,
        "run_id": RUN_ID,
        "requests": len(run.rows),
        "non_200": len(errors),
        "wall_ms": {
            "mean": round(sum(walls) / len(walls), 2),
            "p50": percentile(walls, 50),
            "p95": percentile(walls, 95),
            "p99": percentile(walls, 99),
            "max": round(max(walls), 2),
        },
        "csv": str(CSV_PATH),
    }
    print(json.dumps(summary, indent=2))
    (OUT_DIR / "run_summary.json").write_text(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
