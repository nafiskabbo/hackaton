from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from app.engine.features import (
    ALL_KNOWN_KEYWORDS,
    BUILTIN_FACT_KEYWORDS,
    FEATURE_KEYWORDS,
    get_dotted_field,
)
from app.models.events import (
    AGE_BANDS,
    DECISIONS,
    ENTRY_MODES,
    RAILS,
    REASON_CODES,
    SEGMENTS,
    VERDICTS,
)

VALID_OPS: frozenset[str] = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)
NUMERIC_OPS: frozenset[str] = frozenset({"gt", "gte", "lt", "lte"})
LIST_OPS: frozenset[str] = frozenset({"in", "not_in", "contains_any"})

_COMPILER_CACHE_VERSION = "v1"
_MAX_DET_CACHE_ENTRIES = 2048
_MAX_RULE_TEXT_LEN = 10000
_DETERMINISTIC_CACHE: dict[str, list[CompiledRule] | None] = {}
UNSET_COMPILED_RULES: Any = object()


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _strict_equal(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    return type(a) is type(b) and a == b


def _normalize_contains_str(value: str) -> str:
    return unicodedata.normalize("NFC", value).lower()


def evaluate_condition(
    cond: dict[str, Any], event: dict[str, Any], facts: dict[str, Any]
) -> bool:
    """Evaluate a compiled condition AST against an event and computed facts."""

    if "all" in cond:
        return all(evaluate_condition(child, event, facts) for child in cond["all"])
    if "any" in cond:
        return any(evaluate_condition(child, event, facts) for child in cond["any"])
    if "not" in cond:
        return not evaluate_condition(cond["not"], event, facts)

    fact_name: str = cond["fact"]
    op: str = cond["op"]
    expected: Any = cond.get("value")

    if fact_name.startswith("event."):
        fact_val = get_dotted_field(event, fact_name[6:])
    elif fact_name in facts:
        fact_val = facts[fact_name]
    else:
        fact_val = None

    if op == "is_missing":
        return fact_val is None

    if fact_val is None:
        return False

    if op == "eq":
        return _strict_equal(fact_val, expected)

    if op == "neq":
        if expected is None or type(fact_val) is not type(expected):
            return False
        return bool(fact_val != expected)

    if op in NUMERIC_OPS:
        if not _is_strict_int(fact_val) or not _is_strict_int(expected):
            return False
        if op == "gt":
            return fact_val > expected
        if op == "gte":
            return fact_val >= expected
        if op == "lt":
            return fact_val < expected
        return fact_val <= expected

    if op == "in":
        if not isinstance(expected, list):
            return False
        return any(_strict_equal(fact_val, elem) for elem in expected)

    if op == "not_in":
        if not isinstance(expected, list):
            return False
        return not any(_strict_equal(fact_val, elem) for elem in expected)

    if op == "contains_any":
        if not isinstance(fact_val, str) or not isinstance(expected, list):
            return False
        norm_fact = _normalize_contains_str(fact_val)
        return any(
            _normalize_contains_str(elem) in norm_fact
            for elem in expected
            if isinstance(elem, str)
        )

    return False


def collect_facts_from_condition(cond: dict[str, Any], out: list[str]) -> None:
    """Collect built-in facts and features referenced by a condition AST."""

    if "all" in cond:
        for child in cond["all"]:
            collect_facts_from_condition(child, out)
        return
    if "any" in cond:
        for child in cond["any"]:
            collect_facts_from_condition(child, out)
        return
    if "not" in cond:
        collect_facts_from_condition(cond["not"], out)
        return

    fact_name = cond["fact"]
    if (
        fact_name in BUILTIN_FACT_KEYWORDS or fact_name in FEATURE_KEYWORDS
    ) and fact_name not in out:
        out.append(fact_name)


@dataclass(frozen=True, slots=True)
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    then_decision: str
    then_reason: str
    then_freeze: bool
    stop: bool

    def matches(self, event: dict[str, Any], facts: dict[str, Any]) -> bool:
        return evaluate_condition(self.when, event, facts)


def collect_ruleset_fact_names(rules: list[CompiledRule]) -> list[str]:
    """Return ordered unique built-in facts and features read by enabled rules."""

    fact_names: list[str] = []
    for rule in rules:
        if rule.enabled:
            collect_facts_from_condition(rule.when, fact_names)
    return fact_names


class CompilationError(Exception):
    """Raised when a rule text cannot be compiled deterministically."""


def validate_condition_ast(cond: Any, depth: int = 0) -> None:
    """Strictly validate a compiled condition tree (used by both compilers)."""

    if depth > 8 or not isinstance(cond, dict):
        raise CompilationError("Invalid condition node")

    keys = set(cond.keys())
    if keys == {"all"}:
        children = cond["all"]
        if not isinstance(children, list):
            raise CompilationError("all must be list")
        for c in children:
            validate_condition_ast(c, depth + 1)
        return
    if keys == {"any"}:
        children = cond["any"]
        if not isinstance(children, list):
            raise CompilationError("any must be list")
        for c in children:
            validate_condition_ast(c, depth + 1)
        return
    if keys == {"not"}:
        validate_condition_ast(cond["not"], depth + 1)
        return

    if "fact" not in cond or "op" not in cond:
        raise CompilationError("Leaf missing fact or op")
    if not keys.issubset({"fact", "op", "value"}):
        raise CompilationError("Unexpected keys in leaf")

    fact = cond["fact"]
    op = cond["op"]
    val = cond.get("value")
    if not isinstance(fact, str) or not fact:
        raise CompilationError("Invalid fact name")
    if op not in VALID_OPS:
        raise CompilationError(f"Invalid op: {op}")

    if op == "is_missing":
        return
    if op in NUMERIC_OPS and not _is_strict_int(val):
        raise CompilationError(f"Numeric op {op} requires integer value")
    if op in LIST_OPS:
        if not isinstance(val, list):
            raise CompilationError(f"List op {op} requires list value")
        if op == "contains_any" and not all(isinstance(x, str) for x in val):
            raise CompilationError("contains_any requires list of strings")
        for elem in val:
            if not (isinstance(elem, str | bool) or _is_strict_int(elem)):
                raise CompilationError("Invalid list element type")
    if op in ("eq", "neq") and not (
        val is None or isinstance(val, str | bool) or _is_strict_int(val)
    ):
        raise CompilationError("Invalid scalar value type")


def validate_compiled_rule_dict(
    raw: dict[str, Any], expected_id: str, priority: int, enabled: bool
) -> CompiledRule:
    """Validate and construct a CompiledRule from AST dict."""

    if not isinstance(raw, dict) or raw.get("id") != expected_id:
        raise CompilationError("Rule id mismatch")
    when = raw.get("when")
    validate_condition_ast(when)

    then = raw.get("then")
    if not isinstance(then, dict):
        raise CompilationError("Missing then block")
    decision = then.get("decision")
    reason = then.get("reason")
    freeze = then.get("freeze", False)
    if decision not in DECISIONS:
        raise CompilationError(f"Invalid decision: {decision}")
    if reason not in REASON_CODES:
        raise CompilationError(f"Invalid reason: {reason}")
    if not isinstance(freeze, bool):
        raise CompilationError("freeze must be bool")
    if freeze and decision != "DECLINE":
        raise CompilationError("freeze only allowed on DECLINE")

    stop = raw.get("stop")
    if not isinstance(stop, bool):
        raise CompilationError("stop must be bool")

    return CompiledRule(
        id=expected_id,
        priority=priority,
        enabled=enabled,
        when=when,
        then_decision=decision,
        then_reason=reason,
        then_freeze=freeze,
        stop=stop,
    )


# ---------------------------------------------------------------------------
# Deterministic spoken-English compiler
# ---------------------------------------------------------------------------

_QUOTE_RE = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"')
_TOKEN_RE = re.compile(r"__Q(\d+)__")

_REASON_MAP: tuple[tuple[str, str], ...] = (
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
)

_NUMBER_WORDS: dict[str, int] = {
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_PROTECTED_OR_PHRASES: tuple[str, ...] = (
    "transfers, mfs cash-outs, card payments or bill payments",
    "transfers, mfs cash-outs, card payments, or bill payments",
    "a transfer, mfs cash-out, card payment or bill payment",
    "a transfer, mfs cash-out, card payment, or bill payment",
    "transfer, mfs cash-out, card payment or bill payment",
    "transfer, mfs cash-out, card payment, or bill payment",
    "transfers, mfs cashouts, card payments or bill payments",
    "transfers, mfs cashouts, card payments, or bill payments",
    "transfers or logins",
    "logins or transfers",
    "transfer or login",
    "login or transfer",
    "transfers or mfs cash-outs",
    "transfers or mfs cashouts",
    "transfer or mfs cash-out",
    "transfer or mfs cashout",
    "mfs cash-outs or transfers",
    "mfs cash-out or transfer",
    "online or pos",
    "pos or online",
    "fraud or legit",
    "legit or fraud",
    "missing or null",
    "null or missing",
    "or more",
    "or less",
    "or fewer",
    "or older",
)


def _extract_quotes(text: str) -> tuple[str, list[str]]:
    quotes: list[str] = []

    def repl(match: re.Match[str]) -> str:
        raw = match.group(1).replace('\\"', '"').replace("\\\\", "\\")
        idx = len(quotes)
        quotes.append(raw)
        return f"__Q{idx}__"

    masked = _QUOTE_RE.sub(repl, text)
    masked = re.sub(r"\s+", " ", masked).strip()
    return masked, quotes


def _restore_quotes(s: str, quotes: list[str]) -> str:
    return _TOKEN_RE.sub(lambda m: quotes[int(m.group(1))], s)


def _strip_outer_punct(s: str) -> str:
    return s.strip().strip(".,;").strip()


def _parse_outcome_and_stop(text: str) -> tuple[str, str, str, bool, bool]:
    """Split rule text into (condition_text, decision, reason, freeze, stop)."""

    work = text.strip()
    if work.endswith("."):
        work = work[:-1].strip()

    stop: bool | None = None
    stop_patterns = (
        (
            r"(?:[.,;]\s*(?:and\s+)?)?(?:once\s+that\s+matches,\s*)?"
            r"(?:don't|do\s+not)\s+check\s+any\s+further\s+rules$",
            True,
        ),
        (
            r"(?:[.,;]\s*(?:and\s+)?)?keep\s+checking\s+the\s+rest$",
            False,
        ),
    )
    for pat, stop_val in stop_patterns:
        m = re.search(pat, work, flags=re.IGNORECASE)
        if m:
            stop = stop_val
            work = work[: m.start()].strip().rstrip(".,;").strip()
            break

    if stop is None:
        m_early_stop = re.search(
            r"(?:,?\s*(?:and\s+)?)?(?:(?:don't|do\s+not)\s+check\s+any\s+further\s+rules|"
            r"keep\s+checking\s+the\s+rest)[,;\s]+(?=(?:when|if)\s+)",
            work,
            flags=re.IGNORECASE,
        )
        if m_early_stop:
            phrase_low = m_early_stop.group(0).lower()
            stop = "further rules" in phrase_low
            work = (work[: m_early_stop.start()] + " " + work[m_early_stop.end() :]).strip()

    if stop is None:
        raise CompilationError("Missing stop instruction")

    # Determine condition-first vs outcome-first
    lower = work.lower()
    outcome_text = ""
    cond_text = ""

    if lower.startswith("if ") or lower.startswith("when "):
        m_out = re.search(
            r",\s*(?:then\s+)?((?:approve|hold|decline)\b.*)$", work, flags=re.IGNORECASE
        )
        if not m_out:
            raise CompilationError("Could not find outcome clause after condition")
        cond_text = re.sub(
            r"^(?:if|when)\s+", "", work[: m_out.start()], flags=re.IGNORECASE
        ).strip()
        outcome_text = m_out.group(1).strip()
    elif re.match(r"^(?:approve|hold|decline)\b", lower):
        m_sep = re.search(r"\s+(?:when|if)\s+", work, flags=re.IGNORECASE)
        if not m_sep:
            raise CompilationError("Could not find when/if separator after outcome")
        outcome_text = work[: m_sep.start()].strip().rstrip(",;").strip()
        cond_text = work[m_sep.end() :].strip()
    else:
        raise CompilationError("Rule must start with If/When or Approve/Hold/Decline")

    out_lower = outcome_text.lower()
    if out_lower.startswith("approve"):
        decision = "APPROVE"
        rest = outcome_text[7:].strip()
    elif out_lower.startswith("hold"):
        decision = "HOLD"
        rest = outcome_text[4:].strip()
    elif out_lower.startswith("decline"):
        decision = "DECLINE"
        rest = outcome_text[7:].strip()
    else:
        raise CompilationError("Unknown outcome verb")

    freeze = False
    if re.search(r"\bfreeze\s+(?:the\s+)?account\b", rest, flags=re.IGNORECASE):
        freeze = True
        rest = re.sub(
            r"(?:,?\s*\band\b\s*)?\bfreeze\s+(?:the\s+)?account\b", "", rest, flags=re.IGNORECASE
        )
    if freeze and decision != "DECLINE":
        raise CompilationError("Freeze only valid on DECLINE")

    reason: str | None = None
    for phrase, code in _REASON_MAP:
        pat = rf"\b(?:as\s+(?:an?\s+)?|with\s+){re.escape(phrase)}\b"
        if re.search(pat, rest, flags=re.IGNORECASE):
            reason = code
            rest = re.sub(pat, "", rest, flags=re.IGNORECASE)
            break
    if reason is None:
        raise CompilationError("Missing outcome reason")

    leftover = re.sub(
        r"\b(?:it|for|the|analysts|and)\b|[,\s]+", "", rest, flags=re.IGNORECASE
    ).strip()
    if leftover:
        raise CompilationError(f"Unparsed outcome text: {leftover}")

    if not cond_text:
        raise CompilationError("Empty condition")

    return cond_text, decision, reason, freeze, stop


_VALUE_COLON_PREFIX_RE = re.compile(
    r"(?:is\s+(?:any\s+)?one\s+of(?:\s+(?:these|the\s+following))?|"
    r"is\s+none\s+of(?:\s+(?:these|the\s+following))?|"
    r"contains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?)\s*$"
)
_CLAUSE_LOOKAHEAD_RE = re.compile(
    r"\b(?:is|was|has|have|had|contains|equals|did|made|sent|failed|logged|"
    r"swapped|changed|reset|added|came|paid|used|it's|it\s+is|this\s+is)\b|"
    r"^(?:both|either|it\s+is|it's|not)\b"
)


def _strip_outer_parens(text: str) -> str:
    s = _strip_outer_punct(text)
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        closes_at_end = True
        for idx, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    closes_at_end = False
                    break
        if closes_at_end and depth == 0:
            s = _strip_outer_punct(s[1:-1])
        else:
            break
    return s


def _split_top_level(text: str, sep_kind: str) -> list[str]:
    """Split text on top-level 'and', 'or', or ',' respecting parens and protected phrases."""

    lower = text.lower()
    n = len(text)
    paren_depth = 0
    both_depth = 0
    either_depth = 0
    cond_colon_mode = False
    value_colon_mode = False
    splits: list[tuple[int, int]] = []

    i = 0
    while i < n:
        ch = text[i]
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
            continue
        if paren_depth > 0:
            i += 1
            continue

        # Condition-group colon (e.g. "all of these: A, B, and C") stays protected at outer level.
        # Value-list colon (e.g. "is one of these: NPSB, BEFTN, and the amount is ...") exits
        # once a semicolon or a new condition clause separator is reached.
        if ch == ":" and not cond_colon_mode and not value_colon_mode:
            if _VALUE_COLON_PREFIX_RE.search(lower[:i]):
                value_colon_mode = True
            else:
                cond_colon_mode = True
            i += 1
            continue
        if cond_colon_mode:
            i += 1
            continue
        if value_colon_mode:
            if ch == ";":
                value_colon_mode = False
                i += 1
                continue
            m_exit = re.match(r",\s+(?:(?:and|or)\s+)?|\s+(?:and|or)\s+", lower[i:])
            if m_exit:
                after = lower[i + m_exit.end() :]
                next_chunk = after.split(",", 1)[0].split(";", 1)[0].strip()
                if _CLAUSE_LOOKAHEAD_RE.search(next_chunk):
                    value_colon_mode = False
                else:
                    i += m_exit.end()
                    continue
            else:
                i += 1
                continue

        # Track nested both...and / either...or
        # Track nested both...and / either...or (ignore "both of")
        if (
            lower.startswith("both ", i)
            and not lower.startswith("both of ", i)
            and (i == 0 or not lower[i - 1].isalnum())
        ):
            both_depth += 1
            i += 5
            continue
        if lower.startswith("either ", i) and (i == 0 or not lower[i - 1].isalnum()):
            either_depth += 1
            i += 7
            continue

        # Check protected phrases starting here
        matched_protected = False
        for phrase in _PROTECTED_OR_PHRASES:
            if lower.startswith(phrase, i) and (
                (i == 0 or not lower[i - 1].isalnum())
                and (i + len(phrase) == n or not lower[i + len(phrase)].isalnum())
            ):
                i += len(phrase)
                matched_protected = True
                break
        if matched_protected:
            continue

        if sep_kind == "and":
            m = re.match(
                r"(?:,\s+and\s+|\s+and\s+)(?:on\s+top\s+of\s+(?:both\s+of\s+)?those\s+|"
                r"on\s+top\s+of\s+that\s+)?",
                lower[i:],
            )
            if m:
                if both_depth > 0:
                    both_depth -= 1
                    i += m.end()
                    continue
                if either_depth == 0:
                    splits.append((i, i + m.end()))
                    i += m.end()
                    continue

        elif sep_kind == "or":
            if re.match(r"\s+or\s+(?:more|less|fewer|older|null|missing)\b", lower[i:]):
                m_skip = re.match(r"\s+or\s+(?:more|less|fewer|older|null|missing)\b", lower[i:])
                assert m_skip is not None
                i += m_skip.end()
                continue
            m = re.match(r"(?:,\s+or\s+|\s+or\s+)", lower[i:])
            if m:
                if either_depth > 0:
                    either_depth -= 1
                    i += m.end()
                    continue
                if both_depth == 0:
                    splits.append((i, i + m.end()))
                    i += m.end()
                    continue

        elif sep_kind == "comma" and ch == ",":
            # Don't split before "ignoring case" or inside ", and" / ", or"
            tail = lower[i:]
            if tail.startswith(", ignoring case"):
                i += 15
                continue
            if both_depth == 0 and either_depth == 0:
                m_conj = re.match(
                    r",\s+(?:(?:and|or)\s+)?(?:on\s+top\s+of\s+(?:both\s+of\s+)?those\s+)?",
                    tail,
                )
                if m_conj:
                    splits.append((i, i + m_conj.end()))
                    i += m_conj.end()
                    continue

        i += 1

    if not splits:
        return [text]

    parts: list[str] = []
    prev = 0
    for start, end in splits:
        part = text[prev:start].strip()
        if part:
            parts.append(part)
        prev = end
    tail_part = text[prev:].strip()
    if tail_part:
        parts.append(tail_part)
    return parts


def _split_list_items(body: str) -> list[str]:
    """Split items inside an explicit colon-introduced group like 'all of these: A, B, and C'."""

    lower = body.lower()
    n = len(body)
    paren_depth = 0
    both_depth = 0
    either_depth = 0
    nested_colon = False
    nested_colon_seen = False
    splits: list[tuple[int, int]] = []

    i = 0
    while i < n:
        ch = body[i]
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
            continue
        if paren_depth > 0:
            i += 1
            continue

        # Check protected phrases
        matched_protected = False
        for phrase in _PROTECTED_OR_PHRASES:
            if lower.startswith(phrase, i) and (
                (i == 0 or not lower[i - 1].isalnum())
                and (i + len(phrase) == n or not lower[i + len(phrase)].isalnum())
            ):
                i += len(phrase)
                matched_protected = True
                break
        if matched_protected:
            continue

        # Detect nested "is one of:", "contains any of these:", etc.
        if (
            not nested_colon
            and (
                lower.startswith("is one of", i)
                or lower.startswith("is none of", i)
                or lower.startswith("contains any of", i)
            )
        ):
            nested_colon = True
            nested_colon_seen = False
        if nested_colon:
            if ch == ":" and not nested_colon_seen:
                nested_colon_seen = True
                i += 1
                continue
            if ch == ";":
                nested_colon = False
                nested_colon_seen = False
                m_semi = re.match(r"\s*;\s*(?:(?:and|or)\s+)?", lower[i:])
                end_pos = i + m_semi.end() if m_semi else i + 1
                splits.append((i, end_pos))
                i = end_pos
                continue
            if nested_colon_seen and ch == ",":
                m_next = re.match(r",\s+(?:(?:and|or)\s+)?", lower[i:])
                if m_next:
                    after = lower[i + m_next.end() :]
                    next_chunk = after.split(",", 1)[0].split(";", 1)[0]
                    # If the next segment is a new condition clause (not a bare list value), split!
                    if re.search(r"\b(?:is|was|has|contains|equals|it's|it\s+is)\b", next_chunk):
                        nested_colon = False
                        nested_colon_seen = False
                        splits.append((i, i + m_next.end()))
                        i += m_next.end()
                        continue
            i += 1
            continue

        # Track nested both...and / either...or (ignore "both of")
        if (
            lower.startswith("both ", i)
            and not lower.startswith("both of ", i)
            and (i == 0 or not lower[i - 1].isalnum())
        ):
            both_depth += 1
            i += 5
            continue
        if lower.startswith("either ", i) and (i == 0 or not lower[i - 1].isalnum()):
            either_depth += 1
            i += 7
            continue

        if both_depth > 0:
            m_and = re.match(r",?\s+and\s+", lower[i:])
            if m_and:
                both_depth -= 1
                i += m_and.end()
                continue
        if either_depth > 0:
            m_or = re.match(r",?\s+or\s+", lower[i:])
            if m_or:
                either_depth -= 1
                i += m_or.end()
                continue

        if both_depth == 0 and either_depth == 0:
            m_sep = re.match(r"\s*;\s*(?:(?:and|or)\s+)?|,\s+(?:(?:and|or)\s+)?", lower[i:])
            if m_sep:
                splits.append((i, i + m_sep.end()))
                i += m_sep.end()
                continue

        i += 1

    if not splits:
        return [body]

    parts: list[str] = []
    prev = 0
    for start, end in splits:
        part = body[prev:start].strip()
        if part:
            parts.append(part)
        prev = end
    tail = body[prev:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_condition_clause(text: str, quotes: list[str]) -> dict[str, Any]:
    s = _strip_outer_parens(text)
    lower = s.lower()

    # Explicit "all of these:" / "three things come together:" / "any one of these:"
    m_all_colon = re.match(
        r"^(?:all\s+of\s+(?:these|the\s+following)(?:\s+conditions)?|"
        r"(?:\d+|two|three|four|five|six|seven|eight|nine|ten)\s+things(?:\s+come\s+together)?)"
        r"\s*:\s*(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_all_colon:
        items = _split_list_items(m_all_colon.group(1))
        return {"all": [_parse_condition_clause(item, quotes) for item in items]}

    m_any_colon = re.match(
        r"^(?:any\s+(?:one\s+)?of\s+(?:these|the\s+following)(?:\s+conditions)?|"
        r"at\s+least\s+one\s+of\s+these)\s*:\s*(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_any_colon:
        items = _split_list_items(m_any_colon.group(1))
        return {"any": [_parse_condition_clause(item, quotes) for item in items]}

    # Split top-level "and" before "not" / "both" / "either" unless wrapped by them
    and_parts = _split_top_level(s, "and")
    if len(and_parts) > 1:
        return {"all": [_parse_condition_clause(p, quotes) for p in and_parts]}

    or_parts = _split_top_level(s, "or")
    if len(or_parts) > 1:
        return {"any": [_parse_condition_clause(p, quotes) for p in or_parts]}

    # Empty condition lists (§1.7)
    if re.match(
        r"^all\s+of\s+an\s+empty\s+list\s+of\s+conditions"
        r"(?:\s+are\s+met(?:,?\s+which\s+is\s+always\s+true)?)?$",
        lower,
    ):
        return {"all": []}
    if re.match(
        r"^(?:any\s+(?:one\s+)?|one\s+)of\s+an\s+empty\s+list\s+of\s+conditions"
        r"(?:(?:,?\s+which\s+is\s+(?:never|always)\s+false|\s+are\s+met.*))?$",
        lower,
    ):
        return {"any": []}

    # Negation: "it is not the case that ..."
    m_not = re.match(r"^(?:it\s+is|it's)\s+not\s+the\s+case\s+that\s+(.+)$", s, flags=re.IGNORECASE)
    if m_not:
        return {"not": _parse_condition_clause(m_not.group(1), quotes)}

    # Explicit "both X and Y"
    if lower.startswith("both "):
        inner = s[5:].strip()
        parts = _split_top_level(inner, "and")
        if len(parts) >= 2:
            return {"all": [_parse_condition_clause(p, quotes) for p in parts]}

    # Explicit "either X or Y"
    if lower.startswith("either "):
        inner = s[7:].strip()
        parts = _split_top_level(inner, "or")
        if len(parts) >= 2:
            return {"any": [_parse_condition_clause(p, quotes) for p in parts]}

    return _parse_leaf(s, quotes)


def _parse_value_token(raw: str, quotes: list[str], expected_enum_type: str | None = None) -> Any:
    s = raw.strip().rstrip(".,;")
    s = re.sub(r"\s+(?:taka|minutes|minute|mins|days|day|percent|%)$", "", s, flags=re.IGNORECASE)
    s = s.strip()
    lower = s.lower()

    # Explicit type wrappers (§1.7): "the number 1", "the string __Q0__"
    m_num = re.match(r"^the\s+number\s+(-?\d+)$", lower)
    if m_num:
        return int(m_num.group(1))
    m_str = re.match(r"^the\s+string\s+(__Q\d+__)$", s, flags=re.IGNORECASE)
    if m_str:
        return _restore_quotes(m_str.group(1), quotes)
    m_bool = re.match(r"^the\s+boolean\s+(true|false)$", lower)
    if m_bool:
        return m_bool.group(1) == "true"

    if re.fullmatch(r"__Q\d+__", s):
        return _restore_quotes(s, quotes)

    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower == "null":
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)

    # Enum matching
    upper = s.upper()
    if upper in RAILS or upper in ENTRY_MODES or upper in VERDICTS or upper in SEGMENTS:
        return upper
    if s in AGE_BANDS:
        return s

    enum_aliases = {
        "online": "ONLINE",
        "point of sale": "POS",
        "pos": "POS",
        "internal": "INTERNAL",
        "student": "STUDENT",
        "salaried": "SALARIED",
        "business": "BUSINESS",
        "elderly": "ELDERLY",
        "expat family": "EXPAT_FAMILY",
        "expat_family": "EXPAT_FAMILY",
        "general": "GENERAL",
        "fraud": "FRAUD",
        "legit": "LEGIT",
        "aged 60 or more": "60+",
        "60 or more": "60+",
        "60+": "60+",
    }
    if lower in enum_aliases:
        return enum_aliases[lower]

    event_aliases = {
        "login": "LOGIN",
        "device change": "DEVICE_CHANGE",
        "sim swap": "SIM_SWAP",
        "password reset": "PASSWORD_RESET",
        "beneficiary add": "BENEFICIARY_ADD",
        "transfer": "TRANSFER",
        "mfs cash-out": "MFS_CASHOUT",
        "mfs cashout": "MFS_CASHOUT",
        "card payment": "CARD_TXN",
        "bill payment": "BILL_PAY",
        "salary credit": "SALARY_CREDIT",
        "incoming remittance": "REMITTANCE_IN",
        "analyst verdict": "ANALYST_VERDICT",
    }
    if lower in event_aliases:
        return event_aliases[lower]

    if expected_enum_type == "str":
        return _restore_quotes(s, quotes)

    raise CompilationError(f"Cannot parse value: {raw}")


def _parse_value_list(raw: str, quotes: list[str]) -> list[Any]:
    s = raw.strip().rstrip(".,;")
    lower = s.lower()
    if "empty list" in lower:
        return []
    # Split on comma or " or " / " and " outside quotes (quotes already tokenized)
    items = [item.strip() for item in re.split(r"\s*,\s*|\s+(?:and|or)\s+", s) if item.strip()]
    return [_parse_value_token(item, quotes) for item in items]


def _slug(text: str) -> str:
    """Stable name for a fact the keyword table does not define."""

    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "metric"


# Words that mark a concept outside the keyword table, so the clause must read a
# missing fact rather than bind to a real field (Rule Language 1.6.5).
_UNKNOWN_METRIC_RE = re.compile(
    r"\b(?:score|rating|tier|velocity|index|reputation|risk)\b"
)
_FOREIGN_CURRENCY_RE = re.compile(
    r"\b(?:usd|dollars?|eur|euros?|gbp|pounds?|currency)\b"
)


def _resolve_feature_by_phrase(phrase: str) -> str | None:
    """Resolve feature/built-in/event-field phrase to a keyword or unknown.<slug>."""

    low = re.sub(r"\s+", " ", phrase.lower()).strip()
    low = re.sub(r"\([^)]*\)", "", low).strip()
    low = re.sub(r"\s+", " ", low)

    # Check if exact keyword is mentioned (fallback)
    for kw in ALL_KNOWN_KEYWORDS:
        if kw == low:
            return kw

    # Window extraction: "in the N minutes before" / "in the last N minutes"
    m_win = re.search(r"(?:in\s+the\s+(?:last\s+)?|past\s+)(\d+)\s+minutes?", low)
    win: int | None = int(m_win.group(1)) if m_win else None
    inclusive = any(
        tok in low
        for tok in (
            "including this",
            "including the current",
            "also counts",
            "counts too",
            "current event counts",
        )
    )

    # 1. Built-in facts
    if "available balance" in low or "could still spend" in low or "balance before" in low:
        return "account.balance"
    if "hour" in low and ("dhaka" in low or "clock" in low or "event happened" in low):
        return "txn.hour"
    if (
        ("home city" in low or "home geo" in low or "usual city" in low)
        and "customer" in low
        and not any(
            w in low
            for w in (
                "whether",
                "geo is",
                "location is",
                "city is",
                "where this event",
                "matches",
                "same as",
            )
        )
    ):
        return "event.customer.home_geo"
    if ("geo" in low or "location" in low or "city" in low) and "home" in low:
        return "txn.geo_is_home"
    if ("percent" in low or "percentage" in low or "%" in low) and "monthly" in low:
        return "txn.amount_pct_of_monthly_avg"
    if ("never paid before" in low or "payee is new" in low or "new payee" in low) and (
        "sum" not in low and "total" not in low and "amount" not in low
    ):
        return "counterparty.is_new"
    if "days ago" in low and "first paid" in low:
        return "counterparty.first_seen_days"
    if "confirmed" in low and "fraud" in low:
        return "counterparty.confirmed_fraud"
    if ("minutes" in low or "mins" in low) and "beneficiary" in low:
        return "counterparty.mins_since_beneficiary_add"

    # Concepts the keyword table does not define read as a missing fact (Rule
    # Language 1.6.5). Checked before the generic field branches so that a
    # phrase such as "the merchant's reputation score" is not captured by the
    # merchant branch below.
    if _UNKNOWN_METRIC_RE.search(low):
        return f"unknown.{_slug(low)}"

    # 2. Event fields
    if (
        re.search(r"\b(?:the\s+)?(?:transaction\s+|transfer\s+|payment\s+)?amount\b", low)
        and win is None
        and not any(w in low for w in ("largest", "sum", "total", "average"))
    ):
        if _FOREIGN_CURRENCY_RE.search(low):
            return f"unknown.{_slug(low)}"
        return "event.amount"
    if "event type" in low or "type of event" in low:
        return "event.type"
    if "account id" in low or "own account" in low or low in (
        "the account",
        "account",
        "this account",
        "the sender's account",
        "the sender account",
    ):
        return "event.account_id"
    if "customer" in low and win is None and "different" not in low and "distinct" not in low:
        if "segment" in low:
            return "event.customer.segment"
        if "age band" in low or "age_band" in low:
            return "event.customer.age_band"
        if "account age" in low or ("days since" in low and "account was opened" in low):
            return "event.customer.account_age_days"
        if "last active" in low or ("days since" in low and "last active" in low):
            return "event.customer.last_active_days"
        if "average monthly" in low or "avg monthly" in low:
            return "event.customer.avg_monthly_out"
        if "home city" in low or "home geo" in low or "usual city" in low:
            return "event.customer.home_geo"
        if (
            re.search(r"\bcustomer(?:'s)?\s+(?:id|identifier)\b", low)
            or low in ("the customer", "customer")
        ):
            return "event.customer.id"
    if "rail" in low and win is None and "number of" not in low:
        return "event.rail"
    if (
        "memo" in low
        and win is None
        and any(w in low for w in ("last", "latest", "previous", "earlier"))
    ):
        if "cash-out" in low or "cashout" in low or "outgoing" in low:
            return "f.last_out_memo"
        return "f.last_memo"
    if "memo" in low and win is None and "length" not in low and "number of" not in low:
        return "event.memo"
    if "merchant" in low:
        if "category" in low or "sells" in low:
            return "event.merchant.category"
        if "country" in low:
            return "event.merchant.country"
        if re.search(r"\bmerchant(?:'s)?\s+(?:id|identifier|account|name)\b", low) or low in (
            "the merchant",
            "merchant",
            "the merchant's id",
        ):
            return "event.merchant.id"
        return f"unknown.{_slug(low)}"
    if "entry mode" in low or "how the card was used" in low:
        return "event.entry_mode"
    if (
        ("biller" in low or "kind of bill" in low)
        and win is None
        and "number of" not in low
        and "different" not in low
    ):
        return "event.biller_category"
    if "source country" in low or "remittance came from" in low:
        return "event.source_country"
    if "salary" in low and ("who paid" in low or "source" in low):
        return "event.source"
    if (
        "beneficiary" in low
        or "saved payee" in low
        or "added payee" in low
        or "saved as a payee" in low
    ):
        if "bank" in low:
            return "event.beneficiary.bank"
        if "name" in low:
            return "event.beneficiary.name"
        if win is None and "number of" not in low and (
            re.search(
                r"\bbeneficiary(?:'s)?\s+(?:account(?:\s+id)?|id|identifier)\b", low
            )
            or low
            in (
                "the beneficiary",
                "beneficiary",
                "the saved payee",
                "the added payee",
                "the account saved as a payee",
            )
        ):
            return "event.beneficiary.account_id"
        return f"unknown.{_slug(low)}"
    if (
        ("payee" in low or "counterparty" in low)
        and win is None
        and "sum" not in low
        and "total" not in low
        and "number of" not in low
        and "different" not in low
        and "distinct" not in low
        and "senders" not in low
        and "payers" not in low
    ):
        if "bank" in low:
            return "event.counterparty.bank"
        if "name" in low:
            return "event.counterparty.name"
        if "first seen" in low or "first paid" in low:
            return "event.counterparty.first_seen"
        if re.search(
            r"\b(?:payee|counterparty)(?:'s)?\s+(?:account(?:\s+id)?|id|identifier)\b", low
        ) or low in (
            "the payee",
            "payee",
            "the counterparty",
            "counterparty",
            "the payee's account",
            "the counterparty's account",
        ):
            return "event.counterparty.account_id"
        return f"unknown.{_slug(low)}"
    if "old device" in low or "device before" in low:
        return "event.old_device_id"
    if "new device" in low or "device after" in low:
        if "latest" in low or "last" in low or "device change" in low:
            return "f.new_device"
        return "event.new_device_id"
    if (
        "reset method" in low
        or "how the password was reset" in low
        or ("method" in low and ("password" in low or "reset" in low))
    ):
        if "last" in low or "latest" in low or "earlier" in low or "previous" in low:
            return "f.last_reset_method"
        return "event.method"
    if "agent" in low and ("different" not in low and "number of" not in low and win is None):
        if re.search(r"\bagent(?:'s)?\s+(?:id|identifier)\b", low) or low in (
            "the agent",
            "agent",
            "the mfs agent",
            "mfs agent",
            "the mfs agent who paid the cash out",
        ):
            return "event.agent_id"
        return f"unknown.{_slug(low)}"
    if (
        "card" in low
        and ("id" in low or "card used" in low or low in ("the card", "card"))
        and win is None
    ):
        return "event.card_id"
    if (
        "device" in low
        and ("id" in low or "device used" in low)
        and win is None
        and "different" not in low
    ):
        return "event.device_id"
    if (
        any(w in low for w in ("geo", "city", "district", "where this event"))
        and win is None
        and not any(
            w in low
            for w in ("payee", "counterparty", "agent", "merchant", "beneficiary", "number of")
        )
    ):
        return "event.geo"
    if "whether the login worked" in low or "login success" in low or "login succeeded" in low:
        return "event.success"
    if "ref_seq" in low or ("seq" in low and ("earlier event" in low or "verdict" in low)):
        return "event.ref_seq"
    if "verdict" in low:
        return "event.verdict"

    # 3. Features with windows / mins_since
    if any(w in low for w in ("mins_since", "minutes since", "minutes ago", "latest", "last")):
        if "sim swap" in low or "sim was swapped" in low:
            return "f.mins_since_sim_swap"
        if "device change" in low or ("changed" in low and "device" in low):
            return "f.mins_since_device_change"
        if "password reset" in low or "password was reset" in low or "reset" in low:
            return "f.mins_since_reset"
        if "failed" in low and ("login" in low or "log in" in low or "logged in" in low):
            return "f.mins_since_fail"
        if "login" in low or "log in" in low or "logged in" in low:
            return "f.mins_since_login"
        if "outgoing" in low or (
            "transfer" in low and "cash" in low and "card" in low and "bill" in low
        ):
            return "f.mins_since_out"

    if win is not None:
        # Distinct counts
        if "different" in low or "distinct" in low:
            if "agent" in low:
                return "f.agents_90m" if win == 90 else f"unknown.agents_{win}m"
            if (
                not ("payee" in low or "counterparty" in low)
                and (
                    re.search(
                        r"\b(?:different|distinct)\s+(?:values\s+of\s+(?:event\.)?)?(?:customers?|people)\b",
                        low,
                    )
                    or "people" in low
                )
            ):
                return "f.dev_people_60m" if win == 60 else f"unknown.dev_people_{win}m"
            if re.search(
                r"\b(?:different|distinct)\s+(?:values\s+of\s+(?:event\.)?)?devices?\b", low
            ):
                return "f.devices_60m" if win == 60 else f"unknown.devices_{win}m"
            if ("account" in low or "sender" in low or "payer" in low) and (
                "payee" in low or "counterparty" in low
            ):
                if win == 15:
                    return "f.senders_15m"
                if win == 30:
                    return "f.cp_senders_30m"
                if win == 60:
                    return "f.senders_to_cp_60m" if inclusive else "f.payers_60m"
                return f"unknown.senders_{win}m"

        # Sums
        if "sum" in low or "total" in low:
            if (
                "never paid" in low
                or "new payee" in low
                or "first_seen" in low
                or "first seen" in low
            ) and "transfer" in low:
                return "f.out_new_sum_90m" if win == 90 else f"unknown.out_new_sum_{win}m"
            if "transfer" in low and "login" in low:
                return "f.cust_amt_60m" if win == 60 else f"unknown.cust_amt_{win}m"
            if "outgoing" in low:
                if win == 30 and inclusive:
                    return "f.out_sum_30m_inc"
                if win in (15, 30, 60, 90):
                    return f"f.out_sum_{win}m"
                return f"unknown.out_sum_{win}m"

        # Max
        if "largest" in low or "maximum" in low or "max" in low:
            if "card" in low:
                if win == 120:
                    return "f.card_max_120m"
                if win == 30:
                    return "f.card_max_30m"
                return f"unknown.card_max_{win}m"
            if "cash-out" in low or "cashout" in low:
                return "f.cash_max_45m" if win == 45 else f"unknown.cash_max_{win}m"
            if "transfer" in low:
                return "f.tr_max_60m" if win == 60 else f"unknown.tr_max_{win}m"

        # Counts
        if "outgoing" in low:
            if win == 60:
                return "f.out_cnt_60m"
            if win in (10, 15, 20, 25, 30):
                return f"f.out_count_{win}m"
            return f"unknown.out_count_{win}m"
        if "bill" in low:
            return "f.bills_20m" if win == 20 else f"unknown.bills_{win}m"
        if "card" in low:
            if re.search(r"\b100\b", low) or "at most 100" in low or "small" in low:
                return "f.small_card_10m" if win == 10 else f"unknown.small_card_{win}m"
            card_map = {
                5: "f.card_cnt_5m",
                10: "f.card_count_10m",
                15: "f.card_txn_15m",
                30: "f.card_30m",
            }
            return card_map.get(win, f"unknown.card_{win}m")
        if "cash-out" in low or "cashout" in low:
            if "customer" in low:
                return "f.cash_count_60m" if win == 60 else f"unknown.cash_cust_{win}m"
            if "device" in low and "10000" in low:
                return "f.dev_big_60m" if win == 60 else f"unknown.dev_big_{win}m"
            return "f.cashouts_10m" if win == 10 else f"unknown.cashouts_{win}m"
        if "failed" in low and ("login" in low or "log in" in low or "logged in" in low):
            if "device" in low:
                return "f.dev_fail_30m" if win == 30 else f"unknown.dev_fail_{win}m"
            if win == 25:
                return "f.failed_25m"
            if win in (20, 30, 45, 60):
                return f"f.failed_logins_{win}m"
            return f"unknown.failed_logins_{win}m"
        if "10000" in low and "device" in low:
            return "f.dev_big_60m" if win == 60 else f"unknown.dev_big_{win}m"

    # Unknown metric concepts (e.g. "risk score", "credit score", etc.) -> missing fact
    if _UNKNOWN_METRIC_RE.search(low):
        return f"unknown.{_slug(low)}"

    return None


_UNDEFINED_OPERATORS: tuple[tuple[str, str], ...] = (
    (r"is\s+not\s+equal\s+to|is\s+something\s+other\s+than", "neq"),
    (r"is\s+at\s+least|at\s+least", "gte"),
    (r"is\s+no\s+more\s+than|is\s+at\s+most", "lte"),
    (r"is\s+(?:strictly\s+)?more\s+than|is\s+greater\s+than", "gt"),
    (r"is\s+(?:strictly\s+)?less\s+than", "lt"),
    (r"is\s+equal\s+to|equals|is|was", "eq"),
)

_UNIT_SUFFIX = r"(?:\s+(?:taka|minutes|mins|days|hours|times))?"


def _undefined_leaf(clause: str, quotes: list[str]) -> dict[str, Any] | None:
    """Compile a clause whose fact the keyword table does not define.

    Rule Language 1.6.5: such a clause reads a missing fact and the rule never
    matches. It must not be rejected, and it must not bind to a real field.
    Returns ``None`` when the clause cannot be read at all, so the caller can
    fall back to the model.
    """

    s = _strip_outer_punct(clause)

    m_missing = re.match(r"^(.+?)\s+is\s+(?:missing\s+or\s+null|null\s+or\s+missing)$", s, re.I)
    if m_missing:
        subject = m_missing.group(1).strip()
        fact = _resolve_feature_by_phrase(subject)
        if fact is None or fact.startswith("unknown."):
            return {"fact": fact or f"unknown.{_slug(subject)}", "op": "is_missing", "value": None}
        return None

    list_patterns: tuple[tuple[str, str], ...] = (
        (
            r"^(.+?)\s+contains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?\s*:\s*(.+)$",
            "contains_any",
        ),
        (
            r"^(.+?)\s+is\s+none\s+of(?:\s+(?:these|the\s+following))?\s*(?::\s*|\s+)(.+)$",
            "not_in",
        ),
        (
            r"^(.+?)\s+is\s+(?:one|any\s+one)\s+of(?:\s+(?:these|the\s+following))?\s*(?::\s*|\s+)(.+)$",
            "in",
        ),
    )
    for pat, op_name in list_patterns:
        m_list = re.match(pat, s, flags=re.IGNORECASE)
        if not m_list:
            continue
        subject = m_list.group(1).strip()
        fact = _resolve_feature_by_phrase(subject)
        if fact is not None and not fact.startswith("unknown."):
            return None
        try:
            vals = _parse_value_list(m_list.group(2), quotes)
        except CompilationError:
            return None
        if op_name == "contains_any" and not all(isinstance(v, str) for v in vals):
            return None
        return {"fact": fact or f"unknown.{_slug(subject)}", "op": op_name, "value": vals}

    for op_pat, op_name in _UNDEFINED_OPERATORS:
        matches = list(re.finditer(rf"\s+(?:{op_pat})\s+", s, flags=re.IGNORECASE))
        for m in reversed(matches):
            subject = s[: m.start()].strip()
            raw = s[m.end() :].strip()
            if not subject or not raw:
                continue

            fact = _resolve_feature_by_phrase(subject)
            if fact is not None and not fact.startswith("unknown."):
                # A real keyword we could not read with this operator: let the
                # normal path decide instead of silently turning it into a miss.
                return None

            m_suffix = re.match(rf"^(-?\d+){_UNIT_SUFFIX}\s+or\s+(more|less)$", raw, re.IGNORECASE)
            if m_suffix:
                op = "gte" if m_suffix.group(2).lower() == "more" else "lte"
                return {
                    "fact": fact or f"unknown.{_slug(subject)}",
                    "op": op,
                    "value": int(m_suffix.group(1)),
                }

            m_number = re.match(rf"^(-?\d+){_UNIT_SUFFIX}$", raw, re.IGNORECASE)
            if m_number:
                return {
                    "fact": fact or f"unknown.{_slug(subject)}",
                    "op": op_name,
                    "value": int(m_number.group(1)),
                }

            try:
                value = _parse_value_token(raw, quotes)
            except CompilationError:
                continue
            if _is_strict_int(value) or isinstance(value, str):
                return {
                    "fact": fact or f"unknown.{_slug(subject)}",
                    "op": op_name,
                    "value": value,
                }

    return None


def _parse_leaf(clause: str, quotes: list[str]) -> dict[str, Any]:
    s = _strip_outer_punct(clause)
    low = s.lower()

    # 1. Idiomatic event-type / transfer-to-new-payee phrases
    if (
        re.match(
            r"^(?:it's|it\s+is|this\s+is)\s+a\s+transfer\s+to\s+a\s+payee\s+"
            r"(?:they|this\s+customer|the\s+customer)\s+(?:have|has)\s+never\s+paid\s+before$",
            low,
        )
        or re.match(
            r"^(?:this\s+customer|the\s+customer)\s+has\s+never\s+paid\s+"
            r"(?:this|the)\s+payee\s+before$",
            low,
        )
        or re.match(
            r"^(?:it's|it\s+is|this\s+is)\s+a\s+transfer\s+to\s+a\s+(?:brand\s+)?new\s+payee$",
            low,
        )
        or re.match(r"^(?:the\s+)?payee\s+is\s+(?:brand\s+)?new(?:\s+to\s+this\s+customer)?$", low)
    ):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}

    if re.match(
        r"^(?:it's|it\s+is|this\s+is)\s+a\s+transfer\s+to\s+a\s+confirmed\s+fraudster$", low
    ) or re.match(r"^(?:the\s+)?payee\s+is\s+(?:a\s+)?confirmed\s+fraud(?:ster)?$", low):
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}

    # Event type shorthand ("it's a transfer", "it's a card payment", etc.)
    m_ev = re.match(r"^(?:it's|it\s+is|this\s+event\s+is|the\s+event\s+is)\s+(?:an?\s+)?(.+)$", low)
    if m_ev:
        ev_map = {
            "transfer": "TRANSFER",
            "mfs cash-out": "MFS_CASHOUT",
            "mfs cashout": "MFS_CASHOUT",
            "card payment": "CARD_TXN",
            "bill payment": "BILL_PAY",
            "salary credit": "SALARY_CREDIT",
            "incoming remittance": "REMITTANCE_IN",
            "login": "LOGIN",
            "device change": "DEVICE_CHANGE",
            "sim swap": "SIM_SWAP",
            "password reset": "PASSWORD_RESET",
            "beneficiary add": "BENEFICIARY_ADD",
            "analyst verdict": "ANALYST_VERDICT",
        }
        cand = m_ev.group(1).strip()
        if cand in ev_map:
            return {"fact": "event.type", "op": "eq", "value": ev_map[cand]}

    # Shorthand rail / entry_mode / segment / geo_is_home
    m_rail = re.match(
        r"^(?:it\s+was\s+|the\s+transfer\s+was\s+)?sent\s+(?:by|over|via)\s+"
        r"(npsb|beftn|rtgs|internal)$",
        low,
    )
    if m_rail:
        return {"fact": "event.rail", "op": "eq", "value": m_rail.group(1).upper()}
    if re.match(r"^(?:it's|it\s+is)\s+an?\s+internal\s+transfer$", low):
        return {"fact": "event.rail", "op": "eq", "value": "INTERNAL"}
    m_entry = re.match(
        r"^(?:the\s+card\s+was\s+used\s+(?:with\s+)?(?:entry\s+mode\s+)?|"
        r"entry\s+mode\s+is\s+|how\s+the\s+card\s+was\s+used\s+is\s+)"
        r"(online|pos|point\s+of\s+sale)$",
        low,
    )
    if m_entry:
        mode = "POS" if m_entry.group(1).startswith(("pos", "point")) else "ONLINE"
        return {"fact": "event.entry_mode", "op": "eq", "value": mode}
    # Quoted values must be read from the case-preserving text, because the
    # quote placeholders (__Q0__) are case sensitive.
    m_source_country = re.match(
        r"^(?:the\s+)?(?:incoming\s+)?remittance\s+came\s+from\s+(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_source_country:
        return {
            "fact": "event.source_country",
            "op": "eq",
            "value": _parse_value_token(m_source_country.group(1), quotes),
        }
    m_source = re.match(
        r"^(?:the\s+)?salary\s+(?:was\s+)?paid\s+by\s+(.+)$", s, flags=re.IGNORECASE
    )
    if m_source:
        return {
            "fact": "event.source",
            "op": "eq",
            "value": _parse_value_token(m_source.group(1), quotes),
        }
    m_biller = re.match(
        r"^(?:the\s+)?kind\s+of\s+bill\s+is\s+(.+)$", s, flags=re.IGNORECASE
    )
    if m_biller:
        return {
            "fact": "event.biller_category",
            "op": "eq",
            "value": _parse_value_token(m_biller.group(1), quotes),
        }
    m_seg = re.match(
        r"^the\s+customer\s+is\s+(?:an?\s+)?"
        r"(elderly|student|salaried|business|expat\s+family|general)(?:\s+customer)?$",
        low,
    )
    if m_seg:
        seg = re.sub(r"\s+", "_", m_seg.group(1).upper())
        return {"fact": "event.customer.segment", "op": "eq", "value": seg}
    if re.match(r"^(?:the\s+)?login\s+failed$", low):
        return {"fact": "event.success", "op": "eq", "value": False}
    if re.match(r"^(?:the\s+)?login\s+(?:succeeded|worked)$", low):
        return {"fact": "event.success", "op": "eq", "value": True}
    if re.match(
        r"^(?:(?:the\s+)?(?:geo|location)|where\s+this\s+event\s+was\s+made)\s+is\s+"
        r"(?:the\s+)?customer's\s+home\s+(?:city|geo)$",
        low,
    ):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": True}
    if re.match(
        r"^(?:(?:the\s+)?(?:geo|location)|where\s+this\s+event\s+was\s+made)\s+is\s+not\s+"
        r"(?:the\s+)?customer's\s+home\s+(?:city|geo)$",
        low,
    ):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": False}
    if re.match(
        r"^the\s+customer\s+is\s+aged\s+(18-25|26-35|36-45|46-59|60\+|60\s+or\s+more)$", low
    ):
        band = re.match(
            r"^the\s+customer\s+is\s+aged\s+(18-25|26-35|36-45|46-59|60\+|60\s+or\s+more)$", low
        ).group(1)
        if band == "60 or more":
            band = "60+"
        return {"fact": "event.customer.age_band", "op": "eq", "value": band}

    # 2. Idiomatic "mins_since_*" / "days ago" phrases
    m_ago = re.search(
        r"(\d+)\s+minutes?\s+ago\s+or\s+(less|fewer|more)|"
        r"(\d+)\s+or\s+(less|fewer|more)\s+minutes?\s+ago|"
        r"(at\s+least|at\s+most|no\s+more\s+than|more\s+than|less\s+than)\s+(\d+)\s+minutes?\s+ago",
        low,
    )
    if m_ago:
        if m_ago.group(1) is not None:
            val = int(m_ago.group(1))
            op = "gte" if m_ago.group(2) == "more" else "lte"
        elif m_ago.group(3) is not None:
            val = int(m_ago.group(3))
            op = "gte" if m_ago.group(4) == "more" else "lte"
        else:
            phrase_op = m_ago.group(5)
            val = int(m_ago.group(6))
            op = {
                "at least": "gte",
                "at most": "lte",
                "no more than": "lte",
                "more than": "gt",
                "less than": "lt",
            }[phrase_op]
        phrase_stub = low[: m_ago.start()]
        if "beneficiary" in phrase_stub:
            return {"fact": "counterparty.mins_since_beneficiary_add", "op": op, "value": val}
        fact_kw = _resolve_feature_by_phrase(phrase_stub + " minutes ago")
        if fact_kw is not None:
            return {"fact": fact_kw, "op": op, "value": val}

    m_days_ago = re.search(
        r"(\d+)\s+days?\s+(?:ago|before\s+tonight)\s+or\s+(less|fewer|more)|"
        r"(\d+)\s+or\s+(less|fewer|more)\s+days?\s+(?:ago|before\s+tonight)|"
        r"(at\s+least|at\s+most|no\s+more\s+than|more\s+than|less\s+than)\s+(\d+)\s+days?\s+"
        r"(?:ago|before\s+tonight)",
        low,
    )
    if m_days_ago:
        if m_days_ago.group(1) is not None:
            val = int(m_days_ago.group(1))
            op = "gte" if m_days_ago.group(2) == "more" else "lte"
        elif m_days_ago.group(3) is not None:
            val = int(m_days_ago.group(3))
            op = "gte" if m_days_ago.group(4) == "more" else "lte"
        else:
            phrase_op = m_days_ago.group(5)
            val = int(m_days_ago.group(6))
            op = {
                "at least": "gte",
                "at most": "lte",
                "no more than": "lte",
                "more than": "gt",
                "less than": "lt",
            }[phrase_op]
        stub = low[: m_days_ago.start()].strip()
        if "first paid" in stub:
            return {"fact": "counterparty.first_seen_days", "op": op, "value": val}
        if "account was opened" in stub or "account opened" in stub:
            return {"fact": "event.customer.account_age_days", "op": op, "value": val}
        if "last active" in stub:
            return {"fact": "event.customer.last_active_days", "op": op, "value": val}

    # 3. Idiomatic inline count phrases:
    #    "failed to log in 2 or more times in the 45 minutes before..."
    #    "sent 1 or more outgoing payments (...) in the 10 minutes before..."
    m_inline_cnt = re.search(
        r"\b(?:(\d+)\s+or\s+(more|less)|"
        r"(at\s+least|at\s+most|no\s+more\s+than|more\s+than|less\s+than)\s+(\d+))\s+"
        r"(?:times\s+)?(.+?)(in\s+the\s+(?:last\s+)?\d+\s+minutes?.*)$",
        low,
    )
    if m_inline_cnt:
        if m_inline_cnt.group(1) is not None:
            val = int(m_inline_cnt.group(1))
            op = "gte" if m_inline_cnt.group(2) == "more" else "lte"
        else:
            phrase_op = m_inline_cnt.group(3)
            val = int(m_inline_cnt.group(4))
            op = {
                "at least": "gte",
                "at most": "lte",
                "no more than": "lte",
                "more than": "gt",
                "less than": "lt",
            }[phrase_op]
        prefix = low[: m_inline_cnt.start()].strip()
        rest_phrase = f"{prefix} {m_inline_cnt.group(5)} {m_inline_cnt.group(6)}"
        fact_kw = _resolve_feature_by_phrase(rest_phrase)
        if fact_kw is not None:
            return {"fact": fact_kw, "op": op, "value": val}

    # 4. Standard "<fact> <op> <value>" patterns (longest / most specific first)
    m_missing = re.match(r"^(.+?)\s+is\s+(?:missing\s+or\s+null|null\s+or\s+missing)$", s, re.I)
    if m_missing:
        fact_kw = _resolve_feature_by_phrase(m_missing.group(1))
        if fact_kw is not None:
            return {"fact": fact_kw, "op": "is_missing", "value": None}

    m_contains = re.match(
        r"^(.+?)\s+contains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?\s*"
        r"(?::\s*|\s+(?=an\s+empty\s+list\b))(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_contains:
        fact_kw = _resolve_feature_by_phrase(m_contains.group(1))
        if fact_kw is not None:
            vals = _parse_value_list(m_contains.group(2), quotes)
            if not all(isinstance(v, str) for v in vals):
                raise CompilationError("contains_any values must be strings")
            return {"fact": fact_kw, "op": "contains_any", "value": vals}

    m_not_in = re.match(
        r"^(.+?)\s+is\s+none\s+of(?:\s+(?:these|the\s+following))?\s*(?::\s*|\s+)(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_not_in:
        fact_kw = _resolve_feature_by_phrase(m_not_in.group(1))
        if fact_kw is not None:
            return {
                "fact": fact_kw,
                "op": "not_in",
                "value": _parse_value_list(m_not_in.group(2), quotes),
            }

    m_in = re.match(
        r"^(.+?)\s+is\s+(?:one|any\s+one)\s+of(?:\s+(?:these|the\s+following))?\s*(?::\s*|\s+)(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_in:
        fact_kw = _resolve_feature_by_phrase(m_in.group(1))
        if fact_kw is not None:
            return {"fact": fact_kw, "op": "in", "value": _parse_value_list(m_in.group(2), quotes)}

    # Numeric trailing "or more" / "or less"
    m_bound_suffix = re.match(
        r"^(.+?)\s+(?:is|was)\s+(-?\d+)(?:\s+(?:taka|minutes|mins|days))?\s+or\s+(more|less)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_bound_suffix:
        fact_kw = _resolve_feature_by_phrase(m_bound_suffix.group(1))
        if fact_kw is not None:
            op = "gte" if m_bound_suffix.group(3).lower() == "more" else "lte"
            return {"fact": fact_kw, "op": op, "value": int(m_bound_suffix.group(2))}

    # Binary operator phrases
    binary_patterns: tuple[tuple[str, str], ...] = (
        (
            r"\s+(?:is\s+not\s+equal\s+to|is\s+something\s+other\s+than|does\s+not\s+equal)\s+",
            "neq",
        ),
        (r"\s+(?:is\s+equal\s+to|equals)\s+", "eq"),
        (r"\s+(?:is\s+)?at\s+least\s+", "gte"),
        (r"\s+(?:is\s+)?(?:no\s+more\s+than|at\s+most)\s+", "lte"),
        (r"\s+(?:is\s+)?(?:strictly\s+)?(?:more\s+than|greater\s+than)\s+", "gt"),
        (r"\s+(?:is\s+)?(?:strictly\s+)?less\s+than\s+", "lt"),
        (r"\s+(?:is|was)\s+", "eq"),
    )
    for op_pat, op_name in binary_patterns:
        matches = list(re.finditer(op_pat, s, flags=re.IGNORECASE))
        for m_bin in reversed(matches):
            subject = s[: m_bin.start()].strip()
            raw_val = s[m_bin.end() :].strip()
            if not subject or not raw_val:
                continue
            fact_kw = _resolve_feature_by_phrase(subject)
            if fact_kw is None:
                continue
            try:
                val = _parse_value_token(raw_val, quotes)
            except CompilationError:
                continue
            if op_name in NUMERIC_OPS and not _is_strict_int(val):
                raise CompilationError("Non-integer numeric comparison")
            return {"fact": fact_kw, "op": op_name, "value": val}

    undefined = _undefined_leaf(clause, quotes)
    if undefined is not None:
        return undefined

    raise CompilationError(f"Cannot parse leaf clause: {clause}")


def compile_rule_deterministic(rule_obj: dict[str, Any]) -> CompiledRule:
    """Compile one English rule object into a CompiledRule deterministically."""

    text = rule_obj["text"]
    if len(text) > _MAX_RULE_TEXT_LEN:
        raise CompilationError("Rule text exceeds maximum length")
    masked, quotes = _extract_quotes(text)
    cond_text, decision, reason, freeze, stop = _parse_outcome_and_stop(masked)
    when = _parse_condition_clause(cond_text, quotes)
    raw = {
        "id": rule_obj["id"],
        "when": when,
        "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop,
    }
    return validate_compiled_rule_dict(
        raw,
        expected_id=rule_obj["id"],
        priority=rule_obj["priority"],
        enabled=rule_obj["enabled"],
    )


def ruleset_cache_key(ruleset: dict[str, Any]) -> str:
    canonical = json.dumps(ruleset, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{_COMPILER_CACHE_VERSION}:{canonical}".encode()).hexdigest()


def compile_ruleset_deterministic(ruleset: dict[str, Any]) -> list[CompiledRule] | None:
    """Compile a ruleset deterministically, returning None if any rule fails."""

    key = ruleset_cache_key(ruleset)
    if key in _DETERMINISTIC_CACHE:
        return _DETERMINISTIC_CACHE[key]

    compiled: list[CompiledRule] = []
    try:
        for rule_obj in ruleset["rules"]:
            compiled.append(compile_rule_deterministic(rule_obj))
    except CompilationError:
        if len(_DETERMINISTIC_CACHE) >= _MAX_DET_CACHE_ENTRIES and key not in _DETERMINISTIC_CACHE:
            del _DETERMINISTIC_CACHE[next(iter(_DETERMINISTIC_CACHE))]
        _DETERMINISTIC_CACHE[key] = None
        return None

    if len(_DETERMINISTIC_CACHE) >= _MAX_DET_CACHE_ENTRIES and key not in _DETERMINISTIC_CACHE:
        del _DETERMINISTIC_CACHE[next(iter(_DETERMINISTIC_CACHE))]
    _DETERMINISTIC_CACHE[key] = compiled
    return compiled
