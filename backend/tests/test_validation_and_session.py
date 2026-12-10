from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from app.main import create_app

EXPECTED_ACK = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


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


def make_session_start(
    session_id: str = "S-1",
    seq: int = 1,
    gap_timeout_ms: int = 1500,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00",
        "received_at": "2026-12-10T22:30:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:30:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 50000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 10000},
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def make_login(
    session_id: str = "S-1", seq: int = 2, ts: str = "2026-12-10T22:31:00+06:00"
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "received_at": "2026-12-10T22:31:02+06:00",
        "customer": make_customer(),
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": True,
    }


def make_transfer(
    session_id: str = "S-1",
    seq: int = 2,
    account_id: str = "A-1",
    rail: str = "NPSB",
    cp_account_id: str = "X-999",
    amount: int = 1000,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:01+06:00",
        "customer": make_customer(),
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp_account_id,
            "bank": "Eastern Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }


def test_session_start_and_all_non_money_events_return_ack() -> None:
    client = TestClient(create_app())

    r = client.post("/decide", json=make_session_start())
    assert r.status_code == 200
    assert r.json() == EXPECTED_ACK

    events = [
        make_login(seq=2, ts="2026-12-10T22:31:00+06:00"),
        {
            "session_id": "S-1",
            "seq": 3,
            "type": "DEVICE_CHANGE",
            "ts": "2026-12-10T22:32:00+06:00",
            "received_at": "2026-12-10T22:32:01+06:00",
            "customer": make_customer(),
            "old_device_id": "D-1",
            "new_device_id": "D-2",
        },
        {
            "session_id": "S-1",
            "seq": 4,
            "type": "SIM_SWAP",
            "ts": "2026-12-10T22:33:00+06:00",
            "received_at": "2026-12-10T22:33:01+06:00",
            "customer": make_customer(),
        },
        {
            "session_id": "S-1",
            "seq": 5,
            "type": "PASSWORD_RESET",
            "ts": "2026-12-10T22:34:00+06:00",
            "received_at": "2026-12-10T22:34:01+06:00",
            "customer": make_customer(),
            "device_id": "D-2",
            "method": "SMS_OTP",
        },
        {
            "session_id": "S-1",
            "seq": 6,
            "type": "BENEFICIARY_ADD",
            "ts": "2026-12-10T22:35:00+06:00",
            "received_at": "2026-12-10T22:35:01+06:00",
            "customer": make_customer(),
            "beneficiary": {"account_id": "X-1", "bank": "City Bank", "name": "Alice"},
        },
        {
            "session_id": "S-1",
            "seq": 7,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:36:00+06:00",
            "received_at": "2026-12-10T22:36:01+06:00",
            "ref_seq": 2,
            "verdict": "LEGIT",
        },
        {
            "session_id": "S-1",
            "seq": 8,
            "type": "RULES_UPDATE",
            "ts": "2026-12-10T22:37:00+06:00",
            "received_at": "2026-12-10T22:37:01+06:00",
            "rules": {
                "version": "R-2",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
        {
            "session_id": "S-1",
            "seq": 9,
            "type": "SESSION_END",
            "ts": "2026-12-10T22:38:00+06:00",
            "received_at": "2026-12-10T22:38:00+06:00",
            "extra_ignored_field": "hello",
        },
    ]

    for ev in events:
        resp = client.post("/decide", json=ev)
        assert resp.status_code == 200
        assert resp.json() == EXPECTED_ACK


def test_malformed_json_errors() -> None:
    client = TestClient(create_app())

    for bad_body in [b"{not json", b"[1, 2, 3]", b'"hello"', b"123", b"null", b'{"a": NaN}']:
        resp = client.post(
            "/decide", content=bad_body, headers={"content-type": "application/json"}
        )
        assert resp.status_code == 400
        assert resp.json() == {"error": "MALFORMED_JSON"}


def test_missing_field_errors() -> None:
    client = TestClient(create_app())
    assert client.post("/decide", json=make_session_start()).status_code == 200

    # Missing or null envelope field
    for key in ("session_id", "seq", "type", "ts", "received_at"):
        ev = make_login()
        del ev[key]
        r = client.post("/decide", json=ev)
        assert r.status_code == 400
        assert r.json() == {"error": "MISSING_FIELD"}

        ev_null = make_login()
        ev_null[key] = None
        r2 = client.post("/decide", json=ev_null)
        assert r2.status_code == 400
        assert r2.json() == {"error": "MISSING_FIELD"}

    # Missing type-specific field
    ev_no_device = make_login()
    del ev_no_device["device_id"]
    r = client.post("/decide", json=ev_no_device)
    assert r.status_code == 400
    assert r.json() == {"error": "MISSING_FIELD"}

    # Missing customer nested field
    ev_no_seg = make_login()
    del ev_no_seg["customer"]["segment"]
    r = client.post("/decide", json=ev_no_seg)
    assert r.status_code == 400
    assert r.json() == {"error": "MISSING_FIELD"}

    # Missing counterparty.first_seen key itself (null is allowed, absent key is MISSING_FIELD)
    ev_no_first_seen = make_transfer()
    del ev_no_first_seen["counterparty"]["first_seen"]
    r = client.post("/decide", json=ev_no_first_seen)
    assert r.status_code == 400
    assert r.json() == {"error": "MISSING_FIELD"}


def test_invalid_field_errors() -> None:
    client = TestClient(create_app())
    assert client.post("/decide", json=make_session_start()).status_code == 200

    bad_events: list[dict[str, Any]] = [
        {**make_login(), "session_id": ""},
        {**make_login(), "seq": 0},
        {**make_login(), "seq": -2},
        {**make_login(), "seq": True},
        {**make_login(), "seq": 2.5},
        {**make_login(), "type": 123},
        {**make_login(), "ts": "2026-12-10T22:31:00Z"},
        {**make_login(), "ts": "2026-02-30T22:31:00+06:00"},
        {**make_login(), "received_at": "not-a-ts"},
        {**make_login(), "success": "true"},
        {**make_login(), "customer": {**make_customer(), "segment": "VIP"}},
        {**make_login(), "customer": {**make_customer(), "age_band": "99+"}},
        {**make_login(), "customer": {**make_customer(), "avg_monthly_out": -1}},
        {**make_login(), "customer": {**make_customer(), "account_age_days": True}},
        {**make_transfer(), "amount": 0},
        {**make_transfer(), "amount": -100},
        {**make_transfer(), "amount": True},
        {**make_transfer(), "amount": 100.5},
        {**make_transfer(), "rail": "SWIFT"},
        {**make_transfer(), "memo": 123},
        {
            **make_transfer(),
            "counterparty": {
                "account_id": "X-1",
                "bank": "Bank",
                "name": "Name",
                "first_seen": "2026-02-30",
            },
        },
        {
            "session_id": "S-1",
            "seq": 2,
            "type": "CARD_TXN",
            "ts": "2026-12-10T22:31:00+06:00",
            "received_at": "2026-12-10T22:31:01+06:00",
            "customer": make_customer(),
            "account_id": "A-1",
            "amount": 500,
            "card_id": "CARD-1",
            "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
            "entry_mode": "SWIPE",
        },
        {
            "session_id": "S-1",
            "seq": 2,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:31:00+06:00",
            "received_at": "2026-12-10T22:31:01+06:00",
            "ref_seq": 1,
            "verdict": "MAYBE",
        },
    ]

    for ev in bad_events:
        r = client.post("/decide", json=ev)
        assert r.status_code == 400, f"Expected 400 for {ev}"
        assert r.json() == {"error": "INVALID_FIELD"}


def test_unknown_type_session_and_account_errors() -> None:
    client = TestClient(create_app())

    # UNKNOWN_TYPE before session check
    r_type = client.post("/decide", json={**make_login(session_id="NOPE"), "type": "WIRE_TRANSFER"})
    assert r_type.status_code == 400
    assert r_type.json() == {"error": "UNKNOWN_TYPE"}

    # UNKNOWN_SESSION
    r_sess = client.post("/decide", json=make_login(session_id="NOPE"))
    assert r_sess.status_code == 400
    assert r_sess.json() == {"error": "UNKNOWN_SESSION"}

    # Start session
    assert client.post("/decide", json=make_session_start()).status_code == 200

    # UNKNOWN_ACCOUNT for sender account_id
    r_acc = client.post("/decide", json=make_transfer(account_id="A-999"))
    assert r_acc.status_code == 400
    assert r_acc.json() == {"error": "UNKNOWN_ACCOUNT"}

    # UNKNOWN_ACCOUNT for INTERNAL transfer counterparty
    r_internal = client.post(
        "/decide",
        json=make_transfer(account_id="A-1", rail="INTERNAL", cp_account_id="X-999"),
    )
    assert r_internal.status_code == 400
    assert r_internal.json() == {"error": "UNKNOWN_ACCOUNT"}


def test_duplicate_payload_mismatch_and_invalid_does_not_consume_seq() -> None:
    client = TestClient(create_app())
    start = make_session_start()
    assert client.post("/decide", json=start).status_code == 200

    # Send invalid event at seq 2 -> 400, must not consume seq 2
    bad_login = make_login(seq=2)
    bad_login["success"] = "nope"
    r_bad = client.post("/decide", json=bad_login)
    assert r_bad.status_code == 400
    assert r_bad.json() == {"error": "INVALID_FIELD"}

    # Valid event at seq 2 with ts <= session_start ts -> 400 INVALID_FIELD, no seq consumed
    bad_ts_login = make_login(seq=2, ts="2026-12-10T22:30:00+06:00")
    r_bad_ts = client.post("/decide", json=bad_ts_login)
    assert r_bad_ts.status_code == 400
    assert r_bad_ts.json() == {"error": "INVALID_FIELD"}

    # Now send valid seq 2 -> succeeds
    valid_login = make_login(seq=2, ts="2026-12-10T22:31:00+06:00")
    r_ok = client.post("/decide", json=valid_login)
    assert r_ok.status_code == 200
    assert r_ok.json() == EXPECTED_ACK

    # Duplicate seq 2 with different JSON key order/whitespace -> returns stored ACK
    reordered_raw = (
        '{ "type": "LOGIN", "seq": 2, "session_id": "S-1", '
        '"ts": "2026-12-10T22:31:00+06:00", "received_at": "2026-12-10T22:31:02+06:00", '
        '"geo": "Dhaka", "device_id": "D-1", "success": true, '
        '"customer": {"home_geo": "Dhaka", "avg_monthly_out": 20000, "last_active_days": 2, '
        '"account_age_days": 365, "age_band": "26-35", "segment": "SALARIED", "id": "C-1"} }'
    )
    r_dup = client.post(
        "/decide",
        content=reordered_raw.encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_dup.status_code == 200
    assert r_dup.json() == EXPECTED_ACK

    # Different payload at seq 2 -> 409 PAYLOAD_MISMATCH
    diff_login = make_login(seq=2, ts="2026-12-10T22:31:00+06:00")
    diff_login["success"] = False
    r_mismatch = client.post("/decide", json=diff_login)
    assert r_mismatch.status_code == 409
    assert r_mismatch.json() == {"error": "PAYLOAD_MISMATCH"}

    # Different payload at seq 1 (SESSION_START) -> 409 PAYLOAD_MISMATCH
    diff_start = make_session_start(gap_timeout_ms=1200)
    r_start_mismatch = client.post("/decide", json=diff_start)
    assert r_start_mismatch.status_code == 409
    assert r_start_mismatch.json() == {"error": "PAYLOAD_MISMATCH"}


def test_stale_seq_after_gap_timeout() -> None:
    client = TestClient(create_app())
    assert client.post("/decide", json=make_session_start(gap_timeout_ms=50)).status_code == 200

    # Skip seq 2, send seq 3 -> waits 50ms then skips seq 2 and applies seq 3
    r3 = client.post("/decide", json=make_login(seq=3, ts="2026-12-10T22:32:00+06:00"))
    assert r3.status_code == 200
    assert r3.json() == EXPECTED_ACK

    # Late copy of lost seq 2 -> 409 STALE_SEQ
    r2_late = client.post("/decide", json=make_login(seq=2, ts="2026-12-10T22:31:00+06:00"))
    assert r2_late.status_code == 409
    assert r2_late.json() == {"error": "STALE_SEQ"}
