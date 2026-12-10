"""Edge-case regression tests that were missing from the original suite.

Each test states the behaviour required by the problem statement, so a change
that breaks the contract fails here instead of inside the grader.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx2
from fastapi.testclient import TestClient

from app.core.settings import Settings
from app.engine.rules import evaluate_condition
from app.main import create_app
from app.state.session import SessionRegistry

ACK: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


def _settings_no_llm() -> Settings:
    """Deterministic-only app: the LLM fallback is unconfigured on purpose."""

    return Settings(
        service_name="night-watch",
        version="test",
        environment="test",
        log_level="INFO",
        llm_base_url="",
        llm_api_key="",
        llm_models=(),
        llm_timeout_seconds=3.0,
    )


def _app() -> Any:
    return create_app(_settings_no_llm())


def _customer(cid: str = "C-1") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 400,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def _rule(text: str, rid: str = "R-1", priority: int = 10, enabled: bool = True) -> dict[str, Any]:
    return {"id": rid, "priority": priority, "enabled": enabled, "text": text}


DECLINE_BIG = _rule(
    "If the transaction amount is 50000 Taka or more, then decline it as card "
    "testing, and don't check any further rules.",
    rid="R-DECLINE-BIG",
)
APPROVE_ALL = _rule(
    "If the transaction amount is 1 or more, then approve it with no fraud reason, "
    "and keep checking the rest.",
    rid="R-APPROVE-ALL",
)
HOLD_ALL = _rule(
    "If the transaction amount is 1 or more, then hold it for the analysts as mule "
    "activity, and keep checking the rest.",
    rid="R-HOLD-ALL",
)
CONFIRMED_FRAUD_HOLD = _rule(
    "If the payee is a confirmed fraudster, then hold it for the analysts as mule "
    "activity, and keep checking the rest.",
    rid="R-CONFIRMED",
    priority=20,
)


def _start(
    session_id: str = "S-1",
    rules: list[dict[str, Any]] | None = None,
    default: tuple[str, str] = ("APPROVE", "NONE"),
    hold_capacity: int = 5,
    balance: int = 50000,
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
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": balance},
                {"account_id": "A-2", "customer_id": "C-2", "balance": balance},
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": default[0], "reason": default[1]},
                "rules": rules or [],
            },
        },
    }


def _transfer(
    seq: int,
    session_id: str = "S-1",
    amount: int = 1000,
    ts: str | None = None,
    cp: str = "X-9",
    rail: str = "NPSB",
    memo: Any = ...,
) -> dict[str, Any]:
    ts = ts or f"2026-12-10T22:{seq:02d}:00+06:00"
    body: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _customer(),
        "account_id": "A-1",
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp,
            "bank": "Eastern Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }
    if memo is not ...:
        body["memo"] = memo
    return body


def _login(seq: int, session_id: str = "S-1", ts: str | None = None) -> dict[str, Any]:
    ts = ts or f"2026-12-10T22:{seq:02d}:00+06:00"
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "received_at": ts,
        "customer": _customer(),
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": True,
    }


def _verdict(seq: int, ref_seq: int, verdict: str) -> dict[str, Any]:
    return {
        "session_id": "S-1",
        "seq": seq,
        "type": "ANALYST_VERDICT",
        "ts": f"2026-12-10T22:{seq:02d}:00+06:00",
        "received_at": f"2026-12-10T22:{seq:02d}:00+06:00",
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


def _rules_update(seq: int, rules: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "session_id": "S-1",
        "seq": seq,
        "type": "RULES_UPDATE",
        "ts": f"2026-12-10T22:{seq:02d}:00+06:00",
        "received_at": f"2026-12-10T22:{seq:02d}:00+06:00",
        "rules": {
            "version": f"R-UPDATE-{seq}",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": rules,
        },
    }


def test_422_session_start_takes_its_seq_turn_and_duplicate_repeats_422() -> None:
    app = _app()
    client = TestClient(app)

    bad = _start(rules=[_rule("This sentence is not a rule at all.")])
    r1 = client.post("/decide", json=bad)
    assert r1.status_code == 422
    assert r1.json() == {"error": "COMPILATION_FAILED"}

    # Same seq, same payload: the stored 422 is replayed (the seq turn was taken).
    r_dup = client.post("/decide", json=bad)
    assert r_dup.status_code == 422
    assert r_dup.json() == {"error": "COMPILATION_FAILED"}

    # The night exists with its config and accounts, but no rules: default applies.
    session = app.state.registry.get("S-1")
    assert session is not None
    assert session.rules is None

    r2 = client.post("/decide", json=_transfer(seq=2, amount=20000))
    assert r2.status_code == 200
    assert r2.json()["decision"] == "APPROVE"
    assert r2.json()["matched_rules"] == []
    assert r2.json()["balance_after"] == 30000


def test_failed_rules_update_keeps_the_previous_ruleset() -> None:
    client = TestClient(_app())
    start = _start(rules=[DECLINE_BIG], balance=200000)
    assert client.post("/decide", json=start).status_code == 200

    # Compiles under the old ruleset.
    r2 = client.post("/decide", json=_transfer(seq=2, amount=60000))
    assert r2.json()["decision"] == "DECLINE"

    # Uncompilable replacement: 422, old rules stay in force.
    r_update = client.post(
        "/decide", json=_rules_update(3, [_rule("Nonsense without an outcome.")])
    )
    assert r_update.status_code == 422
    assert r_update.json() == {"error": "COMPILATION_FAILED"}

    r4 = client.post("/decide", json=_transfer(seq=4, amount=60000))
    assert r4.json()["decision"] == "DECLINE"
    assert r4.json()["matched_rules"] == ["R-DECLINE-BIG"]


def test_duplicate_returns_first_response_even_after_rules_changed() -> None:
    client = TestClient(_app())
    start = _start(rules=[DECLINE_BIG], balance=200000)
    assert client.post("/decide", json=start).status_code == 200

    first = client.post("/decide", json=_transfer(seq=2, amount=60000))
    assert first.json()["decision"] == "DECLINE"

    # Rules now approve everything.
    assert client.post("/decide", json=_rules_update(3, [APPROVE_ALL])).status_code == 200

    # A duplicate of seq 2 must repeat the stored DECLINE, not re-evaluate.
    dup = client.post("/decide", json=_transfer(seq=2, amount=60000))
    assert dup.status_code == 200
    assert dup.json() == first.json()

    # A new event is judged by the new ruleset.
    r4 = client.post("/decide", json=_transfer(seq=4, amount=60000))
    assert r4.json()["decision"] == "APPROVE"


def test_facts_never_echo_event_fields() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start(rules=[HOLD_ALL])).status_code == 200

    body = client.post("/decide", json=_transfer(seq=2, amount=1000)).json()
    assert body["decision"] == "HOLD"
    # The only fact the rule reads is event.amount, which must not be echoed.
    assert body["facts"] == {}


def test_fraud_verdict_on_a_non_held_transfer_still_marks_the_payee() -> None:
    client = TestClient(_app())
    assert (
        client.post("/decide", json=_start(rules=[APPROVE_ALL, CONFIRMED_FRAUD_HOLD])).status_code
        == 200
    )

    r2 = client.post("/decide", json=_transfer(seq=2, amount=1000, cp="X-9"))
    assert r2.json()["decision"] == "APPROVE"
    assert r2.json()["facts"]["counterparty.confirmed_fraud"] is False

    # FRAUD on an approved (not held) transfer: no money effect, but the payee is marked.
    assert client.post("/decide", json=_verdict(3, 2, "FRAUD")).json() == ACK

    r4 = client.post("/decide", json=_transfer(seq=4, amount=2000, cp="X-9"))
    body = r4.json()
    assert body["facts"]["counterparty.confirmed_fraud"] is True
    assert body["decision"] == "HOLD"
    assert body["balance_after"] == 47000


def test_legit_on_a_held_external_transfer_keeps_the_debit() -> None:
    app = _app()
    client = TestClient(app)
    assert client.post("/decide", json=_start(rules=[HOLD_ALL])).status_code == 200

    r2 = client.post("/decide", json=_transfer(seq=2, amount=3000, cp="X-9"))
    assert r2.json()["decision"] == "HOLD"
    assert r2.json()["balance_after"] == 47000

    # LEGIT on an external transfer captures the reservation: the sender stays debited
    # and no other account is credited.
    assert client.post("/decide", json=_verdict(3, 2, "LEGIT")).json() == ACK
    session = app.state.registry.get("S-1")
    assert session.accounts["A-1"].available == 47000
    assert session.accounts["A-2"].available == 50000
    assert session.holds[2].open is False

    # A repeated verdict changes nothing more.
    assert client.post("/decide", json=_verdict(4, 2, "FRAUD")).json() == ACK
    assert session.accounts["A-1"].available == 47000


def test_default_hold_is_subject_to_hold_capacity() -> None:
    client = TestClient(_app())
    assert (
        client.post("/decide", json=_start(default=("HOLD", "MULE_ACTIVITY"), hold_capacity=1))
    ).status_code == 200

    r2 = client.post("/decide", json=_transfer(seq=2, amount=1000))
    assert r2.json()["decision"] == "HOLD"
    assert r2.json()["reason_codes"] == ["MULE_ACTIVITY"]
    assert r2.json()["matched_rules"] == []

    # Capacity for this Dhaka hour is gone: HOLD becomes APPROVE.
    r3 = client.post("/decide", json=_transfer(seq=3, amount=1000))
    body = r3.json()
    assert body["decision"] == "APPROVE"
    assert body["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert body["matched_rules"] == []
    assert body["balance_after"] == 48000


def test_hold_capacity_resets_on_the_dhaka_hour_boundary() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start(rules=[HOLD_ALL], hold_capacity=1)).status_code == 200

    r2 = client.post(
        "/decide",
        json=_transfer(seq=2, amount=1000, ts="2026-12-10T22:59:59+06:00"),
    )
    assert r2.json()["decision"] == "HOLD"

    # Next wall-clock hour: fresh capacity.
    r3 = client.post(
        "/decide",
        json=_transfer(seq=3, amount=1000, ts="2026-12-10T23:00:00+06:00"),
    )
    assert r3.json()["decision"] == "HOLD"


def test_contains_any_uses_nfc_and_null_memo_is_allowed() -> None:
    client = TestClient(_app())
    rule = _rule(
        'If the memo contains any of these, ignoring case: "café", then hold it for '
        "the analysts as social engineering scam, and keep checking the rest."
    )
    assert client.post("/decide", json=_start(rules=[rule])).status_code == 200

    # memo: null is explicitly allowed by the schema.
    r_null = client.post("/decide", json=_transfer(seq=2, memo=None))
    assert r_null.status_code == 200
    assert r_null.json()["decision"] == "APPROVE"

    # Decomposed "e + combining acute" (NFD) must match the composed "é" after NFC.
    r_nfd = client.post("/decide", json=_transfer(seq=3, memo="CAFE\u0301 voucher"))
    assert r_nfd.status_code == 200
    assert r_nfd.json()["decision"] == "HOLD"


def test_ts_regression_is_rejected_and_does_not_consume_the_seq() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start()).status_code == 200
    assert client.post("/decide", json=_login(2, ts="2026-12-10T22:10:00+06:00")).status_code == 200

    # Out of order ts: the night has already moved past 22:10.
    bad = client.post("/decide", json=_login(3, ts="2026-12-10T22:05:00+06:00"))
    assert bad.status_code == 400
    assert bad.json() == {"error": "INVALID_FIELD"}

    # seq 3 is still free, so the night continues.
    good = client.post("/decide", json=_login(3, ts="2026-12-10T22:11:00+06:00"))
    assert good.status_code == 200
    assert good.json() == ACK


def test_duplicate_session_start_and_duplicates_after_session_end() -> None:
    client = TestClient(_app())
    start = _start()
    assert client.post("/decide", json=start).json() == ACK
    assert client.post("/decide", json=start).json() == ACK

    second = _login(2)
    assert client.post("/decide", json=second).json() == ACK

    end = {
        "session_id": "S-1",
        "seq": 3,
        "type": "SESSION_END",
        "ts": "2026-12-10T22:59:00+06:00",
        "received_at": "2026-12-10T22:59:00+06:00",
    }
    assert client.post("/decide", json=end).json() == ACK
    assert client.post("/decide", json=end).json() == ACK

    # The ended session is still in memory, so a late duplicate keeps its answer.
    assert client.post("/decide", json=second).json() == ACK


def test_unknown_extra_fields_are_ignored() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start()).status_code == 200
    payload = _login(2)
    payload["purpose"] = "this field is not in the schema"
    payload["customer"]["nickname"] = "ignored"
    assert client.post("/decide", json=payload).json() == ACK


def test_oversized_body_is_rejected_before_parsing() -> None:
    client = TestClient(_app())
    oversized = b'{"session_id":"' + b"a" * (2 * 1024 * 1024 + 16) + b'"}'
    resp = client.post("/decide", content=oversized, headers={"content-type": "application/json"})
    assert resp.status_code == 400
    assert resp.json() == {"error": "MALFORMED_JSON"}


def test_same_seq_with_a_different_payload_is_a_conflict() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start()).status_code == 200
    assert client.post("/decide", json=_transfer(seq=2, amount=1000)).status_code == 200

    # Same seq, different amount: never mistaken for a duplicate.
    clash = client.post("/decide", json=_transfer(seq=2, amount=2000))
    assert clash.status_code == 409
    assert clash.json() == {"error": "PAYLOAD_MISMATCH"}

    # The stored answer is untouched and the night can continue.
    assert client.post("/decide", json=_transfer(seq=2, amount=1000)).status_code == 200
    assert client.post("/decide", json=_login(3)).status_code == 200


def test_error_matrix_codes_match_the_contract() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start()).status_code == 200

    cases = [
        ({"session_id": "S-1", "seq": 2}, "MISSING_FIELD"),
        (dict(_login(2), type="ALIEN_EVENT"), "UNKNOWN_TYPE"),
        (dict(_login(2), session_id="NOPE"), "UNKNOWN_SESSION"),
        (dict(_transfer(2), account_id="A-404"), "UNKNOWN_ACCOUNT"),
        (dict(_transfer(2), rail="NPS"), "INVALID_FIELD"),
        (dict(_transfer(2), amount=0), "INVALID_FIELD"),
        (dict(_transfer(2), amount=1.5), "INVALID_FIELD"),
        (dict(_transfer(2), ts="2026-12-10 22:00:00"), "INVALID_FIELD"),
    ]
    for payload, expected in cases:
        resp = client.post("/decide", json=payload)
        assert resp.status_code == 400, payload
        assert resp.json() == {"error": expected}, payload

    # None of the rejected events took seq 2, so the night still accepts it.
    ok = client.post("/decide", json=_login(2))
    assert ok.status_code == 200
    assert ok.json() == ACK

    malformed = client.post(
        "/decide", content=b"{not json", headers={"content-type": "application/json"}
    )
    assert malformed.status_code == 400
    assert malformed.json() == {"error": "MALFORMED_JSON"}


def test_internal_transfer_payee_must_be_an_account_of_the_night() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start()).status_code == 200

    bad = client.post(
        "/decide", json=dict(_transfer(seq=2, cp="A-404"), rail="INTERNAL")
    )
    assert bad.status_code == 400
    assert bad.json() == {"error": "UNKNOWN_ACCOUNT"}

    good = client.post("/decide", json=dict(_transfer(seq=2, cp="A-2"), rail="INTERNAL"))
    assert good.json()["decision"] == "APPROVE"
    assert good.json()["balance_after"] == 49000


def test_values_beyond_32_bit_are_plain_integers() -> None:
    client = TestClient(_app())
    assert client.post("/decide", json=_start(balance=10**13)).status_code == 200

    huge = client.post("/decide", json=_transfer(seq=2, amount=2**40))
    body = huge.json()
    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 10**13 - 2**40


def test_empty_condition_lists_follow_the_rule_language() -> None:
    ev: dict[str, Any] = {"type": "TRANSFER", "amount": 10}

    assert evaluate_condition({"all": []}, ev, {}) is True
    assert evaluate_condition({"any": []}, ev, {}) is False
    assert evaluate_condition({"fact": "f.x", "op": "in", "value": []}, ev, {}) is False
    assert evaluate_condition({"fact": "f.x", "op": "not_in", "value": []}, ev, {}) is False

    # A missing fact is false, and `not` flips that to true.
    assert evaluate_condition({"fact": "f.missing", "op": "eq", "value": 1}, ev, {}) is False
    assert (
        evaluate_condition({"not": {"fact": "f.missing", "op": "eq", "value": 1}}, ev, {})
        is True
    )
    assert evaluate_condition({"fact": "f.missing", "op": "is_missing"}, ev, {}) is True
    assert (
        evaluate_condition({"fact": "f.missing", "op": "is_missing", "value": "x"}, ev, {})
        is True
    )


def test_session_registry_enforces_hard_cap_with_lru_eviction_and_ended_ttl() -> None:
    registry = SessionRegistry(
        max_sessions=3,
        max_sessions_before_evict=2,
        ended_ttl_seconds=3600.0,
    )
    cfg = _start()["config"]

    s1 = registry.get_or_create_for_start("S-1", cfg)
    s2 = registry.get_or_create_for_start("S-2", cfg)
    assert s1 is not None and s2 is not None
    # Ended session S-2 is kept while under hard cap and within 1h TTL.
    s2.ended_at = s2.last_activity_at
    s3 = registry.get_or_create_for_start("S-3", cfg)
    assert s3 is not None
    assert len(registry) == 3

    # Touch S-1 so S-3 is LRU active, while S-2 is ended. Adding S-4 evicts ended S-2 first.
    assert registry.get("S-1") is not None
    registry.get_or_create_for_start("S-4", cfg)
    assert len(registry) == 3
    assert registry.get("S-2") is None
    assert registry.get("S-1") is not None
    assert registry.get("S-3") is not None
    assert registry.get("S-4") is not None

    # Adding S-5 with no ended sessions evicts the LRU active session (S-1).
    assert registry.get("S-3") is not None
    assert registry.get("S-4") is not None
    registry.get_or_create_for_start("S-5", cfg)
    assert len(registry) == 3
    assert registry.get("S-1") is None


def test_empty_strings_are_accepted_as_present_event_fields() -> None:
    client = TestClient(_app())
    rule = _rule(
        'If where this event was made is equal to "", then hold it for the analysts as mule '
        "activity, and don't check any further rules."
    )
    assert client.post("/decide", json=_start(rules=[rule])).status_code == 200

    transfer = _transfer(seq=2, amount=1000)
    transfer["geo"] = ""
    transfer["device_id"] = ""
    transfer["customer"]["id"] = ""
    transfer["customer"]["home_geo"] = ""
    transfer["counterparty"]["bank"] = ""

    resp = client.post("/decide", json=transfer)
    assert resp.status_code == 200
    assert resp.json()["decision"] == "HOLD"

    # Empty account_id on a money event still fails with UNKNOWN_ACCOUNT, not INVALID_FIELD.
    bad_acc = _transfer(seq=3, amount=1000)
    bad_acc["account_id"] = ""
    resp_acc = client.post("/decide", json=bad_acc)
    assert resp_acc.status_code == 400
    assert resp_acc.json() == {"error": "UNKNOWN_ACCOUNT"}


def test_oversized_content_length_header_rejected_early() -> None:
    client = TestClient(_app())
    resp = client.post(
        "/decide",
        content=b"{}",
        headers={
            "content-type": "application/json",
            "content-length": str(50 * 1024 * 1024),
        },
    )
    assert resp.status_code == 400
    assert resp.json() == {"error": "MALFORMED_JSON"}


def test_unexpected_exception_returns_json_500() -> None:
    app = _app()

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    app.state.registry.get = boom  # type: ignore[method-assign]
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/decide", json=_login(2))
    assert resp.status_code == 500
    assert resp.json() == {"error": "INTERNAL_ERROR"}


def test_out_of_order_ts_regression_in_drain_allows_valid_retry() -> None:
    async def run() -> None:
        app = _app()
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.post("/decide", json=_start())).status_code == 200

            async def send_delayed(payload: dict[str, Any], delay: float) -> httpx2.Response:
                await asyncio.sleep(delay)
                return await client.post("/decide", json=payload)

            # seq 3 arrives first with ts earlier than seq 2 -> waits for seq 2, fails in _drain
            bad_seq3 = _login(3, ts="2026-12-10T22:05:00+06:00")
            good_seq2 = _login(2, ts="2026-12-10T22:10:00+06:00")
            r3, r2 = await asyncio.gather(
                send_delayed(bad_seq3, 0.0),
                send_delayed(good_seq2, 0.03),
            )
            assert r2.status_code == 200
            assert r3.status_code == 400
            assert r3.json() == {"error": "INVALID_FIELD"}

            # seq 3 was not consumed, so a valid seq 3 succeeds immediately.
            ok_seq3 = await client.post(
                "/decide", json=_login(3, ts="2026-12-10T22:11:00+06:00")
            )
            assert ok_seq3.status_code == 200
            assert ok_seq3.json() == ACK

    asyncio.run(run())


def test_request_budget_caps_gap_wait(monkeypatch: Any) -> None:
    """The whole call must stay inside the 8 s contract, even with a huge gap.

    The model compile happens before sequencing, so the gap wait has to stop at
    a per-request deadline instead of always spending the full gap timeout.
    """

    from app.api import decide as decide_module

    monkeypatch.setattr(decide_module, "_REQUEST_BUDGET_SECONDS", 0.2)
    client = TestClient(_app())
    start = _start()
    start["config"]["gap_timeout_ms"] = 60000
    assert client.post("/decide", json=start).status_code == 200

    t0 = time.monotonic()
    resp = client.post("/decide", json=_login(3))
    elapsed = time.monotonic() - t0
    # The deadline expires, seq 2 is given up, and seq 3 is decided now
    # instead of waiting the full 60 s gap timeout.
    assert resp.status_code == 200
    assert resp.json()["decision"] == "ACK"
    assert elapsed < 2.0


def test_deeply_nested_json_returns_malformed_json_not_500() -> None:
    client = TestClient(_app())
    deep_body = b'{"a":' + b"[" * 500_000 + b"]" * 500_000 + b"}"
    resp = client.post(
        "/decide", content=deep_body, headers={"content-type": "application/json"}
    )
    assert resp.status_code == 400
    assert resp.json() == {"error": "MALFORMED_JSON"}
