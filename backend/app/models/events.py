from __future__ import annotations

import json
from typing import Any

MONEY_IN_TYPES: frozenset[str] = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT_TYPES: frozenset[str] = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_TYPES: frozenset[str] = MONEY_IN_TYPES | MONEY_OUT_TYPES
NON_MONEY_TYPES: frozenset[str] = frozenset(
    {
        "LOGIN",
        "DEVICE_CHANGE",
        "SIM_SWAP",
        "PASSWORD_RESET",
        "BENEFICIARY_ADD",
        "ANALYST_VERDICT",
        "RULES_UPDATE",
        "SESSION_START",
        "SESSION_END",
    }
)
EVENT_TYPES: frozenset[str] = MONEY_TYPES | NON_MONEY_TYPES

RAILS: frozenset[str] = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
ENTRY_MODES: frozenset[str] = frozenset({"ONLINE", "POS"})
VERDICTS: frozenset[str] = frozenset({"FRAUD", "LEGIT"})
SEGMENTS: frozenset[str] = frozenset(
    {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
)
AGE_BANDS: frozenset[str] = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})
DECISIONS: frozenset[str] = frozenset({"APPROVE", "HOLD", "DECLINE"})
REASON_CODES: frozenset[str] = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
        "NONE",
    }
)


def canonical_payload(payload: dict[str, Any]) -> str:
    """Return canonical compact JSON for duplicate and mismatch comparison."""

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
