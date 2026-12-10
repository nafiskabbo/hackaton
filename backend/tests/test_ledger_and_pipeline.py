from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi.testclient import TestClient

from app.main import create_app


@dataclass
class DummyRule:
    id: str
    priority: int
    enabled: bool
    then_decision: str
    then_reason: str
    then_freeze: bool = False
    stop: bool = True
    match_fn: Any = None
    when: dict[str, Any] = field(default_factory=lambda: {"all": []})

    def matches(self, payload: dict[str, Any], facts: dict[str, Any]) -> bool:
        if self.match_fn is None:
            return True
        return bool(self.match_fn(payload, facts))


def make_customer(cid: str = "C-1") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 365,
        "last_active_days": 2,
        "avg_monthly_out": 20000,
        "home_geo": "Dhaka",
    }


def make_start(
    session_id: str = "S-1",
    hold_capacity: int = 2,
    accounts: list[dict[str, Any]] | None = None,
    default_decision: str = "APPROVE",
    default_reason: str = "NONE",
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": hold_capacity,
            "gap_timeout_ms": 1500,
            "accounts": accounts
            or [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 5000},
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": default_decision, "reason": default_reason},
                "rules": [],
            },
        },
    }


def make_transfer(
    seq: int,
    ts: str,
    account_id: str = "A-1",
    customer_id: str = "C-1",
    amount: int = 1000,
    rail: str = "NPSB",
    cp_id: str = "X-1",
    session_id: str = "S-1",
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": make_customer(customer_id),
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp_id,
            "bank": "Bank",
            "name": "Receiver",
            "first_seen": None,
        },
    }


