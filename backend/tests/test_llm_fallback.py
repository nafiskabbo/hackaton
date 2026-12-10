from __future__ import annotations

import json
from typing import Any

import httpx2
from fastapi.testclient import TestClient

from app.core.settings import Settings
from app.main import create_app


def _settings_with_llm(
    timeout: float = 2.5,
    models: tuple[str, ...] = ("gemini-4-hydrogen", "gemini-3.5-flash-lite"),
) -> Settings:
    return Settings(
        service_name="night-watch",
        version="0.1.0",
        environment="test",
        log_level="INFO",
        llm_base_url="https://llm.example.test/v1",
        llm_api_key="secret-test-key",
        llm_models=models,
        llm_timeout_seconds=timeout,
    )


def _make_start(
    rules: list[dict[str, Any]],
    session_id: str = "S-LLM",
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
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
            "rules": {
                "version": "R-1",
                "default": {"decision": default_decision, "reason": default_reason},
                "rules": rules,
            },
        },
    }


def _make_transfer(seq: int, amount: int = 5000, session_id: str = "S-LLM") -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": f"2026-12-10T22:0{seq}:00+06:00",
        "received_at": f"2026-12-10T22:0{seq}:00+06:00",
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 300,
            "last_active_days": 1,
            "avg_monthly_out": 20000,
            "home_geo": "Dhaka",
        },
        "account_id": "A-1",
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }


def test_deterministic_path_does_not_call_llm() -> None:
    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return httpx2.Response(500)

    app = create_app(_settings_with_llm())
    app.state.llm_transport = httpx2.MockTransport(handler)
    client = TestClient(app)

    r = client.post(
        "/decide",
        json=_make_start(
            [
                {
                    "id": "R-1",
                    "priority": 10,
                    "enabled": True,
                    "text": "If the amount is 1000 Taka or more, then hold it for the analysts "
                    "as card testing, and don't check any further rules.",
                }
            ]
        ),
    )
    assert r.status_code == 200
    assert called is False


