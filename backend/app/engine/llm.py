from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx2

from app.core.settings import Settings
from app.engine.features import ALL_KNOWN_KEYWORDS
from app.engine.rules import (
    CompilationError,
    CompiledRule,
    compile_ruleset_deterministic,
    ruleset_cache_key,
    validate_compiled_rule_dict,
)

logger = logging.getLogger("nightwatch.compiler")

_MAX_CACHE_ENTRIES = 2048
_RATE_LIMIT_COOLDOWN_SECONDS = 60.0
_RULESET_CACHE: dict[str, list[CompiledRule] | None] = {}
_RATE_LIMITS: dict[tuple[str, str, str], float] = {}

_COMPACT_KEYWORD_TABLE: str = "\n".join(
    [
        "Event fields: "
        + ", ".join(sorted(k for k in ALL_KNOWN_KEYWORDS if k.startswith("event."))),
        "Built-in facts (money-out unless noted):",
        "- account.balance: available balance of account_id before this event (int)",
        "- txn.hour: Dhaka clock hour 0..23 (int)",
        "- txn.geo_is_home: geo == customer.home_geo when geo present (bool)",
        "- txn.amount_pct_of_monthly_avg: floor(amount*100/max(1,avg_monthly_out)) (int)",
        "- counterparty.is_new: TRANSFER only, first_seen is null (bool)",
        "- counterparty.first_seen_days: TRANSFER only, Dhaka days since first_seen (int)",
        "- counterparty.confirmed_fraud: TRANSFER only, payee marked FRAUD by analyst (bool)",
        "- counterparty.mins_since_beneficiary_add: TRANSFER only, mins since BENEFICIARY_ADD "
        "for same customer+payee (int)",
        "Features (windows inclusive [t-W, t]; 'inc' means current event also counts):",
        "- f.agents_90m: distinct agent_id on MFS_CASHOUT of same account_id in 90m (inc)",
        "- f.bills_20m: count BILL_PAY of same account_id in 20m",
        "- f.card_30m, f.card_cnt_5m, f.card_count_10m, f.card_txn_15m: "
        "count CARD_TXN of same card_id in 30/5/10/15m",
        "- f.card_max_120m: max CARD_TXN amount of same card_id in 120m (inc); "
        "f.card_max_30m: 30m (not inc)",
        "- f.cash_count_60m: count MFS_CASHOUT of same customer.id in 60m; "
        "f.cashouts_10m: same account_id in 10m",
        "- f.cash_max_45m: max MFS_CASHOUT amount of same account_id in 45m",
        "- f.cp_senders_30m: distinct account_id on TRANSFER to same "
        "counterparty.account_id in 30m (inc)",
        "- f.senders_15m: 15m (inc); f.senders_to_cp_60m: 60m (inc); "
        "f.payers_60m: 60m (not inc)",
        "- f.cust_amt_60m: sum amount on TRANSFER/LOGIN of same customer.id in 60m",
        "- f.dev_big_60m: count TRANSFER/MFS_CASHOUT of same device_id with "
        "amount>=10000 in 60m",
        "- f.dev_fail_30m: count failed LOGIN of same device_id in 30m",
        "- f.dev_people_60m: distinct customer.id on LOGIN/TRANSFER of same device_id in 60m",
        "- f.devices_60m: distinct device_id on LOGIN of same customer.id in 60m",
        "- f.failed_25m, f.failed_logins_{20,30,45,60}m: "
        "count failed LOGIN of same customer.id in 25/20/30/45/60m",
        "- f.last_memo: latest TRANSFER memo of same account_id; "
        "f.last_out_memo: latest TRANSFER/MFS_CASHOUT memo",
        "- f.last_reset_method: latest PASSWORD_RESET method of same customer.id",
        "- f.new_device: latest DEVICE_CHANGE new_device_id of same customer.id",
        "- f.mins_since_device_change, f.mins_since_fail, f.mins_since_login, "
        "f.mins_since_reset, f.mins_since_sim_swap: whole mins for same customer.id",
        "- f.mins_since_out: whole mins since latest outgoing "
        "(TRANSFER,MFS_CASHOUT,CARD_TXN,BILL_PAY) of same account_id",
        "- f.out_cnt_60m, f.out_count_{10,15,20,25,30}m: "
        "count outgoing of same account_id in 60/10/15/20/25/30m",
        "- f.out_new_sum_90m: sum TRANSFER amount of same account_id where "
        "counterparty.first_seen is null in 90m",
        "- f.out_sum_30m_inc: sum outgoing amount of same account_id in 30m (inc); "
        "f.out_sum_{15,30,60,90}m: not inc",
        "- f.small_card_10m: count CARD_TXN of same card_id with amount<=100 in 10m",
        "- f.tr_max_60m: max TRANSFER amount of same account_id in 60m",
        "Operators: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing",
        "Decisions: APPROVE, HOLD, DECLINE",
        "Reasons: ACCOUNT_TAKEOVER, MULE_ACTIVITY, SOCIAL_ENGINEERING_SCAM, "
        "CARD_TESTING, DORMANT_REACTIVATION, NONE",
    ]
)

