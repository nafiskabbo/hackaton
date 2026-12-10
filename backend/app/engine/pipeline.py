from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from app.engine.features import compute_facts_for_rules
from app.engine.rules import (
    UNSET_COMPILED_RULES,
    CompiledRule,
    collect_ruleset_fact_names,
    compile_ruleset_deterministic,
)
from app.models.events import MONEY_IN_TYPES, MONEY_TYPES
from app.models.responses import make_ack_response
from app.state.ledger import (
    apply_analyst_verdict,
    apply_money_out,
    credit_money_in,
    freeze_account,
    try_consume_hold_capacity,
)
from app.state.session import Session, StoredOutcome


def _format_fact_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _build_explanation(
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    facts: dict[str, Any] | None = None,
) -> str:
    reasons_str = ", ".join(reason_codes)
    if matched_rules:
        base = f"{decision} by {matched_rules[-1]} ({reasons_str})"
    else:
        base = f"{decision} ({reasons_str})"

    if facts:
        facts_str = ", ".join(f"{k}={_format_fact_value(v)}" for k, v in facts.items())
        return f"{base}; facts: {facts_str}."
    return f"{base}."


def _collapse_reasons(reasons: list[str]) -> list[str]:
    if not reasons:
        return ["NONE"]
    deduped: list[str] = []
    for reason in reasons:
        if reason != "NONE" and reason not in deduped:
            deduped.append(reason)
    return deduped or ["NONE"]


def apply_event(
    session: Session,
    payload: dict[str, Any],
    ts_dt: datetime,
    compiled_rules: Any = UNSET_COMPILED_RULES,
) -> StoredOutcome:
    """Apply one validated in-sequence event to the session state."""

    event_type: str = payload["type"]

    if event_type == "SESSION_START":
        compiled = (
            compile_ruleset_deterministic(payload["config"]["rules"])
            if compiled_rules is UNSET_COMPILED_RULES
            else compiled_rules
        )
        if compiled is None:
            session.rules = None
            return StoredOutcome(status_code=422, body={"error": "COMPILATION_FAILED"})
        session.rules = compiled
        return StoredOutcome(status_code=200, body=make_ack_response())

    if event_type == "SESSION_END":
        session.ended_at = time.monotonic()
        return StoredOutcome(status_code=200, body=make_ack_response())

    if event_type == "RULES_UPDATE":
        rules_cfg = payload["rules"]
        compiled = (
            compile_ruleset_deterministic(rules_cfg)
            if compiled_rules is UNSET_COMPILED_RULES
            else compiled_rules
        )
        if compiled is None:
            return StoredOutcome(status_code=422, body={"error": "COMPILATION_FAILED"})
        default_cfg = rules_cfg["default"]
        session.default_outcome = (default_cfg["decision"], default_cfg["reason"])
        session.rules = compiled
        return StoredOutcome(status_code=200, body=make_ack_response())

    if event_type == "ANALYST_VERDICT":
        apply_analyst_verdict(session, payload["ref_seq"], payload["verdict"])
        return StoredOutcome(status_code=200, body=make_ack_response())

    if event_type not in MONEY_TYPES:
        return StoredOutcome(status_code=200, body=make_ack_response())

    account_id: str = payload["account_id"]
    amount: int = payload["amount"]

    # Step 1: Money coming in.
    if event_type in MONEY_IN_TYPES:
        balance_after = credit_money_in(session, account_id, amount)
        return StoredOutcome(
            status_code=200,
            body={
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": balance_after,
                "explanation": f"APPROVE incoming {event_type} of {amount}.",
            },
        )

    account = session.accounts[account_id]

    # Step 2: Frozen account.
    if account.frozen:
        return StoredOutcome(
            status_code=200,
            body={
                "decision": "DECLINE",
                "reason_codes": ["ACCOUNT_FROZEN"],
                "matched_rules": [],
                "actions": [],
                "balance_after": account.available,
                "explanation": "DECLINE (ACCOUNT_FROZEN).",
            },
        )

    # Step 3: Insufficient available balance.
    if account.available < amount:
        return StoredOutcome(
            status_code=200,
            body={
                "decision": "DECLINE",
                "reason_codes": ["INSUFFICIENT_FUNDS"],
                "matched_rules": [],
                "actions": [],
                "balance_after": account.available,
                "explanation": "DECLINE (INSUFFICIENT_FUNDS).",
            },
        )

    # Step 4: Rule engine (M4/M5 will populate live compiled rules & facts).
    decision, default_reason = session.default_outcome
    matched_rules: list[str] = []
    matched_reasons: list[str] = []
    freeze_triggered = False
    facts: dict[str, Any] = {}

    if session.rules:
        ordered_rules: list[CompiledRule] = sorted(
            (r for r in session.rules if r.enabled),
            key=lambda r: (r.priority, r.id),
        )
        fact_names = collect_ruleset_fact_names(ordered_rules)
        facts = compute_facts_for_rules(fact_names, session, payload, ts_dt)
        for rule in ordered_rules:
            if rule.matches(payload, facts):
                matched_rules.append(rule.id)
                matched_reasons.append(rule.then_reason)
                decision = rule.then_decision
                if rule.then_decision == "DECLINE" and rule.then_freeze:
                    freeze_triggered = True
                if rule.stop:
                    break

    reason_codes = _collapse_reasons(matched_reasons) if matched_rules else [default_reason]

    # Step 5: Hold capacity.
    if decision == "HOLD" and not try_consume_hold_capacity(session, ts_dt):
        decision = "APPROVE"
        reason_codes = ["HOLD_CAPACITY_EXCEEDED"]

    # Step 6: Freeze.
    actions: list[dict[str, str]] = []
    if decision == "DECLINE" and freeze_triggered:
        actions = [freeze_account(session, account_id)]

    # Step 7: Apply and store.
    seq: int = payload["seq"]
    balance_after = apply_money_out(session, seq, payload, decision)
    explanation = _build_explanation(decision, reason_codes, matched_rules, facts)

    return StoredOutcome(
        status_code=200,
        body={
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": balance_after,
            "facts": facts,
            "explanation": explanation,
        },
    )
