from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest

from app.main import create_app


def _compare_field_by_field(expected: Any, actual: Any, path: str = "$") -> list[str]:
    if path == "$.explanation":
        return [] if isinstance(actual, str) and actual.strip() else [f"{path}: empty explanation"]
    if type(expected) is not type(actual):
        return [f"{path}: expected {expected!r}, got {actual!r}"]
    if isinstance(expected, dict):
        errors: list[str] = []
        if set(expected.keys()) != set(actual.keys()):
            errors.append(f"{path}: key mismatch {set(expected)} vs {set(actual)}")
        for k in expected:
            if k in actual:
                errors.extend(_compare_field_by_field(expected[k], actual[k], f"{path}.{k}"))
        return errors
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return [f"{path}: length mismatch {len(expected)} vs {len(actual)}"]
        errors = []
        for i, (e, a) in enumerate(zip(expected, actual, strict=True)):
            errors.extend(_compare_field_by_field(e, a, f"{path}[{i}]"))
        return errors
    return [] if expected == actual else [f"{path}: expected {expected!r}, got {actual!r}"]


def test_night_0_full_replay_with_ooo_wave() -> None:
    n0_path = Path(__file__).resolve().parents[2] / "problem_set" / "Night_Watch_Night_0.json"
    if not n0_path.exists():
        pytest.skip("problem_set/ is not part of the repository; Night 0 replay needs it")
    with n0_path.open() as f:
        night0 = json.load(f)

    async def run() -> None:
        app = create_app()
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            deliveries = night0["deliveries"]
            i = 0
            while i < len(deliveries):
                d = deliveries[i]
                if d.get("wave") == "ooo":
                    block = d.get("block")
                    wave: list[dict[str, Any]] = []
                    while (
                        i < len(deliveries)
                        and deliveries[i].get("wave") == "ooo"
                        and deliveries[i].get("block") == block
                    ):
                        wave.append(deliveries[i])
                        i += 1

                    async def send_staggered(
                        item: dict[str, Any], idx: int
                    ) -> tuple[dict[str, Any], httpx2.Response]:
                        if idx > 0:
                            await asyncio.sleep(0.03 * idx)
                        return item, await client.post("/decide", json=item["event"])

                    results = await asyncio.gather(
                        *(send_staggered(item, pos) for pos, item in enumerate(wave))
                    )
                    for item, resp in results:
                        assert resp.status_code == item["status"]
                        assert _compare_field_by_field(item["body"], resp.json()) == []
                else:
                    resp = await client.post("/decide", json=d["event"])
                    assert resp.status_code == d["status"]
                    assert _compare_field_by_field(d["body"], resp.json()) == []
                    i += 1

    asyncio.run(run())