_SYSTEM_PROMPT = (
    "You compile Night Watch English fraud rules into exact JSON.\n"
    'Output ONLY a JSON object: {"rules": [ ...compiled rules... ]}.\n'
    "Each compiled rule must have:\n"
    '- "id": exact rule id\n'
    '- "when": condition node, one of:\n'
    '  {"fact": "<keyword>", "op": "<op>", "value": <val>}\n'
    '  {"all": [<cond>, ...]}\n'
    '  {"any": [<cond>, ...]}\n'
    '  {"not": <cond>}\n'
    '- "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "<REASON>", "freeze": <bool>}\n'
    '- "stop": <bool>\n'
    "Rules:\n"
    "- freeze may be true ONLY when decision is DECLINE.\n"
    "- Use ONLY keywords from the keyword table. If a rule mentions a concept not in the "
    'table (e.g., risk score or unsupported window), use "unknown.<snake_name>".\n'
    "- Preserve exact string case/spacing/Unicode in values.\n"
    "- Never invent event.*, f.*, account.*, txn.*, or counterparty.* names.\n\n"
    f"{_COMPACT_KEYWORD_TABLE}"
)


def _cache_get(
    cache: dict[str, list[CompiledRule] | None],
    key: str,
) -> tuple[bool, list[CompiledRule] | None]:
    if key not in cache:
        return False, None
    value = cache.pop(key)
    cache[key] = value
    return True, value


def _cache_put(
    cache: dict[str, list[CompiledRule] | None],
    key: str,
    value: list[CompiledRule] | None,
) -> None:
    cache.pop(key, None)
    if len(cache) >= _MAX_CACHE_ENTRIES:
        oldest_key = next(iter(cache))
        del cache[oldest_key]
    cache[key] = value


def _check_no_invented_keywords(cond: dict[str, Any]) -> None:
    if "all" in cond:
        for child in cond["all"]:
            _check_no_invented_keywords(child)
        return
    if "any" in cond:
        for child in cond["any"]:
            _check_no_invented_keywords(child)
        return
    if "not" in cond:
        _check_no_invented_keywords(cond["not"])
        return

    fact: str = cond["fact"]
    if fact in ALL_KNOWN_KEYWORDS:
        return
    if fact.startswith("unknown.") and len(fact) > 8:
        return
    raise CompilationError(f"Invented or unknown-prefix keyword: {fact}")


