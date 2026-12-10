from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(slots=True)
class AccountState:
    account_id: str
    customer_id: str
    opening: int
    available: int
    frozen: bool = False


@dataclass(slots=True)
class HoldRecord:
    seq: int
    account_id: str
    amount: int
    receiver_account_id: str | None
    open: bool = True


@dataclass(frozen=True, slots=True)
class StoredOutcome:
    status_code: int
    body: dict[str, Any]


@dataclass(slots=True)
class PendingEvent:
    seq: int
    payload: dict[str, Any]
    canonical: str
    future: asyncio.Future[Any]
    arrival: float
    compiled_rules: Any = None


@dataclass(slots=True)
class Session:
    session_id: str
    config: dict[str, Any]
    accounts: dict[str, AccountState]
    hold_capacity_per_hour: int
    gap_timeout_ms: int
    default_outcome: tuple[str, str]
    next_seq: int = 1
    last_ts: datetime | None = None
    responses: dict[int, StoredOutcome] = field(default_factory=dict)
    payloads: dict[int, str] = field(default_factory=dict)
    buffer: dict[int, PendingEvent] = field(default_factory=dict)
    given_up: set[int] = field(default_factory=set)
    history: list[dict[str, Any]] = field(default_factory=list)
    events_by_seq: dict[int, dict[str, Any]] = field(default_factory=dict)
    rules: list[Any] | None = None
    holds: dict[int, HoldRecord] = field(default_factory=dict)
    holds_by_hour: dict[tuple[int, int, int, int], int] = field(default_factory=dict)
    confirmed_fraud: set[str] = field(default_factory=set)
    ended_at: float | None = None
    last_activity_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    notify_event: asyncio.Event = field(default_factory=asyncio.Event)

    def signal_change(self) -> None:
        self.notify_event.set()
        self.notify_event = asyncio.Event()


class SessionRegistry:
    """In-memory per-session state registry for one Uvicorn worker."""

    def __init__(
        self,
        max_sessions: int = 2000,
        max_sessions_before_evict: int = 500,
        ended_ttl_seconds: float = 3600.0,
        idle_ttl_seconds: float = 3600.0,
    ) -> None:
        self._sessions: OrderedDict[str, Session] = OrderedDict()
        self._max_sessions = max(1, max_sessions)
        self._max_sessions_before_evict = max_sessions_before_evict
        self._ended_ttl_seconds = ended_ttl_seconds
        self._idle_ttl_seconds = idle_ttl_seconds

    def get(self, session_id: str) -> Session | None:
        sess = self._sessions.get(session_id)
        if sess is not None:
            sess.last_activity_at = time.monotonic()
            self._sessions.move_to_end(session_id)
        return sess

    def get_or_create_for_start(self, session_id: str, config: dict[str, Any]) -> Session:
        existing = self._sessions.get(session_id)
        if existing is not None:
            existing.last_activity_at = time.monotonic()
            self._sessions.move_to_end(session_id)
            return existing

        self._maybe_evict()

        accounts: dict[str, AccountState] = {}
        for acc in config["accounts"]:
            acc_id = acc["account_id"]
            bal = acc["balance"]
            accounts[acc_id] = AccountState(
                account_id=acc_id,
                customer_id=acc["customer_id"],
                opening=bal,
                available=bal,
            )

        rules_cfg = config["rules"]
        default_cfg = rules_cfg["default"]
        session = Session(
            session_id=session_id,
            config=config,
            accounts=accounts,
            hold_capacity_per_hour=config["hold_capacity_per_hour"],
            gap_timeout_ms=config["gap_timeout_ms"],
            default_outcome=(default_cfg["decision"], default_cfg["reason"]),
        )
        self._sessions[session_id] = session
        return session

    def _maybe_evict(self) -> None:
        if (
            len(self._sessions) < self._max_sessions_before_evict
            and len(self._sessions) < self._max_sessions
        ):
            return
        now = time.monotonic()
        expired = [
            sid
            for sid, sess in self._sessions.items()
            if (sess.ended_at is not None and (now - sess.ended_at) >= self._ended_ttl_seconds)
            or (now - sess.last_activity_at) >= self._idle_ttl_seconds
        ]
        for sid in expired:
            del self._sessions[sid]

        while len(self._sessions) >= self._max_sessions and self._sessions:
            ended_lru = next(
                (sid for sid, sess in self._sessions.items() if sess.ended_at is not None),
                None,
            )
            if ended_lru is not None:
                del self._sessions[ended_lru]
            else:
                self._sessions.popitem(last=False)

    def __len__(self) -> int:
        return len(self._sessions)
