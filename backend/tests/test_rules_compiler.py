from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.engine.rules import (
    compile_rule_deterministic,
    compile_ruleset_deterministic,
    evaluate_condition,
)


def make_rule(
    text: str, rid: str = "R-1", priority: int = 10, enabled: bool = True
) -> dict[str, Any]:
    return {"id": rid, "priority": priority, "enabled": enabled, "text": text}


def test_operators_and_missing_type_strictness() -> None:
    ev = {
        "type": "TRANSFER",
        "amount": 5000,
        "rail": "NPSB",
        "memo": "Cash Bonus Bangla ক্যাশ",
        "counterparty": {"first_seen": None},
    }
    facts = {"counterparty.is_new": True, "f.last_memo": None}

    # Strict bool != int
    assert (
        evaluate_condition({"fact": "counterparty.is_new", "op": "eq", "value": 1}, ev, facts)
        is False
    )
    assert (
        evaluate_condition({"fact": "counterparty.is_new", "op": "neq", "value": 1}, ev, facts)
        is False
    )
    assert (
        evaluate_condition({"fact": "counterparty.is_new", "op": "eq", "value": True}, ev, facts)
        is True
    )

    # Missing fact: false for all ops except is_missing, and not flips it to true
    assert (
        evaluate_condition({"fact": "f.last_memo", "op": "is_missing", "value": None}, ev, facts)
        is True
    )
    assert (
        evaluate_condition({"fact": "f.last_memo", "op": "neq", "value": "abc"}, ev, facts)
        is False
    )
    assert (
        evaluate_condition({"fact": "f.last_memo", "op": "not_in", "value": ["abc"]}, ev, facts)
        is False
    )
    assert (
        evaluate_condition(
            {"not": {"fact": "f.last_memo", "op": "not_in", "value": ["abc"]}}, ev, facts
        )
        is True
    )

    # Empty all / empty any / empty in / empty not_in / empty contains_any
    assert evaluate_condition({"all": []}, ev, facts) is True
    assert evaluate_condition({"any": []}, ev, facts) is False
    assert evaluate_condition({"fact": "event.rail", "op": "in", "value": []}, ev, facts) is False
    assert (
        evaluate_condition({"fact": "event.rail", "op": "not_in", "value": []}, ev, facts) is True
    )
    assert (
        evaluate_condition({"fact": "event.memo", "op": "contains_any", "value": []}, ev, facts)
        is False
    )

    # contains_any NFC + lowercase + empty string
    assert (
        evaluate_condition(
            {"fact": "event.memo", "op": "contains_any", "value": ["bonus", "prize"]}, ev, facts
        )
        is True
    )
    assert (
        evaluate_condition(
            {"fact": "event.memo", "op": "contains_any", "value": [""]}, ev, facts
        )
        is True
    )
    assert (
        evaluate_condition(
            {"fact": "event.amount", "op": "contains_any", "value": ["5000"]}, ev, facts
        )
        is False
    )

    # Large >32-bit integers
    big_ev = {"type": "TRANSFER", "amount": 5_000_000_000_000}
    assert (
        evaluate_condition(
            {"fact": "event.amount", "op": "gt", "value": 4_999_999_999_999}, big_ev, {}
        )
        is True
    )


def test_compile_night_0_rulesets_exact() -> None:
    n0_path = Path(__file__).resolve().parents[2] / "problem_set" / "Night_Watch_Night_0.json"
    if not n0_path.exists():
        pytest.skip("problem_set/ is not part of the repository; Night 0 replay needs it")
    with n0_path.open() as f:
        n0 = json.load(f)

    rs1 = n0["deliveries"][0]["event"]["config"]["rules"]
    c1 = compile_ruleset_deterministic(rs1)
    assert c1 is not None and len(c1) == 1
    assert c1[0].when == {
        "all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        ]
    }
    assert c1[0].then_decision == "DECLINE"
    assert c1[0].then_reason == "ACCOUNT_TAKEOVER"
    assert c1[0].then_freeze is True
    assert c1[0].stop is True

    rs2 = n0["deliveries"][4]["event"]["rules"]
    c2 = compile_ruleset_deterministic(rs2)
    assert c2 is not None and len(c2) == 2
    assert c2[1].when == {
        "all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        ]
    }
    assert c2[1].then_decision == "HOLD"
    assert c2[1].then_freeze is False
    assert c2[1].stop is False