def _strip_json_fences(raw_content: str) -> str:
    text = raw_content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def validate_llm_ruleset_response(
    raw_content: str, ruleset: dict[str, Any]
) -> list[CompiledRule]:
    """Parse and strictly validate LLM JSON output against the input ruleset."""

    try:
        parsed = json.loads(_strip_json_fences(raw_content))
    except json.JSONDecodeError as exc:
        raise CompilationError("LLM returned invalid JSON") from exc

    if not isinstance(parsed, dict) or not isinstance(parsed.get("rules"), list):
        raise CompilationError("LLM response missing rules list")

    input_rules: list[dict[str, Any]] = ruleset["rules"]
    out_rules: list[Any] = parsed["rules"]

    if len(out_rules) != len(input_rules):
        raise CompilationError("LLM rule count mismatch")

    by_id: dict[str, dict[str, Any]] = {}
    for item in out_rules:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise CompilationError("Invalid LLM rule object")
        rid = item["id"]
        if rid in by_id:
            raise CompilationError(f"Duplicate LLM rule id: {rid}")
        by_id[rid] = item

    compiled: list[CompiledRule] = []
    for src in input_rules:
        rid = src["id"]
        if rid not in by_id:
            raise CompilationError(f"Missing LLM rule id: {rid}")
        rule_obj = validate_compiled_rule_dict(
            by_id[rid],
            expected_id=rid,
            priority=src["priority"],
            enabled=src["enabled"],
        )
        _check_no_invented_keywords(rule_obj.when)
        compiled.append(rule_obj)

    return compiled


def _retry_after_seconds(resp: httpx2.Response) -> float:
    raw = resp.headers.get("retry-after")
    if raw is not None:
        try:
            return max(5.0, min(300.0, float(raw)))
        except ValueError:
            pass
    return _RATE_LIMIT_COOLDOWN_SECONDS


def _build_provider_targets(settings: Settings) -> list[tuple[str, str, str, int, str]]:
    """Build ordered (provider, base_url, model, key_idx, api_key) fallback targets."""

    targets: list[tuple[str, str, str, int, str]] = []
    if settings.llm_base_url and settings.llm_models:
        api_keys = settings.resolved_llm_api_keys or ("",)
        for model_name in settings.llm_models:
            for key_idx, api_key in enumerate(api_keys, start=1):
                targets.append(("google", settings.llm_base_url, model_name, key_idx, api_key))

    if settings.openrouter_base_url and settings.openrouter_models and settings.openrouter_api_keys:
        for model_name in settings.openrouter_models:
            for key_idx, api_key in enumerate(settings.openrouter_api_keys, start=1):
                targets.append(
                    ("openrouter", settings.openrouter_base_url, model_name, key_idx, api_key)
                )
    return targets


