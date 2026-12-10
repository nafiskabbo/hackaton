from __future__ import annotations

from typing import Any

ACK_RESPONSE: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


def make_ack_response() -> dict[str, Any]:
    """Return a fresh copy of the standard ACK response."""

    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }
