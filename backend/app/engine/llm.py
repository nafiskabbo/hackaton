from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx2

from app.core.settings import Settings
from app.engine.features import ALL_KNOWN_KEYWORDS, BUILTIN_FACT_KEYWORDS, FEATURE_SPECS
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
_RATE_LIMITS: dict[tuple[str, str], float] = {}

_COMPACT_KEYWORD_TABLE: str = "\n".join(
    [
        "Event fields: "
        + ", ".join(sorted(k for k in ALL_KNOWN_KEYWORDS if k.startswith("event."))),
        "Built-in facts: " + ", ".join(sorted(BUILTIN_FACT_KEYWORDS)),
        "Features: " + ", ".join(sorted(FEATURE_SPECS.keys())),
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


def validate_llm_ruleset_response(
    raw_content: str, ruleset: dict[str, Any]
) -> list[CompiledRule]:
    """Parse and strictly validate LLM JSON output against the input ruleset."""

    try:
        parsed = json.loads(raw_content)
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


async def compile_ruleset_with_fallback(
    ruleset: dict[str, Any],
    settings: Settings,
    cache: dict[str, list[CompiledRule] | None] | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    rate_limit_state: dict[tuple[str, str], float] | None = None,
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

    if not settings.llm_base_url or not settings.llm_models:
        logger.warning(
            "ruleset_compile_failed version=%s compiler=none reason=llm_unconfigured",
            ruleset.get("version"),
        )
        _cache_put(active_cache, key, None)
        return None

    api_keys = settings.resolved_llm_api_keys or ("",)
    now = time.monotonic()
    active_pairs = [
        (model_name, key_idx, api_key)
        for model_name in settings.llm_models
        for key_idx, api_key in enumerate(api_keys, start=1)
        if active_rate_limits.get((model_name, api_key), 0.0) <= now
    ]
    if not active_pairs:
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
    url = f"{settings.llm_base_url}/chat/completions"

    deadline = t0 + settings.llm_timeout_seconds
    total_pairs = len(active_pairs)
    saw_transient_failure = False

    async with httpx2.AsyncClient(transport=transport) as client:
        for idx, (model_name, key_idx, api_key) in enumerate(active_pairs):
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            for attempt in range(2):
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    saw_transient_failure = True
                    break
                # Reserve part of the budget if another fallback pair remains after this one.
                if idx < total_pairs - 1:
                    attempt_timeout = min(
                        remaining, max(0.5, settings.llm_timeout_seconds * 0.6)
                    )
                else:
                    attempt_timeout = remaining

                body = {
                    "model": model_name,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_json},
                    ],
                }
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
                        active_rate_limits[(model_name, api_key)] = (
                            time.monotonic() + _retry_after_seconds(exc.response)
                        )
                    logger.warning(
                        "ruleset_compile_attempt_failed version=%s model=%s key=%d attempt=%d "
                        "status=%s latency_ms=%.2f err=%s",
                        ruleset.get("version"),
                        model_name,
                        key_idx,
                        attempt + 1,
                        status_code if status_code is not None else "-",
                        attempt_ms,
                        type(exc).__name__,
                    )
                    # Never retry on rate limit (429): fall back immediately to next key/model.
                    if is_5xx and attempt == 0 and (deadline - time.monotonic()) > 0.2:
                        continue
                    break

                total_ms = round((time.monotonic() - t0) * 1000, 2)
                logger.info(
                    "ruleset_compiled version=%s compiler=llm model=%s key=%d "
                    "latency_ms=%.2f rules=%d",
                    ruleset.get("version"),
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
