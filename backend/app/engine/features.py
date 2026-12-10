from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.state.session import Session
from app.validation import parse_dhaka_ts, parse_ymd_date

OUTGOING_TYPES: frozenset[str] = frozenset(
    {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
)

EVENT_FIELD_KEYWORDS: frozenset[str] = frozenset(
    {
        "event.type",
        "event.amount",
        "event.account_id",
        "event.customer.id",
        "event.customer.segment",
        "event.customer.age_band",
        "event.customer.account_age_days",
        "event.customer.last_active_days",
        "event.customer.avg_monthly_out",
        "event.customer.home_geo",
        "event.geo",
        "event.device_id",
        "event.rail",
        "event.memo",
        "event.counterparty.account_id",
        "event.counterparty.bank",
        "event.counterparty.name",
        "event.counterparty.first_seen",
        "event.agent_id",
        "event.card_id",
        "event.merchant.id",
        "event.merchant.category",
        "event.merchant.country",
        "event.entry_mode",
        "event.biller_category",
        "event.source",
        "event.source_country",
        "event.success",
        "event.old_device_id",
        "event.new_device_id",
        "event.method",
        "event.beneficiary.account_id",
        "event.beneficiary.bank",
        "event.beneficiary.name",
        "event.ref_seq",
        "event.verdict",
    }
)

BUILTIN_FACT_KEYWORDS: frozenset[str] = frozenset(
    {
        "account.balance",
        "txn.hour",
        "txn.geo_is_home",
        "txn.amount_pct_of_monthly_avg",
        "counterparty.is_new",
        "counterparty.first_seen_days",
        "counterparty.confirmed_fraud",
        "counterparty.mins_since_beneficiary_add",
    }
)


def get_dotted_field(event: dict[str, Any], path: str) -> Any:
    """Resolve an event.<path> dotted lookup; return None if absent or null."""

    cur: Any = event
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _whole_minutes_between(earlier: datetime, later: datetime) -> int:
    delta = later - earlier
    total_seconds = delta.days * 86400 + delta.seconds
    return total_seconds // 60


def _seconds_between(earlier: datetime, later: datetime) -> int:
    delta = later - earlier
    return delta.days * 86400 + delta.seconds


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    name: str
    event_types: frozenset[str]
    key_path: str
    agg: str  # count | distinct_count | sum | max | latest | mins_since
    window_minutes: int | None = None
    include_current: bool = False
    target_path: str | None = None
    event_filter: Callable[[dict[str, Any]], bool] | None = None
    empty_value: int | None = 0


def _is_failed_login(ev: dict[str, Any]) -> bool:
    return ev.get("success") is False


def _is_success_login(ev: dict[str, Any]) -> bool:
    return ev.get("success") is True


def _amount_at_least_10000(ev: dict[str, Any]) -> bool:
    amt = ev.get("amount")
    return _is_strict_int(amt) and amt >= 10000


def _amount_at_most_100(ev: dict[str, Any]) -> bool:
    amt = ev.get("amount")
    return _is_strict_int(amt) and amt <= 100


def _cp_first_seen_is_null(ev: dict[str, Any]) -> bool:
    return get_dotted_field(ev, "counterparty.first_seen") is None


def _build_feature_specs() -> dict[str, FeatureSpec]:
    specs: list[FeatureSpec] = [
        FeatureSpec(
            name="f.agents_90m",
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path="account_id",
            agg="distinct_count",
            window_minutes=90,
            include_current=True,
            target_path="agent_id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.bills_20m",
            event_types=frozenset({"BILL_PAY"}),
            key_path="account_id",
            agg="count",
            window_minutes=20,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.card_30m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="count",
            window_minutes=30,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.card_cnt_5m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="count",
            window_minutes=5,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.card_count_10m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="count",
            window_minutes=10,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.card_max_120m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="max",
            window_minutes=120,
            include_current=True,
            target_path="amount",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.card_max_30m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="max",
            window_minutes=30,
            target_path="amount",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.card_txn_15m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="count",
            window_minutes=15,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.cash_count_60m",
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path="customer.id",
            agg="count",
            window_minutes=60,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.cash_max_45m",
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path="account_id",
            agg="max",
            window_minutes=45,
            target_path="amount",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.cashouts_10m",
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path="account_id",
            agg="count",
            window_minutes=10,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.cp_senders_30m",
            event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id",
            agg="distinct_count",
            window_minutes=30,
            include_current=True,
            target_path="account_id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.cust_amt_60m",
            event_types=frozenset({"TRANSFER", "LOGIN"}),
            key_path="customer.id",
            agg="sum",
            window_minutes=60,
            target_path="amount",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.dev_big_60m",
            event_types=frozenset({"TRANSFER", "MFS_CASHOUT"}),
            key_path="device_id",
            agg="count",
            window_minutes=60,
            event_filter=_amount_at_least_10000,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.dev_fail_30m",
            event_types=frozenset({"LOGIN"}),
            key_path="device_id",
            agg="count",
            window_minutes=30,
            event_filter=_is_failed_login,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.dev_people_60m",
            event_types=frozenset({"LOGIN", "TRANSFER"}),
            key_path="device_id",
            agg="distinct_count",
            window_minutes=60,
            target_path="customer.id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.devices_60m",
            event_types=frozenset({"LOGIN"}),
            key_path="customer.id",
            agg="distinct_count",
            window_minutes=60,
            target_path="device_id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.failed_25m",
            event_types=frozenset({"LOGIN"}),
            key_path="customer.id",
            agg="count",
            window_minutes=25,
            event_filter=_is_failed_login,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.last_memo",
            event_types=frozenset({"TRANSFER"}),
            key_path="account_id",
            agg="latest",
            target_path="memo",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.last_out_memo",
            event_types=frozenset({"TRANSFER", "MFS_CASHOUT"}),
            key_path="account_id",
            agg="latest",
            target_path="memo",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.last_reset_method",
            event_types=frozenset({"PASSWORD_RESET"}),
            key_path="customer.id",
            agg="latest",
            target_path="method",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.mins_since_device_change",
            event_types=frozenset({"DEVICE_CHANGE"}),
            key_path="customer.id",
            agg="mins_since",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.mins_since_fail",
            event_types=frozenset({"LOGIN"}),
            key_path="customer.id",
            agg="mins_since",
            event_filter=_is_failed_login,
            empty_value=None,
        ),
        FeatureSpec(
            name="f.mins_since_login",
            event_types=frozenset({"LOGIN"}),
            key_path="customer.id",
            agg="mins_since",
            event_filter=_is_success_login,
            empty_value=None,
        ),
        FeatureSpec(
            name="f.mins_since_out",
            event_types=OUTGOING_TYPES,
            key_path="account_id",
            agg="mins_since",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.mins_since_reset",
            event_types=frozenset({"PASSWORD_RESET"}),
            key_path="customer.id",
            agg="mins_since",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.mins_since_sim_swap",
            event_types=frozenset({"SIM_SWAP"}),
            key_path="customer.id",
            agg="mins_since",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.new_device",
            event_types=frozenset({"DEVICE_CHANGE"}),
            key_path="customer.id",
            agg="latest",
            target_path="new_device_id",
            empty_value=None,
        ),
        FeatureSpec(
            name="f.out_cnt_60m",
            event_types=OUTGOING_TYPES,
            key_path="account_id",
            agg="count",
            window_minutes=60,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.out_new_sum_90m",
            event_types=frozenset({"TRANSFER"}),
            key_path="account_id",
            agg="sum",
            window_minutes=90,
            target_path="amount",
            event_filter=_cp_first_seen_is_null,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.out_sum_30m_inc",
            event_types=OUTGOING_TYPES,
            key_path="account_id",
            agg="sum",
            window_minutes=30,
            include_current=True,
            target_path="amount",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.payers_60m",
            event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id",
            agg="distinct_count",
            window_minutes=60,
            target_path="account_id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.senders_15m",
            event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id",
            agg="distinct_count",
            window_minutes=15,
            include_current=True,
            target_path="account_id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.senders_to_cp_60m",
            event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id",
            agg="distinct_count",
            window_minutes=60,
            include_current=True,
            target_path="account_id",
            empty_value=0,
        ),
        FeatureSpec(
            name="f.small_card_10m",
            event_types=frozenset({"CARD_TXN"}),
            key_path="card_id",
            agg="count",
            window_minutes=10,
            event_filter=_amount_at_most_100,
            empty_value=0,
        ),
        FeatureSpec(
            name="f.tr_max_60m",
            event_types=frozenset({"TRANSFER"}),
            key_path="account_id",
            agg="max",
            window_minutes=60,
            target_path="amount",
            empty_value=None,
        ),
    ]

    for n in (20, 30, 45, 60):
        specs.append(
            FeatureSpec(
                name=f"f.failed_logins_{n}m",
                event_types=frozenset({"LOGIN"}),
                key_path="customer.id",
                agg="count",
                window_minutes=n,
                event_filter=_is_failed_login,
                empty_value=0,
            )
        )

    for n in (10, 15, 20, 25, 30):
        specs.append(
            FeatureSpec(
                name=f"f.out_count_{n}m",
                event_types=OUTGOING_TYPES,
                key_path="account_id",
                agg="count",
                window_minutes=n,
                empty_value=0,
            )
        )

    for n in (15, 30, 60, 90):
        specs.append(
            FeatureSpec(
                name=f"f.out_sum_{n}m",
                event_types=OUTGOING_TYPES,
                key_path="account_id",
                agg="sum",
                window_minutes=n,
                target_path="amount",
                empty_value=0,
            )
        )

    return {s.name: s for s in specs}


FEATURE_SPECS: dict[str, FeatureSpec] = _build_feature_specs()
FEATURE_KEYWORDS: frozenset[str] = frozenset(FEATURE_SPECS.keys())
ALL_KNOWN_KEYWORDS: frozenset[str] = EVENT_FIELD_KEYWORDS | BUILTIN_FACT_KEYWORDS | FEATURE_KEYWORDS


def compute_builtin_fact(
    name: str, session: Session, event: dict[str, Any], ts_dt: datetime
) -> Any:
    """Compute one built-in fact for a money-out event reaching the rule engine."""

    event_type = event["type"]

    if name == "account.balance":
        return session.accounts[event["account_id"]].available

    if name == "txn.hour":
        return ts_dt.hour

    if name == "txn.geo_is_home":
        geo = event.get("geo")
        if geo is None:
            return None
        return geo == event["customer"]["home_geo"]

    if name == "txn.amount_pct_of_monthly_avg":
        avg = event["customer"]["avg_monthly_out"]
        return (event["amount"] * 100) // max(1, avg)

    if name == "counterparty.is_new":
        if event_type != "TRANSFER":
            return None
        return event["counterparty"]["first_seen"] is None

    if name == "counterparty.first_seen_days":
        if event_type != "TRANSFER":
            return None
        first_seen = event["counterparty"]["first_seen"]
        if first_seen is None:
            return None
        first_date = parse_ymd_date(first_seen)
        if first_date is None:
            return None
        return (ts_dt.date() - first_date).days

    if name == "counterparty.confirmed_fraud":
        if event_type != "TRANSFER":
            return None
        return event["counterparty"]["account_id"] in session.confirmed_fraud

    if name == "counterparty.mins_since_beneficiary_add":
        if event_type != "TRANSFER":
            return None
        cust_id = event["customer"]["id"]
        cp_acc = event["counterparty"]["account_id"]
        for past in reversed(session.history):
            if (
                past["type"] == "BENEFICIARY_ADD"
                and get_dotted_field(past, "customer.id") == cust_id
                and get_dotted_field(past, "beneficiary.account_id") == cp_acc
            ):
                past_ts = parse_dhaka_ts(past["ts"])
                if past_ts is not None:
                    return _whole_minutes_between(past_ts, ts_dt)
        return None

    return None


def compute_feature(
    spec: FeatureSpec, session: Session, event: dict[str, Any], ts_dt: datetime
) -> Any:
    """Compute one f.<name> feature from session history and current event."""

    key_val = get_dotted_field(event, spec.key_path)
    if key_val is None:
        return None

    if spec.agg in ("latest", "mins_since"):
        for past in reversed(session.history):
            if past["type"] not in spec.event_types:
                continue
            past_key = get_dotted_field(past, spec.key_path)
            if past_key is None or type(past_key) is not type(key_val) or past_key != key_val:
                continue
            if spec.event_filter is not None and not spec.event_filter(past):
                continue
            if spec.agg == "latest":
                assert spec.target_path is not None
                return get_dotted_field(past, spec.target_path)
            past_ts = parse_dhaka_ts(past["ts"])
            if past_ts is None:
                return None
            return _whole_minutes_between(past_ts, ts_dt)
        return None

    assert spec.window_minutes is not None
    window_sec = spec.window_minutes * 60

    candidates: list[dict[str, Any]] = []
    for past in reversed(session.history):
        past_ts = parse_dhaka_ts(past["ts"])
        if past_ts is None:
            continue
        delta_sec = _seconds_between(past_ts, ts_dt)
        if delta_sec > window_sec:
            break
        if delta_sec < 0:
            continue
        if past["type"] not in spec.event_types:
            continue
        past_key = get_dotted_field(past, spec.key_path)
        if past_key is None or type(past_key) is not type(key_val) or past_key != key_val:
            continue
        if spec.event_filter is not None and not spec.event_filter(past):
            continue
        candidates.append(past)

    if spec.include_current and event["type"] in spec.event_types:
        cur_key = get_dotted_field(event, spec.key_path)
        if (
            cur_key is not None
            and type(cur_key) is type(key_val)
            and cur_key == key_val
            and (spec.event_filter is None or spec.event_filter(event))
        ):
            candidates.append(event)

    if spec.agg == "count":
        return len(candidates)

    if spec.agg == "distinct_count":
        assert spec.target_path is not None
        distinct: set[tuple[type[Any], Any]] = set()
        for ev in candidates:
            val = get_dotted_field(ev, spec.target_path)
            if val is not None:
                distinct.add((type(val), val))
        return len(distinct)

    if spec.agg == "sum":
        assert spec.target_path is not None
        total = 0
        for ev in candidates:
            val = get_dotted_field(ev, spec.target_path)
            if _is_strict_int(val):
                total += val
        return total

    if spec.agg == "max":
        assert spec.target_path is not None
        best: int | None = None
        for ev in candidates:
            val = get_dotted_field(ev, spec.target_path)
            if _is_strict_int(val) and (best is None or val > best):
                best = val
        return best

    return spec.empty_value


def compute_facts_for_rules(
    fact_names: list[str],
    session: Session,
    event: dict[str, Any],
    ts_dt: datetime,
) -> dict[str, Any]:
    """Compute every built-in fact and feature read by enabled rules in stable order."""

    result: dict[str, Any] = {}
    for name in fact_names:
        if name in result:
            continue
        if name in BUILTIN_FACT_KEYWORDS:
            result[name] = compute_builtin_fact(name, session, event, ts_dt)
        elif name in FEATURE_SPECS:
            result[name] = compute_feature(FEATURE_SPECS[name], session, event, ts_dt)
    return result
