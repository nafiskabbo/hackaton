from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

from app.core.errors import ApiError
from app.models.events import (
    AGE_BANDS,
    DECISIONS,
    ENTRY_MODES,
    EVENT_TYPES,
    MONEY_TYPES,
    RAILS,
    SEGMENTS,
    VERDICTS,
)

_DHAKA_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and len(value) > 0


def parse_dhaka_ts(value: Any) -> datetime | None:
    """Parse a strict YYYY-MM-DDTHH:MM:SS+06:00 timestamp, returning None if invalid."""

    if not isinstance(value, str) or not _DHAKA_TS_RE.match(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_ymd_date(value: Any) -> date | None:
    """Parse a strict YYYY-MM-DD date string, returning None if invalid."""

    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_json_object(raw_body: bytes) -> dict[str, Any]:
    """Parse raw request bytes into a JSON object or raise 400 MALFORMED_JSON."""

    try:
        text = raw_body.decode("utf-8")
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ApiError(400, "MALFORMED_JSON") from exc

    if not isinstance(parsed, dict):
        raise ApiError(400, "MALFORMED_JSON")
    return parsed


def _require_fields(obj: dict[str, Any], fields: tuple[str, ...]) -> None:
    for field in fields:
        if field not in obj or obj[field] is None:
            raise ApiError(400, "MISSING_FIELD")


def _require_dict(obj: dict[str, Any], field: str) -> dict[str, Any]:
    _require_fields(obj, (field,))
    val = obj[field]
    if not isinstance(val, dict):
        raise ApiError(400, "INVALID_FIELD")
    return val


def validate_envelope(payload: dict[str, Any]) -> None:
    """Validate envelope presence, types, timestamps, and known event type."""

    _require_fields(payload, ("session_id", "seq", "type", "ts", "received_at"))

    if not _is_nonempty_str(payload["session_id"]):
        raise ApiError(400, "INVALID_FIELD")
    if not _is_strict_int(payload["seq"]) or payload["seq"] < 1:
        raise ApiError(400, "INVALID_FIELD")
    if not isinstance(payload["type"], str):
        raise ApiError(400, "INVALID_FIELD")
    if parse_dhaka_ts(payload["ts"]) is None:
        raise ApiError(400, "INVALID_FIELD")
    if parse_dhaka_ts(payload["received_at"]) is None:
        raise ApiError(400, "INVALID_FIELD")

    if payload["type"] not in EVENT_TYPES:
        raise ApiError(400, "UNKNOWN_TYPE")


def _validate_customer(payload: dict[str, Any]) -> None:
    cust = _require_dict(payload, "customer")
    _require_fields(
        cust,
        (
            "id",
            "segment",
            "age_band",
            "account_age_days",
            "last_active_days",
            "avg_monthly_out",
            "home_geo",
        ),
    )
    if not _is_nonempty_str(cust["id"]):
        raise ApiError(400, "INVALID_FIELD")
    if not isinstance(cust["segment"], str) or cust["segment"] not in SEGMENTS:
        raise ApiError(400, "INVALID_FIELD")
    if not isinstance(cust["age_band"], str) or cust["age_band"] not in AGE_BANDS:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_strict_int(cust["account_age_days"]) or cust["account_age_days"] < 0:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_strict_int(cust["last_active_days"]) or cust["last_active_days"] < 0:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_strict_int(cust["avg_monthly_out"]) or cust["avg_monthly_out"] < 0:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_nonempty_str(cust["home_geo"]):
        raise ApiError(400, "INVALID_FIELD")


def _validate_counterparty(payload: dict[str, Any]) -> None:
    cp = _require_dict(payload, "counterparty")
    _require_fields(cp, ("account_id", "bank", "name"))
    if "first_seen" not in cp:
        raise ApiError(400, "MISSING_FIELD")

    if not _is_nonempty_str(cp["account_id"]):
        raise ApiError(400, "INVALID_FIELD")
    if not _is_nonempty_str(cp["bank"]):
        raise ApiError(400, "INVALID_FIELD")
    if not isinstance(cp["name"], str):
        raise ApiError(400, "INVALID_FIELD")
    if cp["first_seen"] is not None and parse_ymd_date(cp["first_seen"]) is None:
        raise ApiError(400, "INVALID_FIELD")


def _validate_merchant(payload: dict[str, Any]) -> None:
    merchant = _require_dict(payload, "merchant")
    _require_fields(merchant, ("id", "category", "country"))
    if not _is_nonempty_str(merchant["id"]):
        raise ApiError(400, "INVALID_FIELD")
    if not _is_nonempty_str(merchant["category"]):
        raise ApiError(400, "INVALID_FIELD")
    if not _is_nonempty_str(merchant["country"]):
        raise ApiError(400, "INVALID_FIELD")


def _validate_beneficiary(payload: dict[str, Any]) -> None:
    benef = _require_dict(payload, "beneficiary")
    _require_fields(benef, ("account_id", "bank", "name"))
    if not _is_nonempty_str(benef["account_id"]):
        raise ApiError(400, "INVALID_FIELD")
    if not _is_nonempty_str(benef["bank"]):
        raise ApiError(400, "INVALID_FIELD")
    if not isinstance(benef["name"], str):
        raise ApiError(400, "INVALID_FIELD")


def _validate_ruleset(rules_obj: dict[str, Any]) -> None:
    _require_fields(rules_obj, ("version", "default", "rules"))
    if not _is_nonempty_str(rules_obj["version"]):
        raise ApiError(400, "INVALID_FIELD")

    default = _require_dict(rules_obj, "default")
    _require_fields(default, ("decision", "reason"))
    if not isinstance(default["decision"], str) or default["decision"] not in DECISIONS:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_nonempty_str(default["reason"]):
        raise ApiError(400, "INVALID_FIELD")

    rule_list = rules_obj["rules"]
    if not isinstance(rule_list, list):
        raise ApiError(400, "INVALID_FIELD")
    for item in rule_list:
        if not isinstance(item, dict):
            raise ApiError(400, "INVALID_FIELD")
        _require_fields(item, ("id", "priority", "enabled", "text"))
        if not _is_nonempty_str(item["id"]):
            raise ApiError(400, "INVALID_FIELD")
        if not _is_strict_int(item["priority"]):
            raise ApiError(400, "INVALID_FIELD")
        if not isinstance(item["enabled"], bool):
            raise ApiError(400, "INVALID_FIELD")
        if not isinstance(item["text"], str):
            raise ApiError(400, "INVALID_FIELD")


def _validate_config(payload: dict[str, Any]) -> None:
    cfg = _require_dict(payload, "config")
    _require_fields(
        cfg, ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts")
    )
    rules_obj = _require_dict(cfg, "rules")

    if parse_dhaka_ts(cfg["night_start"]) is None:
        raise ApiError(400, "INVALID_FIELD")
    if parse_dhaka_ts(cfg["night_end"]) is None:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_strict_int(cfg["hold_capacity_per_hour"]) or cfg["hold_capacity_per_hour"] < 0:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_strict_int(cfg["gap_timeout_ms"]) or cfg["gap_timeout_ms"] < 0:
        raise ApiError(400, "INVALID_FIELD")

    accounts = cfg["accounts"]
    if not isinstance(accounts, list):
        raise ApiError(400, "INVALID_FIELD")
    for acc in accounts:
        if not isinstance(acc, dict):
            raise ApiError(400, "INVALID_FIELD")
        _require_fields(acc, ("account_id", "customer_id", "balance"))
        if not _is_nonempty_str(acc["account_id"]):
            raise ApiError(400, "INVALID_FIELD")
        if not _is_nonempty_str(acc["customer_id"]):
            raise ApiError(400, "INVALID_FIELD")
        if not _is_strict_int(acc["balance"]) or acc["balance"] < 0:
            raise ApiError(400, "INVALID_FIELD")

    _validate_ruleset(rules_obj)


def _validate_positive_amount(payload: dict[str, Any]) -> None:
    if not _is_strict_int(payload["amount"]) or payload["amount"] <= 0:
        raise ApiError(400, "INVALID_FIELD")


def _validate_optional_memo(payload: dict[str, Any]) -> None:
    if "memo" in payload and payload["memo"] is not None and not isinstance(payload["memo"], str):
        raise ApiError(400, "INVALID_FIELD")


def validate_event_fields(payload: dict[str, Any]) -> None:
    """Validate event-type specific required fields, types, enums, and amounts."""

    event_type = payload["type"]

    if event_type == "SESSION_START":
        _validate_config(payload)
        return

    if event_type == "SESSION_END":
        return

    if event_type == "RULES_UPDATE":
        rules_obj = _require_dict(payload, "rules")
        _validate_ruleset(rules_obj)
        return

    if event_type == "ANALYST_VERDICT":
        _require_fields(payload, ("ref_seq", "verdict"))
        if not _is_strict_int(payload["ref_seq"]) or payload["ref_seq"] < 1:
            raise ApiError(400, "INVALID_FIELD")
        if not isinstance(payload["verdict"], str) or payload["verdict"] not in VERDICTS:
            raise ApiError(400, "INVALID_FIELD")
        return

    # All remaining event types have customer
    _validate_customer(payload)

    if event_type == "SIM_SWAP":
        return

    if event_type == "DEVICE_CHANGE":
        _require_fields(payload, ("old_device_id", "new_device_id"))
        if not _is_nonempty_str(payload["old_device_id"]) or not _is_nonempty_str(
            payload["new_device_id"]
        ):
            raise ApiError(400, "INVALID_FIELD")
        return

    if event_type == "LOGIN":
        _require_fields(payload, ("device_id", "geo", "success"))
        if not _is_nonempty_str(payload["device_id"]) or not _is_nonempty_str(payload["geo"]):
            raise ApiError(400, "INVALID_FIELD")
        if not isinstance(payload["success"], bool):
            raise ApiError(400, "INVALID_FIELD")
        return

    if event_type == "PASSWORD_RESET":
        _require_fields(payload, ("device_id", "method"))
        if not _is_nonempty_str(payload["device_id"]) or not _is_nonempty_str(payload["method"]):
            raise ApiError(400, "INVALID_FIELD")
        return

    if event_type == "BENEFICIARY_ADD":
        _validate_beneficiary(payload)
        return

    # All remaining event types are money events (account_id + amount)
    _require_fields(payload, ("account_id", "amount"))
    if not _is_nonempty_str(payload["account_id"]):
        raise ApiError(400, "INVALID_FIELD")

    if event_type == "SALARY_CREDIT":
        _require_fields(payload, ("source",))
        if not _is_nonempty_str(payload["source"]):
            raise ApiError(400, "INVALID_FIELD")
        _validate_positive_amount(payload)
        return

    if event_type == "REMITTANCE_IN":
        _require_fields(payload, ("source_country",))
        if not _is_nonempty_str(payload["source_country"]):
            raise ApiError(400, "INVALID_FIELD")
        _validate_positive_amount(payload)
        return

    if event_type == "TRANSFER":
        _require_fields(payload, ("rail", "device_id", "geo"))
        _validate_counterparty(payload)
        if not isinstance(payload["rail"], str) or payload["rail"] not in RAILS:
            raise ApiError(400, "INVALID_FIELD")
        if not _is_nonempty_str(payload["device_id"]) or not _is_nonempty_str(payload["geo"]):
            raise ApiError(400, "INVALID_FIELD")
        _validate_optional_memo(payload)
        _validate_positive_amount(payload)
        return

    if event_type == "MFS_CASHOUT":
        _require_fields(payload, ("agent_id", "geo"))
        if not _is_nonempty_str(payload["agent_id"]) or not _is_nonempty_str(payload["geo"]):
            raise ApiError(400, "INVALID_FIELD")
        _validate_optional_memo(payload)
        _validate_positive_amount(payload)
        return

    if event_type == "CARD_TXN":
        _require_fields(payload, ("card_id", "entry_mode"))
        _validate_merchant(payload)
        if not _is_nonempty_str(payload["card_id"]):
            raise ApiError(400, "INVALID_FIELD")
        if not isinstance(payload["entry_mode"], str) or payload["entry_mode"] not in ENTRY_MODES:
            raise ApiError(400, "INVALID_FIELD")
        _validate_positive_amount(payload)
        return

    if event_type == "BILL_PAY":
        _require_fields(payload, ("biller_category",))
        if not _is_nonempty_str(payload["biller_category"]):
            raise ApiError(400, "INVALID_FIELD")
        _validate_positive_amount(payload)
        return


def validate_accounts(payload: dict[str, Any], account_ids: set[str] | frozenset[str]) -> None:
    """Validate money event account membership in config.accounts."""

    event_type = payload["type"]
    if event_type not in MONEY_TYPES:
        return

    if payload["account_id"] not in account_ids:
        raise ApiError(400, "UNKNOWN_ACCOUNT")

    if (
        event_type == "TRANSFER"
        and payload["rail"] == "INTERNAL"
        and payload["counterparty"]["account_id"] not in account_ids
    ):
        raise ApiError(400, "UNKNOWN_ACCOUNT")
