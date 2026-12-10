from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.errors import ApiError
from app.core.metrics import RequestMetrics
from app.engine.llm import compile_ruleset_with_fallback
from app.engine.rules import UNSET_COMPILED_RULES
from app.models.events import canonical_payload
from app.state.sequencer import process_sequenced_event
from app.state.session import SessionRegistry
from app.validation import (
    parse_json_object,
    validate_accounts,
    validate_envelope,
    validate_event_fields,
)

logger = logging.getLogger("nightwatch.api")
router = APIRouter(tags=["decide"])
_MAX_BODY_BYTES = 2 * 1024 * 1024
# The contract caps a /decide call at 8 s. Keep a little headroom for transport.
_REQUEST_BUDGET_SECONDS = 7.5


async def _read_bounded_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_len = int(content_length)
        except ValueError as exc:
            raise ApiError(400, "MALFORMED_JSON") from exc
        if declared_len < 0 or declared_len > _MAX_BODY_BYTES:
            raise ApiError(400, "MALFORMED_JSON")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise ApiError(400, "MALFORMED_JSON")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/decide", include_in_schema=False)
async def decide(request: Request) -> JSONResponse:
    """Validate, sequence, and decide one banking night event."""

    t0 = time.monotonic()
    metrics: RequestMetrics = request.app.state.metrics
    session_id = "-"
    seq: Any = "-"
    event_type = "-"

    try:
        raw_body = await _read_bounded_body(request)
        payload = parse_json_object(raw_body)
        validate_envelope(payload)

        session_id = payload["session_id"]
        seq = payload["seq"]
        event_type = payload["type"]

        registry: SessionRegistry = request.app.state.registry
        compiled_rules: Any = UNSET_COMPILED_RULES

        if event_type != "SESSION_START":
            session = registry.get(session_id)
            if session is None:
                raise ApiError(400, "UNKNOWN_SESSION")
            validate_event_fields(payload)
            validate_accounts(payload, session.accounts.keys())
            if (
                event_type == "RULES_UPDATE"
                and seq not in session.payloads
                and seq >= session.next_seq
                and seq not in session.buffer
            ):
                compiled_rules = await compile_ruleset_with_fallback(
                    payload["rules"],
                    request.app.state.settings,
                    cache=request.app.state.ruleset_cache,
                    transport=request.app.state.llm_transport,
                    rate_limit_state=request.app.state.llm_rate_limits,
                )
        else:
            validate_event_fields(payload)
            existing = registry.get(session_id)
            if (
                existing is not None
                and (
                    seq in existing.payloads
                    or seq < existing.next_seq
                    or seq in existing.buffer
                )
            ):
                session = existing
            else:
                compiled_rules = await compile_ruleset_with_fallback(
                    payload["config"]["rules"],
                    request.app.state.settings,
                    cache=request.app.state.ruleset_cache,
                    transport=request.app.state.llm_transport,
                    rate_limit_state=request.app.state.llm_rate_limits,
                )
                session = registry.get_or_create_for_start(session_id, payload["config"])

        canonical = canonical_payload(payload)
        outcome = await process_sequenced_event(
            session,
            payload,
            canonical,
            compiled_rules=compiled_rules,
            request_deadline=t0 + _REQUEST_BUDGET_SECONDS,
        )
        latency_ms = round((time.monotonic() - t0) * 1000, 2)
        if outcome.status_code == 200:
            decision = outcome.body.get("decision", "-")
            metrics.record_success(decision)
            logger.info(
                "decide status=200 session=%s seq=%s type=%s decision=%s latency_ms=%.2f",
                session_id,
                seq,
                event_type,
                decision,
                latency_ms,
            )
        else:
            err_code = outcome.body.get("error", "UNKNOWN")
            metrics.record_error(err_code)
            logger.warning(
                "decide status=%d session=%s seq=%s type=%s error=%s latency_ms=%.2f",
                outcome.status_code,
                session_id,
                seq,
                event_type,
                err_code,
                latency_ms,
            )
        return JSONResponse(content=outcome.body, status_code=outcome.status_code)
    except ApiError as err:
        latency_ms = round((time.monotonic() - t0) * 1000, 2)
        metrics.record_error(err.code)
        logger.warning(
            "decide status=%d session=%s seq=%s type=%s error=%s latency_ms=%.2f",
            err.status_code,
            session_id,
            seq,
            event_type,
            err.code,
            latency_ms,
        )
        return err.to_response()
    except Exception:
        latency_ms = round((time.monotonic() - t0) * 1000, 2)
        metrics.record_error("INTERNAL_ERROR")
        logger.exception(
            "decide status=500 session=%s seq=%s type=%s error=INTERNAL_ERROR latency_ms=%.2f",
            session_id,
            seq,
            event_type,
            latency_ms,
        )
        return JSONResponse(status_code=500, content={"error": "INTERNAL_ERROR"})