def test_money_in_credits_and_works_on_frozen_account() -> None:
    app = create_app()
    client = TestClient(app)
    assert client.post("/decide", json=make_start()).status_code == 200

    # Freeze A-1 directly to test step 1 vs step 2 order
    session = app.state.registry.get("S-1")
    session.accounts["A-1"].frozen = True

    r_in = client.post(
        "/decide",
        json={
            "session_id": "S-1",
            "seq": 2,
            "type": "SALARY_CREDIT",
            "ts": "2026-12-10T22:05:00+06:00",
            "received_at": "2026-12-10T22:05:00+06:00",
            "customer": make_customer(),
            "account_id": "A-1",
            "amount": 5000,
            "source": "Employer",
        },
    )
    assert r_in.status_code == 200
    body = r_in.json()
    assert body["decision"] == "APPROVE"
    assert body["reason_codes"] == ["NONE"]
    assert body["matched_rules"] == []
    assert body["actions"] == []
    assert body["balance_after"] == 15000
    assert "facts" not in body
    assert isinstance(body["explanation"], str)

    # Money out on frozen account -> DECLINE ACCOUNT_FROZEN
    r_out = client.post(
        "/decide",
        json=make_transfer(seq=3, ts="2026-12-10T22:06:00+06:00", amount=1000),
    )
    assert r_out.status_code == 200
    body_out = r_out.json()
    assert body_out["decision"] == "DECLINE"
    assert body_out["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert body_out["balance_after"] == 15000
    assert "facts" not in body_out


def test_hold_capacity_per_dhaka_hour_and_insufficient_funds() -> None:
    app = create_app()
    client = TestClient(app)
    assert (
        client.post(
            "/decide",
            json=make_start(hold_capacity=1, default_decision="HOLD", default_reason="NONE"),
        ).status_code
        == 200
    )
    session = app.state.registry.get("S-1")
    session.rules = [
        DummyRule(
            id="R-HOLD",
            priority=10,
            enabled=True,
            then_decision="HOLD",
            then_reason="ACCOUNT_TAKEOVER",
        )
    ]

    # Seq 2 in hour 22: HOLD uses capacity (1/1)
    r2 = client.post(
        "/decide",
        json=make_transfer(seq=2, ts="2026-12-10T22:10:00+06:00", amount=6000),
    )
    assert r2.status_code == 200
    assert r2.json()["decision"] == "HOLD"
    assert r2.json()["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    assert r2.json()["matched_rules"] == ["R-HOLD"]
    assert r2.json()["balance_after"] == 4000

    # Seq 3 in hour 22 for 5000 > available 4000 -> INSUFFICIENT_FUNDS
    r3 = client.post(
        "/decide",
        json=make_transfer(seq=3, ts="2026-12-10T22:20:00+06:00", amount=5000),
    )
    assert r3.status_code == 200
    assert r3.json()["decision"] == "DECLINE"
    assert r3.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert r3.json()["balance_after"] == 4000

    # Seq 4 in hour 22 for 2000: capacity exhausted -> HOLD converted to APPROVE
    r4 = client.post(
        "/decide",
        json=make_transfer(seq=4, ts="2026-12-10T22:30:00+06:00", amount=2000),
    )
    assert r4.status_code == 200
    assert r4.json()["decision"] == "APPROVE"
    assert r4.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r4.json()["matched_rules"] == ["R-HOLD"]
    assert r4.json()["balance_after"] == 2000

    # Seq 5 in hour 23: fresh hour capacity -> HOLD succeeds
    r5 = client.post(
        "/decide",
        json=make_transfer(seq=5, ts="2026-12-10T23:00:00+06:00", amount=1000),
    )
    assert r5.status_code == 200
    assert r5.json()["decision"] == "HOLD"
    assert r5.json()["balance_after"] == 1000


def test_analyst_verdicts_internal_transfer_and_confirmed_fraud() -> None:
    app = create_app()
    client = TestClient(app)
    assert client.post("/decide", json=make_start(hold_capacity=5)).status_code == 200
    session = app.state.registry.get("S-1")
    session.rules = [
        DummyRule(
            id="R-HOLD",
            priority=10,
            enabled=True,
            then_decision="HOLD",
            then_reason="MULE_ACTIVITY",
            match_fn=lambda p, _: p["amount"] == 3000,
        ),
        DummyRule(
            id="R-APP",
            priority=20,
            enabled=True,
            then_decision="APPROVE",
            then_reason="NONE",
        ),
    ]

    # Seq 2: Held INTERNAL transfer A-1 -> A-2 for 3000 (A-2 not credited yet!)
    r2 = client.post(
        "/decide",
        json=make_transfer(
            seq=2, ts="2026-12-10T22:10:00+06:00", rail="INTERNAL", cp_id="A-2", amount=3000
        ),
    )
    assert r2.json()["decision"] == "HOLD"
    assert session.accounts["A-1"].available == 7000
    assert session.accounts["A-2"].available == 5000

    # Seq 3: Held external transfer A-1 -> X-99 for 3000
    r3 = client.post(
        "/decide",
        json=make_transfer(seq=3, ts="2026-12-10T22:11:00+06:00", cp_id="X-99", amount=3000),
    )
    assert r3.json()["decision"] == "HOLD"
    assert session.accounts["A-1"].available == 4000

    # Seq 4: LEGIT verdict on seq 2 -> A-2 gets credited 3000
    r4 = client.post(
        "/decide",
        json={
            "session_id": "S-1",
            "seq": 4,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:12:00+06:00",
            "received_at": "2026-12-10T22:12:00+06:00",
            "ref_seq": 2,
            "verdict": "LEGIT",
        },
    )
    assert r4.status_code == 200
    assert session.accounts["A-1"].available == 4000
    assert session.accounts["A-2"].available == 8000

    # Seq 5: FRAUD verdict on seq 3 -> A-1 refunded 3000, X-99 marked confirmed fraud
    r5 = client.post(
        "/decide",
        json={
            "session_id": "S-1",
            "seq": 5,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:13:00+06:00",
            "received_at": "2026-12-10T22:13:00+06:00",
            "ref_seq": 3,
            "verdict": "FRAUD",
        },
    )
    assert r5.status_code == 200
    assert session.accounts["A-1"].available == 7000
    assert "X-99" in session.confirmed_fraud

    # Seq 6: Repeated FRAUD verdict on seq 3 -> no double refund
    r6 = client.post(
        "/decide",
        json={
            "session_id": "S-1",
            "seq": 6,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:14:00+06:00",
            "received_at": "2026-12-10T22:14:00+06:00",
            "ref_seq": 3,
            "verdict": "FRAUD",
        },
    )
    assert r6.status_code == 200
    assert session.accounts["A-1"].available == 7000

    # Seq 7: Approved INTERNAL transfer A-1 -> A-2 for 2000 credits A-2 immediately
    r7 = client.post(
        "/decide",
        json=make_transfer(
            seq=7, ts="2026-12-10T22:15:00+06:00", rail="INTERNAL", cp_id="A-2", amount=2000
        ),
    )
    assert r7.json()["decision"] == "APPROVE"
    assert session.accounts["A-1"].available == 5000
    assert session.accounts["A-2"].available == 10000

    # Seq 8: FRAUD verdict on approved transfer seq 7 still marks A-2 as confirmed_fraud
    r8 = client.post(
        "/decide",
        json={
            "session_id": "S-1",
            "seq": 8,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:16:00+06:00",
            "received_at": "2026-12-10T22:16:00+06:00",
            "ref_seq": 7,
            "verdict": "FRAUD",
        },
    )
    assert r8.status_code == 200
    assert session.accounts["A-1"].available == 5000
    assert "A-2" in session.confirmed_fraud


def test_freeze_rule_and_large_64bit_amounts() -> None:
    app = create_app()
    client = TestClient(app)
    big_bal = 10_000_000_000  # > 32-bit int
    assert (
        client.post(
            "/decide",
            json=make_start(
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": big_bal}]
            ),
        ).status_code
        == 200
    )
    session = app.state.registry.get("S-1")
    session.rules = [
        DummyRule(
            id="R-DEC-FRZ",
            priority=10,
            enabled=True,
            then_decision="DECLINE",
            then_reason="ACCOUNT_TAKEOVER",
            then_freeze=True,
            stop=False,
        ),
        DummyRule(
            id="R-OVERRIDE",
            priority=20,
            enabled=True,
            then_decision="APPROVE",
            then_reason="NONE",
            stop=True,
            match_fn=lambda p, _: p["amount"] == 5_000_000_000,
        ),
    ]

    # Seq 2: R-DEC-FRZ matches then R-OVERRIDE approves -> final decision APPROVE, so NO freeze!
    r2 = client.post(
        "/decide",
        json=make_transfer(seq=2, ts="2026-12-10T22:10:00+06:00", amount=5_000_000_000),
    )
    assert r2.json()["decision"] == "APPROVE"
    assert r2.json()["actions"] == []
    assert r2.json()["balance_after"] == 5_000_000_000
    assert session.accounts["A-1"].frozen is False

    # Seq 3: R-DEC-FRZ matches and R-OVERRIDE does not -> final DECLINE + FREEZE action
    r3 = client.post(
        "/decide",
        json=make_transfer(seq=3, ts="2026-12-10T22:11:00+06:00", amount=1_000_000_000),
    )
    assert r3.json()["decision"] == "DECLINE"
    assert r3.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert r3.json()["balance_after"] == 5_000_000_000
    assert session.accounts["A-1"].frozen is True

    # Seq 4: Account is now frozen -> Step 2 ACCOUNT_FROZEN
    r4 = client.post(
        "/decide",
        json=make_transfer(seq=4, ts="2026-12-10T22:12:00+06:00", amount=100),
    )
    assert r4.json()["decision"] == "DECLINE"
    assert r4.json()["reason_codes"] == ["ACCOUNT_FROZEN"]
