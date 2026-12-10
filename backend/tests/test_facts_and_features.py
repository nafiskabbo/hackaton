from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from app.engine.features import (
    FEATURE_SPECS,
    compute_builtin_fact,
    compute_feature,
)
from app.main import create_app
from app.validation import parse_dhaka_ts


def make_customer(
    cid: str = "C-1",
    avg_monthly_out: int = 30000,
    home_geo: str = "Rajshahi",
) -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 400,
        "last_active_days": 5,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def test_builtin_facts_and_window_boundaries() -> None:
    app = create_app()
    client = TestClient(app)
    r1 = client.post(
        "/decide",
        json={
            "session_id": "S-F1",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [],
                },
            },
        },
    )
    assert r1.status_code == 200
    session = app.state.registry.get("S-F1")

    # Add beneficiary at 22:10:00
    client.post(
        "/decide",
        json={
            "session_id": "S-F1",
            "seq": 2,
            "type": "BENEFICIARY_ADD",
            "ts": "2026-12-10T22:10:00+06:00",
            "received_at": "2026-12-10T22:10:00+06:00",
            "customer": make_customer(),
            "beneficiary": {"account_id": "X-1", "bank": "Bank", "name": "Bob"},
        },
    )
    # Outgoing transfer at 22:15:30 (outside 10m from 22:25:31, inside 10m from 22:25:30!)
    client.post(
        "/decide",
        json={
            "session_id": "S-F1",
            "seq": 3,
            "type": "TRANSFER",
            "ts": "2026-12-10T22:15:30+06:00",
            "received_at": "2026-12-10T22:15:30+06:00",
            "customer": make_customer(),
            "account_id": "A-1",
            "amount": 1000,
            "rail": "NPSB",
            "device_id": "D-1",
            "geo": "Dhaka",
            "counterparty": {
                "account_id": "X-1",
                "bank": "Bank",
                "name": "Bob",
                "first_seen": "2026-12-01",
            },
            "memo": "first memo",
        },
    )
    # Earlier transfer at 22:20:00 WITHOUT memo -> f.last_memo must be None (no fallback!)
    client.post(
        "/decide",
        json={
            "session_id": "S-F1",
            "seq": 4,
            "type": "TRANSFER",
            "ts": "2026-12-10T22:20:00+06:00",
            "received_at": "2026-12-10T22:20:00+06:00",
            "customer": make_customer(),
            "account_id": "A-1",
            "amount": 2000,
            "rail": "NPSB",
            "device_id": "D-1",
            "geo": "Rajshahi",
            "counterparty": {
                "account_id": "X-2",
                "bank": "Bank",
                "name": "Carol",
                "first_seen": None,
            },
        },
    )

    # Evaluate current transfer at 22:25:30 (exactly 10m0s after seq 3, 15m30s after seq 2)
    cur_ev = {
        "session_id": "S-F1",
        "seq": 5,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:25:30+06:00",
        "received_at": "2026-12-10T22:25:30+06:00",
        "customer": make_customer(avg_monthly_out=0, home_geo="Rajshahi"),
        "account_id": "A-1",
        "amount": 15,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Rajshahi",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Bank",
            "name": "Bob",
            "first_seen": "2026-12-01",
        },
    }
    ts_dt = parse_dhaka_ts(cur_ev["ts"])
    assert ts_dt is not None

    # Built-in facts
    assert compute_builtin_fact("account.balance", session, cur_ev, ts_dt) == 47000
    assert compute_builtin_fact("txn.hour", session, cur_ev, ts_dt) == 22
    assert compute_builtin_fact("txn.geo_is_home", session, cur_ev, ts_dt) is True
    assert compute_builtin_fact("txn.amount_pct_of_monthly_avg", session, cur_ev, ts_dt) == 1500
    assert compute_builtin_fact("counterparty.is_new", session, cur_ev, ts_dt) is False
    assert compute_builtin_fact("counterparty.first_seen_days", session, cur_ev, ts_dt) == 9
    assert compute_builtin_fact("counterparty.confirmed_fraud", session, cur_ev, ts_dt) is False
    # 15m30s rounded down = 15
    assert (
        compute_builtin_fact("counterparty.mins_since_beneficiary_add", session, cur_ev, ts_dt)
        == 15
    )

    # Window edge inclusive: seq 3 (22:15:30) and seq 4 (22:20:00) both within 10m of 22:25:30
    assert compute_feature(FEATURE_SPECS["f.out_count_10m"], session, cur_ev, ts_dt) == 2
    # 1 second later (22:25:31): seq 3 falls outside 10m window
    ts_plus_1 = parse_dhaka_ts("2026-12-10T22:25:31+06:00")
    assert ts_plus_1 is not None
    assert compute_feature(FEATURE_SPECS["f.out_count_10m"], session, cur_ev, ts_plus_1) == 1

    # f.last_memo reads latest TRANSFER (seq 4), which lacks memo -> None (no fallback to seq 3!)
    assert compute_feature(FEATURE_SPECS["f.last_memo"], session, cur_ev, ts_dt) is None

    # f.out_new_sum_90m counts seq 4 (first_seen=None, amount=2000) and skips seq 3 (first_seen set)
    assert compute_feature(FEATURE_SPECS["f.out_new_sum_90m"], session, cur_ev, ts_dt) == 2000

    # f.out_sum_30m_inc includes current event (1000 + 2000 + 15)
    assert compute_feature(FEATURE_SPECS["f.out_sum_30m_inc"], session, cur_ev, ts_dt) == 3015

    # Missing key on current event (card_id on TRANSFER) -> f.card_30m is None, not 0
    assert compute_feature(FEATURE_SPECS["f.card_30m"], session, cur_ev, ts_dt) is None