def test_llm_fallback_compiles_unusual_phrasing_and_caches() -> None:
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        req_body = json.loads(request.content)
        assert req_body["temperature"] == 0
        assert req_body["response_format"] == {"type": "json_object"}
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "rules": [
                                        {
                                            "id": "R-EXOTIC",
                                            "when": {
                                                "fact": "event.amount",
                                                "op": "gte",
                                                "value": 4000,
                                            },
                                            "then": {
                                                "decision": "HOLD",
                                                "reason": "MULE_ACTIVITY",
                                                "freeze": False,
                                            },
                                            "stop": True,
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    app = create_app(_settings_with_llm())
    app.state.llm_transport = httpx2.MockTransport(handler)
    client = TestClient(app)

    exotic_rule = {
        "id": "R-EXOTIC",
        "priority": 10,
        "enabled": True,
        "text": "Exotic unparseable phrasing requiring fallback at 4000.",
    }
    r1 = client.post("/decide", json=_make_start([exotic_rule]))
    assert r1.status_code == 200
    assert calls == 1

    # Second session with identical ruleset hits cache (no second LLM call)
    r1b = client.post("/decide", json=_make_start([exotic_rule], session_id="S-LLM-2"))
    assert r1b.status_code == 200
    assert calls == 1

    r2 = client.post("/decide", json=_make_transfer(seq=2, amount=5000))
    assert r2.status_code == 200
    assert r2.json()["decision"] == "HOLD"
    assert r2.json()["matched_rules"] == ["R-EXOTIC"]


def test_llm_validation_rejects_malformed_outputs_and_preserves_422_semantics() -> None:
    bad_responses: list[str] = [
        # Invented feature resembling real keyword
        json.dumps(
            {
                "rules": [
                    {
                        "id": "R-BAD",
                        "when": {"fact": "f.invented_feature_99m", "op": "gte", "value": 1},
                        "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                        "stop": True,
                    }
                ]
            }
        ),
        # freeze=True on HOLD (only allowed on DECLINE)
        json.dumps(
            {
                "rules": [
                    {
                        "id": "R-BAD",
                        "when": {"fact": "event.amount", "op": "gte", "value": 1},
                        "then": {"decision": "HOLD", "reason": "NONE", "freeze": True},
                        "stop": True,
                    }
                ]
            }
        ),
        # Extra rule
        json.dumps(
            {
                "rules": [
                    {
                        "id": "R-BAD",
                        "when": {"all": []},
                        "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                        "stop": True,
                    },
                    {
                        "id": "R-EXTRA",
                        "when": {"all": []},
                        "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                        "stop": True,
                    },
                ]
            }
        ),
        # Wrong rule id
        json.dumps(
            {
                "rules": [
                    {
                        "id": "R-OTHER",
                        "when": {"all": []},
                        "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                        "stop": True,
                    }
                ]
            }
        ),
        # Invalid JSON
        "not json",
    ]

    for idx, content in enumerate(bad_responses):
        def handler(request: httpx2.Request, body: str = content) -> httpx2.Response:
            return httpx2.Response(200, json={"choices": [{"message": {"content": body}}]})

        app = create_app(_settings_with_llm())
        app.state.llm_transport = httpx2.MockTransport(handler)
        client = TestClient(app)

        start_ev = _make_start(
            [
                {
                    "id": "R-BAD",
                    "priority": 10,
                    "enabled": True,
                    "text": f"Unparseable rule {idx}",
                }
            ],
            session_id=f"S-BAD-{idx}",
            default_decision="APPROVE",
            default_reason="NONE",
        )
        r1 = client.post("/decide", json=start_ev)
        assert r1.status_code == 422
        assert r1.json() == {"error": "COMPILATION_FAILED"}

        # Duplicate of 422 SESSION_START returns 422 again
        r1_dup = client.post("/decide", json=start_ev)
        assert r1_dup.status_code == 422
        assert r1_dup.json() == {"error": "COMPILATION_FAILED"}

        # Night still exists with default outcome (no rules)
        r2 = client.post(
            "/decide",
            json=_make_transfer(seq=2, amount=5000, session_id=f"S-BAD-{idx}"),
        )
        assert r2.status_code == 200
        assert r2.json()["decision"] == "APPROVE"
        assert r2.json()["matched_rules"] == []


def test_failed_rules_update_keeps_previous_ruleset() -> None:
    app = create_app(_settings_with_llm())
    app.state.llm_transport = httpx2.MockTransport(
        lambda req: httpx2.Response(500, json={"error": "boom"})
    )
    client = TestClient(app)

    r1 = client.post(
        "/decide",
        json=_make_start(
            [
                {
                    "id": "R-PREV",
                    "priority": 10,
                    "enabled": True,
                    "text": "If the amount is 1000 Taka or more, then hold it for the analysts "
                    "as card testing, and don't check any further rules.",
                }
            ]
        ),
    )
    assert r1.status_code == 200

    # RULES_UPDATE fails compilation -> 422, takes seq 2
    upd = {
        "session_id": "S-LLM",
        "seq": 2,
        "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:01:00+06:00",
        "received_at": "2026-12-10T22:01:00+06:00",
        "rules": {
            "version": "R-2",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-NEW",
                    "priority": 10,
                    "enabled": True,
                    "text": "Completely unparseable rule text",
                }
            ],
        },
    }
    r2 = client.post("/decide", json=upd)
    assert r2.status_code == 422
    assert r2.json() == {"error": "COMPILATION_FAILED"}

    # Duplicate of failed RULES_UPDATE returns 422
    r2_dup = client.post("/decide", json=upd)
    assert r2_dup.status_code == 422
    assert r2_dup.json() == {"error": "COMPILATION_FAILED"}

    # Previous ruleset R-PREV stays in force at seq 3
    r3 = client.post("/decide", json=_make_transfer(seq=3, amount=5000))
    assert r3.status_code == 200
    assert r3.json()["decision"] == "HOLD"
    assert r3.json()["matched_rules"] == ["R-PREV"]


def test_ordered_gemini_model_fallback_tries_secondary_on_503() -> None:
    tried_models: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        req_body = json.loads(request.content)
        model = req_body["model"]
        tried_models.append(model)
        if model == "gemini-4-hydrogen":
            return httpx2.Response(503, json={"error": {"message": "high demand"}})
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "rules": [
                                        {
                                            "id": "R-FALLBACK",
                                            "when": {
                                                "fact": "event.amount",
                                                "op": "gte",
                                                "value": 3000,
                                            },
                                            "then": {
                                                "decision": "DECLINE",
                                                "reason": "CARD_TESTING",
                                                "freeze": False,
                                            },
                                            "stop": True,
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    app = create_app(_settings_with_llm(timeout=3.0))
    app.state.llm_transport = httpx2.MockTransport(handler)
    client = TestClient(app)

    r1 = client.post(
        "/decide",
        json=_make_start(
            [
                {
                    "id": "R-FALLBACK",
                    "priority": 10,
                    "enabled": True,
                    "text": "Unparseable wording needing secondary model fallback at 3000.",
                }
            ]
        ),
    )
    assert r1.status_code == 200
    assert tried_models == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]

    r2 = client.post("/decide", json=_make_transfer(seq=2, amount=3500))
    assert r2.status_code == 200
    assert r2.json()["decision"] == "DECLINE"
    assert r2.json()["reason_codes"] == ["CARD_TESTING"]
    assert r2.json()["matched_rules"] == ["R-FALLBACK"]
