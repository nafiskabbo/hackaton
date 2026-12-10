from __future__ import annotations

from datetime import datetime
from typing import Any

from app.state.session import HoldRecord, Session


def credit_money_in(session: Session, account_id: str, amount: int) -> int:
    """Credit a money-in event, even if the account is frozen."""

    account = session.accounts[account_id]
    account.available += amount
    return account.available


def try_consume_hold_capacity(session: Session, ts_dt: datetime) -> bool:
    """Consume one analyst hold slot for the Dhaka clock hour if capacity remains."""

    hour_key = (ts_dt.year, ts_dt.month, ts_dt.day, ts_dt.hour)
    used = session.holds_by_hour.get(hour_key, 0)
    if used >= session.hold_capacity_per_hour:
        return False
    session.holds_by_hour[hour_key] = used + 1
    return True


def freeze_account(session: Session, account_id: str) -> dict[str, str]:
    """Freeze an account for the remainder of the night and return the FREEZE action."""

    session.accounts[account_id].frozen = True
    return {"type": "FREEZE", "account_id": account_id}


def apply_money_out(
    session: Session,
    seq: int,
    payload: dict[str, Any],
    decision: str,
) -> int:
    """Apply the ledger effect of an APPROVE, HOLD, or DECLINE money-out decision."""

    account_id: str = payload["account_id"]
    amount: int = payload["amount"]
    account = session.accounts[account_id]

    if decision == "DECLINE":
        return account.available

    is_internal = payload["type"] == "TRANSFER" and payload["rail"] == "INTERNAL"
    receiver_id: str | None = payload["counterparty"]["account_id"] if is_internal else None

    if decision == "APPROVE":
        account.available -= amount
        if receiver_id is not None:
            session.accounts[receiver_id].available += amount
        return account.available

    if decision == "HOLD":
        account.available -= amount
        session.holds[seq] = HoldRecord(
            seq=seq,
            account_id=account_id,
            amount=amount,
            receiver_account_id=receiver_id,
            open=True,
        )
        return account.available

    raise ValueError(f"Unexpected money-out decision: {decision}")


def apply_analyst_verdict(session: Session, ref_seq: int, verdict: str) -> None:
    """Apply an analyst FRAUD or LEGIT verdict to an earlier event."""

    hold = session.holds.get(ref_seq)
    if hold is not None and hold.open:
        hold.open = False
        if verdict == "FRAUD":
            session.accounts[hold.account_id].available += hold.amount
        elif verdict == "LEGIT" and hold.receiver_account_id is not None:
            session.accounts[hold.receiver_account_id].available += hold.amount

    if verdict == "FRAUD":
        ref_event = session.events_by_seq.get(ref_seq)
        if ref_event is not None and ref_event["type"] == "TRANSFER":
            session.confirmed_fraud.add(ref_event["counterparty"]["account_id"])
