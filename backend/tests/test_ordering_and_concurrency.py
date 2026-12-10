from __future__ import annotations

import asyncio
import random
import time
from typing import Any

import httpx2

from app.main import create_app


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
    balance: int = 10000,
    gap_timeout_ms: int = 150,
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
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": balance},
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def make_transfer(
    seq: int,
    session_id: str = "S-1",
    amount: int = 1000,
) -> dict[str, Any]:
    sec = seq % 60
    minute = (seq // 60) % 60
    ts = f"2026-12-10T22:{minute:02d}:{sec:02d}+06:00"
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": make_customer(),
        "account_id": "A-1",
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Bank",
            "name": "Receiver",
            "first_seen": None,
        },
    }


def test_out_of_order_wave_applies_in_seq_order() -> None:
    async def run() -> None:
        app = create_app()
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.post("/decide", json=make_start(balance=10000, gap_timeout_ms=1500))
            assert r1.status_code == 200

            async def send_delayed(seq: int, amount: int, delay: float) -> httpx2.Response:
                await asyncio.sleep(delay)
                return await client.post("/decide", json=make_transfer(seq=seq, amount=amount))

            # Send 4, then 3, then 2 staggered
            res4, res3, res2 = await asyncio.gather(
                send_delayed(4, 3000, 0.0),
                send_delayed(3, 2000, 0.03),
                send_delayed(2, 1000, 0.06),
            )

            assert res2.status_code == 200
            assert res3.status_code == 200
            assert res4.status_code == 200
            # Applied in order: 10000 - 1000 = 9000, - 2000 = 7000, - 3000 = 4000
            assert res2.json()["balance_after"] == 9000
            assert res3.json()["balance_after"] == 7000
            assert res4.json()["balance_after"] == 4000

    asyncio.run(run())


def test_gap_timeout_and_concurrent_duplicate_and_mismatch() -> None:
    async def run() -> None:
        app = create_app()
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (
                await client.post("/decide", json=make_start(balance=10000, gap_timeout_ms=120))
            ).status_code == 200

            t0 = time.monotonic()

            async def send_later(
                payload: dict[str, Any], delay: float
            ) -> httpx2.Response:
                await asyncio.sleep(delay)
                return await client.post("/decide", json=payload)

            ev3 = make_transfer(seq=3, amount=2500)
            ev3_diff = make_transfer(seq=3, amount=3000)

            # Skip seq 2. Send seq 3, a duplicate of seq 3 while waiting, and a mismatching seq 3.
            r3, r3_dup, r3_mismatch = await asyncio.gather(
                send_later(ev3, 0.0),
                send_later(ev3, 0.02),
                send_later(ev3_diff, 0.04),
            )
            elapsed = time.monotonic() - t0

            assert elapsed >= 0.10
            assert elapsed < 1.0
            assert r3.status_code == 200
            assert r3_dup.status_code == 200
            assert r3.json() == r3_dup.json()
            assert r3.json()["balance_after"] == 7500

            assert r3_mismatch.status_code == 409
            assert r3_mismatch.json() == {"error": "PAYLOAD_MISMATCH"}

            # Late seq 2 -> STALE_SEQ
            r2_late = await client.post("/decide", json=make_transfer(seq=2, amount=1000))
            assert r2_late.status_code == 409
            assert r2_late.json() == {"error": "STALE_SEQ"}

    asyncio.run(run())


def test_30_concurrent_money_out_cannot_overdraw() -> None:
    async def run() -> None:
        app = create_app()
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            opening_balance = 10000
            assert (
                await client.post(
                    "/decide", json=make_start(balance=opening_balance, gap_timeout_ms=1500)
                )
            ).status_code == 200

            seqs = list(range(2, 32))  # 30 requests
            rng = random.Random(42)
            rng.shuffle(seqs)

            responses = await asyncio.gather(
                *(
                    client.post("/decide", json=make_transfer(seq=s, amount=1000))
                    for s in seqs
                )
            )

            by_seq: dict[int, dict[str, Any]] = {}
            for s, resp in zip(seqs, responses, strict=True):
                assert resp.status_code == 200
                by_seq[s] = resp.json()

            approved_sum = sum(
                1000 for body in by_seq.values() if body["decision"] in {"APPROVE", "HOLD"}
            )
            assert approved_sum == opening_balance

            # First 10 seqs (2..11) approve, remaining 20 decline with INSUFFICIENT_FUNDS
            for s in range(2, 12):
                assert by_seq[s]["decision"] == "APPROVE"
                assert by_seq[s]["balance_after"] == opening_balance - (s - 1) * 1000
            for s in range(12, 32):
                assert by_seq[s]["decision"] == "DECLINE"
                assert by_seq[s]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
                assert by_seq[s]["balance_after"] == 0

    asyncio.run(run())


def test_multiple_sessions_isolated() -> None:
    async def run() -> None:
        app = create_app()
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            await asyncio.gather(
                client.post("/decide", json=make_start(session_id="S-A", balance=5000)),
                client.post("/decide", json=make_start(session_id="S-B", balance=20000)),
            )

            ra, rb = await asyncio.gather(
                client.post("/decide", json=make_transfer(seq=2, session_id="S-A", amount=4000)),
                client.post("/decide", json=make_transfer(seq=2, session_id="S-B", amount=7000)),
            )

            assert ra.status_code == 200
            assert rb.status_code == 200
            assert ra.json()["balance_after"] == 1000
            assert rb.json()["balance_after"] == 13000

    asyncio.run(run())