def test_disabled_rule_facts_not_echoed_and_rules_update_sees_prior_history() -> None:
    app = create_app()
    client = TestClient(app)
    client.post(
        "/decide",
        json={
            "session_id": "S-F2",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {
                            "id": "R-DIS",
                            "priority": 5,
                            "enabled": False,
                            "text": "If the customer's SIM was swapped 60 minutes ago or less, "
                            "then decline it as an account takeover, "
                            "and don't check any further rules.",
                        }
                    ],
                },
            },
        },
    )

    # Event before RULES_UPDATE: failed login
    client.post(
        "/decide",
        json={
            "session_id": "S-F2",
            "seq": 2,
            "type": "LOGIN",
            "ts": "2026-12-10T22:05:00+06:00",
            "received_at": "2026-12-10T22:05:00+06:00",
            "customer": make_customer(),
            "device_id": "D-1",
            "geo": "Dhaka",
            "success": False,
        },
    )

    # RULES_UPDATE enables a rule reading f.failed_logins_30m while keeping a disabled rule
    client.post(
        "/decide",
        json={
            "session_id": "S-F2",
            "seq": 3,
            "type": "RULES_UPDATE",
            "ts": "2026-12-10T22:06:00+06:00",
            "received_at": "2026-12-10T22:06:00+06:00",
            "rules": {
                "version": "R-2",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-DIS",
                        "priority": 5,
                        "enabled": False,
                        "text": "If the customer's SIM was swapped 60 minutes ago or less, "
                        "then decline it as an account takeover, "
                        "and don't check any further rules.",
                    },
                    {
                        "id": "R-EN",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the customer has failed to log in 1 or more times in the 30 "
                        "minutes before this event, then hold it for the analysts as an account "
                        "takeover, and keep checking the rest.",
                    },
                ],
            },
        },
    )

    r4 = client.post(
        "/decide",
        json={
            "session_id": "S-F2",
            "seq": 4,
            "type": "BILL_PAY",
            "ts": "2026-12-10T22:10:00+06:00",
            "received_at": "2026-12-10T22:10:00+06:00",
            "customer": make_customer(),
            "account_id": "A-1",
            "amount": 500,
            "biller_category": "ELECTRICITY",
        },
    )
    assert r4.status_code == 200
    body = r4.json()
    assert body["decision"] == "HOLD"
    assert body["matched_rules"] == ["R-EN"]
    assert body["facts"] == {"f.failed_logins_30m": 1}
    assert "f.mins_since_sim_swap" not in body["facts"]


def test_distinct_count_type_strictness() -> None:
    app = create_app()
    client = TestClient(app)
    client.post(
        "/decide",
        json={
            "session_id": "S-F3",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [],
                },
            },
        },
    )
    session = app.state.registry.get("S-F3")
    # Inject synthetic history events with int 1 vs str "1" vs bool True
    session.history.append(
        {
            "type": "MFS_CASHOUT",
            "ts": "2026-12-10T22:05:00+06:00",
            "account_id": "A-1",
            "agent_id": 1,
        }
    )
    session.history.append(
        {
            "type": "MFS_CASHOUT",
            "ts": "2026-12-10T22:06:00+06:00",
            "account_id": "A-1",
            "agent_id": True,
        }
    )
    cur = {
        "type": "MFS_CASHOUT",
        "ts": "2026-12-10T22:10:00+06:00",
        "account_id": "A-1",
        "agent_id": "1",
    }
    ts_dt = parse_dhaka_ts(cur["ts"])
    assert ts_dt is not None
    # 1, True, and "1" are all distinct types!
    assert compute_feature(FEATURE_SPECS["f.agents_90m"], session, cur, ts_dt) == 3