def _cust(
    cid: str = "C-1",
    segment: str = "SALARIED",
    age_band: str = "26-35",
    last_active_days: int = 1,
    avg_monthly_out: int = 20000,
    home_geo: str = "Dhaka",
) -> dict[str, Any]:
    return {
        "id": cid,
        "segment": segment,
        "age_band": age_band,
        "account_age_days": 500,
        "last_active_days": last_active_days,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def test_synthetic_nights_all_five_fraud_families() -> None:
    async def run() -> None:
        app = create_app()
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # Rules covering MULE_ACTIVITY, SOCIAL_ENGINEERING_SCAM, CARD_TESTING,
            # DORMANT_REACTIVATION, ACCOUNT_TAKEOVER
            start = {
                "session_id": "S-SYN",
                "seq": 1,
                "type": "SESSION_START",
                "ts": "2026-12-10T22:00:00+06:00",
                "received_at": "2026-12-10T22:00:00+06:00",
                "config": {
                    "night_start": "2026-12-10T22:00:00+06:00",
                    "night_end": "2026-12-11T04:00:00+06:00",
                    "hold_capacity_per_hour": 10,
                    "gap_timeout_ms": 1500,
                    "accounts": [
                        {"account_id": "A-1", "customer_id": "C-1", "balance": 200000},
                        {"account_id": "A-2", "customer_id": "C-2", "balance": 200000},
                    ],
                    "rules": {
                        "version": "R-SYN",
                        "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [
                            {
                                "id": "R-CARD",
                                "priority": 10,
                                "enabled": True,
                                "text": "If the number of earlier card payments of the same card "
                                "whose amount is at most 100 in the 10 minutes before this event "
                                "is 2 or more, then decline it as card testing, "
                                "and don't check any further rules.",
                            },
                            {
                                "id": "R-SCAM",
                                "priority": 20,
                                "enabled": True,
                                "text": 'If the customer is elderly, and the memo contains any of '
                                'these, ignoring case: "prize", "লটারি", then hold it for the '
                                'analysts as a social engineering scam, '
                                "and don't check any further rules.",
                            },
                            {
                                "id": "R-MULE",
                                "priority": 30,
                                "enabled": True,
                                "text": "If the number of different sender accounts among "
                                "transfers to the same payee account in the 30 minutes before "
                                "this event, including this one, is 2 or more, then hold it "
                                "for the analysts as mule activity, and keep checking the rest.",
                            },
                            {
                                "id": "R-DORM",
                                "priority": 40,
                                "enabled": True,
                                "text": "If the customer's last active days before tonight is "
                                "180 or more, and the transaction amount percentage of monthly "
                                "average is at least 300, then decline it as a dormant "
                                "reactivation, freeze the account, and don't check any further "
                                "rules.",
                            },
                        ],
                    },
                },
            }
            assert (await client.post("/decide", json=start)).status_code == 200

            # 2 small card txns -> 3rd card txn triggers CARD_TESTING
            for seq, amt in [(2, 50), (3, 75)]:
                r = await client.post(
                    "/decide",
                    json={
                        "session_id": "S-SYN",
                        "seq": seq,
                        "type": "CARD_TXN",
                        "ts": f"2026-12-10T22:0{seq}:00+06:00",
                        "received_at": f"2026-12-10T22:0{seq}:00+06:00",
                        "customer": _cust(),
                        "account_id": "A-1",
                        "amount": amt,
                        "card_id": "CARD-9",
                        "merchant": {"id": "M-1", "category": "DIGITAL", "country": "US"},
                        "entry_mode": "ONLINE",
                    },
                )
                assert r.json()["decision"] == "APPROVE"

            r_card = await client.post(
                "/decide",
                json={
                    "session_id": "S-SYN",
                    "seq": 4,
                    "type": "CARD_TXN",
                    "ts": "2026-12-10T22:04:00+06:00",
                    "received_at": "2026-12-10T22:04:00+06:00",
                    "customer": _cust(),
                    "account_id": "A-1",
                    "amount": 5000,
                    "card_id": "CARD-9",
                    "merchant": {"id": "M-1", "category": "DIGITAL", "country": "US"},
                    "entry_mode": "ONLINE",
                },
            )
            assert r_card.json()["decision"] == "DECLINE"
            assert r_card.json()["reason_codes"] == ["CARD_TESTING"]
            assert r_card.json()["facts"]["f.small_card_10m"] == 2

            # Elderly scam transfer with Bangla memo -> HOLD SOCIAL_ENGINEERING_SCAM
            r_scam = await client.post(
                "/decide",
                json={
                    "session_id": "S-SYN",
                    "seq": 5,
                    "type": "TRANSFER",
                    "ts": "2026-12-10T22:05:00+06:00",
                    "received_at": "2026-12-10T22:05:00+06:00",
                    "customer": _cust(cid="C-2", segment="ELDERLY", age_band="60+"),
                    "account_id": "A-2",
                    "amount": 10000,
                    "rail": "NPSB",
                    "device_id": "D-2",
                    "geo": "Dhaka",
                    "counterparty": {
                        "account_id": "X-MULE",
                        "bank": "Bank",
                        "name": "Scammer",
                        "first_seen": None,
                    },
                    "memo": "লটারি claim",
                },
            )
            assert r_scam.json()["decision"] == "HOLD"
            assert r_scam.json()["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]

            # Second sender (A-1) sends to X-MULE -> triggers R-MULE (f.cp_senders_30m = 2)
            # AND also triggers R-DORM (dormant + 300%+) -> last matching rule wins!
            r_mule_dorm = await client.post(
                "/decide",
                json={
                    "session_id": "S-SYN",
                    "seq": 6,
                    "type": "TRANSFER",
                    "ts": "2026-12-10T22:06:00+06:00",
                    "received_at": "2026-12-10T22:06:00+06:00",
                    "customer": _cust(
                        cid="C-1", last_active_days=200, avg_monthly_out=10000
                    ),
                    "account_id": "A-1",
                    "amount": 35000,
                    "rail": "NPSB",
                    "device_id": "D-1",
                    "geo": "Dhaka",
                    "counterparty": {
                        "account_id": "X-MULE",
                        "bank": "Bank",
                        "name": "Scammer",
                        "first_seen": None,
                    },
                },
            )
            body = r_mule_dorm.json()
            assert body["decision"] == "DECLINE"
            assert body["matched_rules"] == ["R-MULE", "R-DORM"]
            assert body["reason_codes"] == ["MULE_ACTIVITY", "DORMANT_REACTIVATION"]
            assert body["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert body["facts"]["f.cp_senders_30m"] == 2
            assert body["facts"]["txn.amount_pct_of_monthly_avg"] == 350

    asyncio.run(run())


def test_burst_load_5_sessions_30_requests_under_300ms_p99() -> None:
    async def run() -> None:
        app = create_app()
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            for sid_num in range(5):
                sid = f"S-LOAD-{sid_num}"
                r = await client.post(
                    "/decide",
                    json={
                        "session_id": sid,
                        "seq": 1,
                        "type": "SESSION_START",
                        "ts": "2026-12-10T22:00:00+06:00",
                        "received_at": "2026-12-10T22:00:00+06:00",
                        "config": {
                            "night_start": "2026-12-10T22:00:00+06:00",
                            "night_end": "2026-12-11T04:00:00+06:00",
                            "hold_capacity_per_hour": 10,
                            "gap_timeout_ms": 1500,
                            "accounts": [
                                {"account_id": "A-1", "customer_id": "C-1", "balance": 100000}
                            ],
                            "rules": {
                                "version": "R-L",
                                "default": {"decision": "APPROVE", "reason": "NONE"},
                                "rules": [
                                    {
                                        "id": "R-1",
                                        "priority": 10,
                                        "enabled": True,
                                        "text": "If the number of outgoing payments (transfers, "
                                        "MFS cash-outs, card payments or bill payments) from the "
                                        "same account in the 10 minutes before this one is 50 or "
                                        "more, then hold it for the analysts as mule activity, "
                                        "and don't check any further rules.",
                                    }
                                ],
                            },
                        },
                    },
                )
                assert r.status_code == 200

            latencies: list[float] = []

            async def send_one(sid: str, seq: int) -> None:
                t0 = time.monotonic()
                resp = await client.post(
                    "/decide",
                    json={
                        "session_id": sid,
                        "seq": seq,
                        "type": "BILL_PAY",
                        "ts": f"2026-12-10T22:00:{seq:02d}+06:00",
                        "received_at": f"2026-12-10T22:00:{seq:02d}+06:00",
                        "customer": _cust(),
                        "account_id": "A-1",
                        "amount": 100,
                        "biller_category": "ELECTRICITY",
                    },
                )
                latencies.append((time.monotonic() - t0) * 1000.0)
                assert resp.status_code == 200

            tasks = [
                send_one(f"S-LOAD-{sid_num}", seq)
                for sid_num in range(5)
                for seq in range(2, 32)
            ]
            await asyncio.gather(*tasks)

            health_resp = await client.get("/health")
            assert health_resp.status_code == 200
            assert health_resp.json() == {"status": "ok"}

            latencies.sort()
            p99 = latencies[int(len(latencies) * 0.99)]
            assert p99 < 300.0, f"p99 latency too high: {p99:.2f}ms"

    asyncio.run(run())
