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


@router.post("/decide", include_in_schema=False)
async def decide(request: Request) -> JSONResponse:
    """Validate, sequence, and decide one banking night event."""

    t0 = time.monotonic()
    metrics: RequestMetrics = request.app.state.metrics
    session_id = "-"
    seq: Any = "-"
    event_type = "-"

    try:
        raw_body = await request.body()
        if len(raw_body) > _MAX_BODY_BYTES:
            raise ApiError(400, "MALFORMED_JSON")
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
            if event_type == "RULES_UPDATE":
                compiled_rules = await compile_ruleset_with_fallback(
                    payload["rules"],
                    request.app.state.settings,
                    cache=request.app.state.ruleset_cache,
                    transport=request.app.state.llm_transport,
                )
        else:
            validate_event_fields(payload)
            compiled_rules = await compile_ruleset_with_fallback(
                payload["config"]["rules"],
                request.app.state.settings,
                cache=request.app.state.ruleset_cache,
                transport=request.app.state.llm_transport,
            )
            session = registry.get_or_create_for_start(session_id, payload["config"])

        canonical = canonical_payload(payload)
        outcome = await process_sequenced_event(
            session, payload, canonical, compiled_rules=compiled_rules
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