async def compile_ruleset_with_fallback(
    ruleset: dict[str, Any],
    settings: Settings,
    cache: dict[str, list[CompiledRule] | None] | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    rate_limit_state: dict[Any, float] | None = None,
) -> list[CompiledRule] | None:
    """Compile a ruleset using deterministic parser first, then ordered LLM fallback."""

    active_cache = cache if cache is not None else _RULESET_CACHE
    active_rate_limits = rate_limit_state if rate_limit_state is not None else _RATE_LIMITS
    key = ruleset_cache_key(ruleset)
    hit, cached = _cache_get(active_cache, key)
    if hit:
        return cached

    t0 = time.monotonic()
    det = compile_ruleset_deterministic(ruleset)
    if det is not None:
        latency_ms = round((time.monotonic() - t0) * 1000, 2)
        logger.info(
            "ruleset_compiled version=%s compiler=deterministic latency_ms=%.2f rules=%d",
            ruleset.get("version"),
            latency_ms,
            len(det),
        )
        _cache_put(active_cache, key, det)
        return det

    all_targets = _build_provider_targets(settings)
    if not all_targets:
        logger.warning(
            "ruleset_compile_failed version=%s compiler=none reason=llm_unconfigured",
            ruleset.get("version"),
        )
        _cache_put(active_cache, key, None)
        return None

    now = time.monotonic()
    active_targets = [
        t
        for t in all_targets
        if active_rate_limits.get((t[1], t[2], t[4]), 0.0) <= now
    ]
    if not active_targets:
        logger.warning(
            "ruleset_compile_failed version=%s compiler=llm reason=rate_limited_cooldown",
            ruleset.get("version"),
        )
        return None

    user_payload = {
        "version": ruleset.get("version"),
        "default": ruleset.get("default"),
        "rules": [
            {
                "id": r["id"],
                "priority": r["priority"],
                "enabled": r["enabled"],
                "text": r["text"],
            }
            for r in ruleset["rules"]
        ],
    }
    user_json = json.dumps(user_payload, ensure_ascii=False)

    deadline = t0 + settings.llm_timeout_seconds
    total_targets = len(active_targets)
    saw_transient_failure = False

    async with httpx2.AsyncClient(transport=transport) as client:
        for idx, (provider, base_url, model_name, key_idx, api_key) in enumerate(active_targets):
            url = f"{base_url}/chat/completions"
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            use_response_format = True
            for attempt in range(2):
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    saw_transient_failure = True
                    break
                # Cap primary Google attempts when fallback targets remain so OpenRouter
                # keeps enough budget; give OpenRouter targets the full remaining window.
                if provider == "google" and idx < total_targets - 1:
                    attempt_timeout = min(
                        remaining, max(0.5, settings.llm_timeout_seconds * 0.5)
                    )
                else:
                    attempt_timeout = remaining

                body: dict[str, Any] = {
                    "model": model_name,
                    "temperature": 0,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_json},
                    ],
                }
                if use_response_format:
                    body["response_format"] = {"type": "json_object"}
                attempt_t0 = time.monotonic()
                try:
                    resp = await client.post(
                        url, headers=headers, json=body, timeout=attempt_timeout
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    content = data["choices"][0]["message"]["content"]
                    compiled = validate_llm_ruleset_response(content, ruleset)
                except (
                    httpx2.HTTPError,
                    KeyError,
                    IndexError,
                    TypeError,
                    ValueError,
                    CompilationError,
                ) as exc:
                    attempt_ms = round((time.monotonic() - attempt_t0) * 1000, 2)
                    status_code = (
                        exc.response.status_code
                        if isinstance(exc, httpx2.HTTPStatusError)
                        else None
                    )
                    is_429 = status_code == 429
                    is_5xx = status_code is not None and 500 <= status_code < 600
                    is_transient = is_429 or is_5xx or isinstance(
                        exc, (httpx2.TimeoutException, httpx2.TransportError)
                    )
                    if is_transient:
                        saw_transient_failure = True
                    if is_429 and isinstance(exc, httpx2.HTTPStatusError):
                        active_rate_limits[(base_url, model_name, api_key)] = (
                            time.monotonic() + _retry_after_seconds(exc.response)
                        )
                    logger.warning(
                        "ruleset_compile_attempt_failed version=%s provider=%s model=%s key=%d "
                        "attempt=%d status=%s latency_ms=%.2f err=%s",
                        ruleset.get("version"),
                        provider,
                        model_name,
                        key_idx,
                        attempt + 1,
                        status_code if status_code is not None else "-",
                        attempt_ms,
                        type(exc).__name__,
                    )
                    # If provider rejects response_format with 400, retry once without it.
                    if (
                        status_code == 400
                        and use_response_format
                        and attempt == 0
                        and (deadline - time.monotonic()) > 0.2
                    ):
                        use_response_format = False
                        continue
                    # Never retry on rate limit (429): fall back immediately to next target.
                    if is_5xx and attempt == 0 and (deadline - time.monotonic()) > 0.2:
                        continue
                    break

                total_ms = round((time.monotonic() - t0) * 1000, 2)
                logger.info(
                    "ruleset_compiled version=%s compiler=llm provider=%s model=%s key=%d "
                    "latency_ms=%.2f rules=%d",
                    ruleset.get("version"),
                    provider,
                    model_name,
                    key_idx,
                    total_ms,
                    len(compiled),
                )
                _cache_put(active_cache, key, compiled)
                return compiled

            if (deadline - time.monotonic()) <= 0.05:
                break

    total_ms = round((time.monotonic() - t0) * 1000, 2)
    logger.warning(
        "ruleset_compile_failed version=%s compiler=llm latency_ms=%.2f reason=all_models_failed",
        ruleset.get("version"),
        total_ms,
    )
    if not saw_transient_failure:
        _cache_put(active_cache, key, None)
    return None