def test_compile_all_rule_language_conventions() -> None:
    # Outcome first, lists, contains_any with quotes & Bangla, not, empty lists, unknown fact
    r_list = compile_rule_deterministic(
        make_rule(
            'Hold it for the analysts as social engineering scam when all of these: '
            'the customer is aged 60 or more, the memo contains any of these, ignoring case: '
            '"Cash", "ক্যাশ", and the merchant\'s country is none of these: "BD". '
            'Keep checking the rest.'
        )
    )
    assert r_list.then_decision == "HOLD"
    assert r_list.then_reason == "SOCIAL_ENGINEERING_SCAM"
    assert r_list.stop is False
    assert r_list.when == {
        "all": [
            {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
            {"fact": "event.memo", "op": "contains_any", "value": ["Cash", "ক্যাশ"]},
            {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
        ]
    }

    # Negation + is_missing + type mismatch explicit typing ("the number 1")
    r_not = compile_rule_deterministic(
        make_rule(
            "If it is not the case that both the memo is missing or null and "
            "whether the payee is new equals the number 1, then approve it with no fraud reason, "
            "and don't check any further rules."
        )
    )
    assert r_not.then_decision == "APPROVE"
    assert r_not.then_reason == "NONE"
    assert r_not.stop is True
    assert r_not.when == {
        "not": {
            "all": [
                {"fact": "event.memo", "op": "is_missing", "value": None},
                {"fact": "counterparty.is_new", "op": "eq", "value": 1},
            ]
        }
    }

    # Empty lists & unknown out-of-table window compiles cleanly without 422
    r_empty = compile_rule_deterministic(
        make_rule(
            "If all of an empty list of conditions are met, which is always true, "
            "and the number of outgoing payments (transfers, MFS cash-outs, card payments or "
            "bill payments) from the same account in the 7 minutes before this one is 2 or more, "
            "then decline it as mule activity, and don't check any further rules."
        )
    )
    assert r_empty.when["all"][0] == {"all": []}
    assert r_empty.when["all"][1]["fact"].startswith("unknown.")
    assert r_empty.matches({"type": "TRANSFER"}, {}) is False

    # Unknown risk score compiles to missing fact
    r_unknown = compile_rule_deterministic(
        make_rule(
            "If the risk score is more than 80, then decline it as card testing, "
            "and keep checking the rest."
        )
    )
    assert r_unknown.when["fact"].startswith("unknown.")
    assert r_unknown.matches({"type": "CARD_TXN"}, {}) is False

    # Unparseable rule fails deterministic compilation
    res = compile_ruleset_deterministic(
        {
            "version": "R-BAD",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [make_rule("Blah blah nonsense without outcome")],
        }
    )
    assert res is None


def test_compile_entry_mode_and_source_shorthands() -> None:
    # Rule Language calls event.entry_mode "How the card was used". All three
    # desk phrasings must compile, not fall through to the model.
    for text in (
        "If the card was used with entry mode POS, then decline it as card testing, "
        "and keep checking the rest.",
        "If how the card was used is POS, then decline it as card testing, "
        "and keep checking the rest.",
        "If the entry mode is POS, then decline it as card testing, "
        "and keep checking the rest.",
    ):
        rule = compile_rule_deterministic(make_rule(text))
        assert rule.when == {"fact": "event.entry_mode", "op": "eq", "value": "POS"}

    online = compile_rule_deterministic(
        make_rule(
            "If the card was used with entry mode ONLINE, then decline it as card "
            "testing, and keep checking the rest."
        )
    )
    assert online.when == {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}

    # event.source_country and event.source, phrased the way the keyword table describes them.
    source_country = compile_rule_deterministic(
        make_rule(
            'If the remittance came from "AE", then hold it for the analysts as mule '
            "activity, and keep checking the rest."
        )
    )
    assert source_country.when == {
        "fact": "event.source_country",
        "op": "eq",
        "value": "AE",
    }

    salary_source = compile_rule_deterministic(
        make_rule(
            'If the salary was paid by "ACME Ltd", then approve it with no fraud reason, '
            "and keep checking the rest."
        )
    )
    assert salary_source.when == {"fact": "event.source", "op": "eq", "value": "ACME Ltd"}


def test_undefined_facts_never_bind_to_real_fields() -> None:
    # Rule Language 1.1: a rule may mention something the keyword table does not
    # define. 1.6 says that reads a missing fact, so the rule never matches. It
    # must not silently bind the text to a real field and change a decision.
    cases = {
        'the merchant\'s reputation is "BAD"': "unknown.",
        "the merchant's country risk score is 2 or more": "unknown.",
        "the number of transfers from this account to the merchant in the 10 minutes "
        "before this one is 3 or more": "unknown.",
        'the payee\'s country is "AE"': "unknown.",
        'the payee\'s city is "Dhaka"': "unknown.",
        'the agent\'s city is "Dhaka"': "unknown.",
        "the number of transfers to this payee in the 10 minutes before this one is 3 or "
        "more": "unknown.",
        "the transaction amount in USD is 500 or more": "unknown.",
        "the device age is less than 30 days": "unknown.",
        "the device age is missing or null": "unknown.",
        "the device age is one of: 1, 2": "unknown.",
        "the number of incoming remittances in the 30 minutes before this one is 2 or "
        "more": "unknown.",
        "the risk score is more than 80": "unknown.",
    }
    for clause, prefix in cases.items():
        rule = compile_rule_deterministic(
            make_rule(
                f"If {clause}, then decline it as card testing, and keep checking the rest."
            )
        )
        assert rule.when["fact"].startswith(prefix), (clause, rule.when)

    payee_acc = compile_rule_deterministic(
        make_rule(
            'If the payee\'s account is "A-2", then hold it for the analysts as mule '
            "activity, and keep checking the rest."
        )
    )
    assert payee_acc.when == {
        "fact": "event.counterparty.account_id",
        "op": "eq",
        "value": "A-2",
    }

    ref_seq_rule = compile_rule_deterministic(
        make_rule(
            "If the seq of the earlier event the verdict is about is 2, then approve it "
            "with no fraud reason, and keep checking the rest."
        )
    )
    assert ref_seq_rule.when == {"fact": "event.ref_seq", "op": "eq", "value": 2}


def test_keyword_table_disambiguation_and_compound_clauses() -> None:
    cases = [
        (
            "If the number of different customers among earlier logins or transfers of the same "
            "device in the 60 minutes before this event is 2 or more, then hold it for the "
            "analysts as mule activity, and keep checking the rest.",
            {"fact": "f.dev_people_60m", "op": "gte", "value": 2},
        ),
        (
            "If the memo of the latest earlier transfer or MFS cash-out of the same account "
            'contains any of these, ignoring case: "test", then hold it for the analysts as '
            "social engineering scam, and keep checking the rest.",
            {"fact": "f.last_out_memo", "op": "contains_any", "value": ["test"]},
        ),
        (
            "If the method of the latest earlier password reset of the same customer is "
            '"CALL_CENTER", then hold it for the analysts as account takeover, and keep '
            "checking the rest.",
            {"fact": "f.last_reset_method", "op": "eq", "value": "CALL_CENTER"},
        ),
        (
            "If the sum of amounts of earlier transfers of the same account whose payee first "
            "seen is missing or null in the 90 minutes before this event is 50000 or more, "
            "then hold it for the analysts as mule activity, and keep checking the rest.",
            {"fact": "f.out_new_sum_90m", "op": "gte", "value": 50000},
        ),
        (
            'If the customer\'s home city is "Dhaka", then approve it with no fraud reason, '
            "and keep checking the rest.",
            {"fact": "event.customer.home_geo", "op": "eq", "value": "Dhaka"},
        ),
        (
            "If where this event was made is not the customer's home city, then hold it for "
            "the analysts as account takeover, and keep checking the rest.",
            {"fact": "txn.geo_is_home", "op": "eq", "value": False},
        ),
        (
            "If days since the customer's account was opened is less than 30, then hold it "
            "for the analysts as mule activity, and keep checking the rest.",
            {"fact": "event.customer.account_age_days", "op": "lt", "value": 30},
        ),
        (
            "If the customer was last active 180 or more days before tonight, then decline it "
            "as dormant reactivation, and keep checking the rest.",
            {"fact": "event.customer.last_active_days", "op": "gte", "value": 180},
        ),
        (
            'If the account saved as a payee is "X-1", then hold it for the analysts as mule '
            "activity, and keep checking the rest.",
            {"fact": "event.beneficiary.account_id", "op": "eq", "value": "X-1"},
        ),
        (
            'If the saved payee\'s bank is "City Bank", then hold it for the analysts as mule '
            "activity, and keep checking the rest.",
            {"fact": "event.beneficiary.bank", "op": "eq", "value": "City Bank"},
        ),
        (
            "If the customer last failed to log in 10 minutes ago or less, then hold it for "
            "the analysts as account takeover, and keep checking the rest.",
            {"fact": "f.mins_since_fail", "op": "lte", "value": 10},
        ),
        (
            "If the payee was first paid less than 30 days ago, then hold it for the analysts "
            "as mule activity, and keep checking the rest.",
            {"fact": "counterparty.first_seen_days", "op": "lt", "value": 30},
        ),
        (
            "If the beneficiary was added 10 or fewer minutes ago, then decline it as social "
            "engineering scam, and keep checking the rest.",
            {"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 10},
        ),
        (
            "If the memo contains any of an empty list of values, which is never true, then "
            "approve it with no fraud reason, and keep checking the rest.",
            {"fact": "event.memo", "op": "contains_any", "value": []},
        ),
        (
            "If the rail is one of these: NPSB, BEFTN, and the amount is 50000 or more, then "
            "hold it for the analysts as mule activity, and keep checking the rest.",
            {
                "all": [
                    {"fact": "event.rail", "op": "in", "value": ["NPSB", "BEFTN"]},
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                ]
            },
        ),
        (
            "If either (the amount is 50000 or more and the rail is NPSB) or the customer is "
            "elderly, then hold it for the analysts as mule activity, and keep checking the rest.",
            {
                "any": [
                    {
                        "all": [
                            {"fact": "event.amount", "op": "gte", "value": 50000},
                            {"fact": "event.rail", "op": "eq", "value": "NPSB"},
                        ]
                    },
                    {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                ]
            },
        ),
    ]
    for text, expected_when in cases:
        compiled = compile_rule_deterministic(make_rule(text))
        assert compiled.when == expected_when, (text, compiled.when)
