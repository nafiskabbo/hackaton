from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

from app.core.errors import ApiError
from app.engine.pipeline import apply_event
from app.engine.rules import UNSET_COMPILED_RULES
from app.state.session import PendingEvent, Session, StoredOutcome
from app.validation import parse_dhaka_ts

_MAX_WAIT_SECONDS = 7.5


def _drain(session: Session) -> None:
    """Apply consecutive buffered events starting at session.next_seq.

    Must be called while holding session.lock.
    """

    progressed = False
    while session.next_seq in session.buffer:
        seq = session.next_seq
        entry = session.buffer[seq]

        ts_dt = parse_dhaka_ts(entry.payload["ts"])
        if ts_dt is None or (session.last_ts is not None and ts_dt <= session.last_ts):
            del session.buffer[seq]
            if not entry.future.done():
                entry.future.set_result(ApiError(400, "INVALID_FIELD"))
            progressed = True
            break

        del session.buffer[seq]
        outcome = apply_event(session, entry.payload, ts_dt, entry.compiled_rules)
        session.last_ts = ts_dt
        session.payloads[seq] = entry.canonical
        session.responses[seq] = outcome
        session.events_by_seq[seq] = entry.payload
        session.history.append(entry.payload)
        session.next_seq += 1
        if not entry.future.done():
            entry.future.set_result(outcome)
        progressed = True

    if progressed:
        session.signal_change()


def _unwrap_future_result(result: Any) -> StoredOutcome:
    if isinstance(result, ApiError):
        raise result
    return result


async def process_sequenced_event(
    session: Session,
    payload: dict[str, Any],
    canonical: str,
    compiled_rules: Any = UNSET_COMPILED_RULES,
    request_deadline: float | None = None,
) -> StoredOutcome:
    """Process one validated event with idempotency, ordering, and gap handling."""

    seq: int = payload["seq"]
    loop = asyncio.get_running_loop()

    async with session.lock:
        if seq in session.payloads:
            if session.payloads[seq] == canonical:
                return session.responses[seq]
            raise ApiError(409, "PAYLOAD_MISMATCH")

        if seq < session.next_seq:
            raise ApiError(409, "STALE_SEQ")

        if seq in session.buffer:
            existing = session.buffer[seq]
            if existing.canonical != canonical:
                raise ApiError(409, "PAYLOAD_MISMATCH")
            existing_future = existing.future
            existing_arrival = existing.arrival
        else:
            existing_future = None
            existing_arrival = time.monotonic()
            entry = PendingEvent(
                seq=seq,
                payload=payload,
                canonical=canonical,
                future=loop.create_future(),
                arrival=existing_arrival,
                compiled_rules=compiled_rules,
            )
            session.buffer[seq] = entry
            _drain(session)
            if entry.future.done():
                return _unwrap_future_result(entry.future.result())
            wait_event = session.notify_event

    if existing_future is not None:
        if existing_future.done():
            return _unwrap_future_result(existing_future.result())
        wait_limit = min(_MAX_WAIT_SECONDS, (session.gap_timeout_ms / 1000.0) + 1.0)
        if request_deadline is not None:
            wait_limit = min(wait_limit, request_deadline - time.monotonic())
        if wait_limit <= 0:
            raise ApiError(409, "STALE_SEQ")
        try:
            res = await asyncio.wait_for(asyncio.shield(existing_future), timeout=wait_limit)
            return _unwrap_future_result(res)
        except TimeoutError as exc:
            raise ApiError(409, "STALE_SEQ") from exc

    deadline = min(
        entry.arrival + (session.gap_timeout_ms / 1000.0),
        entry.arrival + _MAX_WAIT_SECONDS,
    )
    if request_deadline is not None:
        deadline = min(deadline, request_deadline)

    while True:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wait_event.wait(), timeout=remaining)

        async with session.lock:
            if entry.future.done():
                return _unwrap_future_result(entry.future.result())

            if time.monotonic() >= deadline:
                if session.buffer:
                    lowest = min(session.buffer)
                    if lowest > session.next_seq:
                        for missing_seq in range(session.next_seq, lowest):
                            session.given_up.add(missing_seq)
                        session.next_seq = lowest
                _drain(session)
                if entry.future.done():
                    return _unwrap_future_result(entry.future.result())
                # Another buffered earlier seq may have failed validation (e.g. ts order);
                # update deadline or fail safely if past request budget.
                if seq < session.next_seq:
                    raise ApiError(409, "STALE_SEQ")
                # Keep waiting only up to remaining gap timeout if an earlier seq just failed 400
                deadline = min(
                    time.monotonic() + (session.gap_timeout_ms / 1000.0),
                    entry.arrival + _MAX_WAIT_SECONDS,
                )
                if request_deadline is not None:
                    deadline = min(deadline, request_deadline)
            wait_event = session.notify_event
