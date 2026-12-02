"""Business logic: storing scraped rows and the one-time verify-and-claim."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import Settings
from .db import SyncState, Transaction, VerifyAttempt, utcnow
from .parsing import (
    InvalidInput,
    mask_phone,
    masked_phone_matches,
    money_to_paisa,
    normalize_phone,
    normalize_trx_id,
    row_to_record,
)

# Fields the monitor is allowed to refresh on an existing row. Claim fields are never touched.
_MUTABLE = ("txn_time", "from_wallet", "to_wallet", "txn_type", "channel", "amount_paisa",
            "credited_paisa", "charge_paisa", "flow", "reference", "status")


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; everything we store is UTC or Dhaka-aware, so treat naive as UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------- ingest

def upsert_rows(session: Session, rows: Iterable[dict[str, str]]) -> tuple[int, int]:
    """Insert new transactions / refresh existing ones. Returns (rows_seen, new_rows)."""
    seen = new = 0
    now = utcnow()
    for row in rows:
        rec = row_to_record(row)
        if rec is None:
            continue
        seen += 1
        existing = session.get(Transaction, rec["trx_id"])
        if existing is None:
            session.add(Transaction(**rec, raw=json.dumps(row, ensure_ascii=False), first_seen_at=now, last_seen_at=now))
            new += 1
        else:
            for k in _MUTABLE:
                v = rec[k]
                if v not in (None, "") and getattr(existing, k) != v:
                    setattr(existing, k, v)
            existing.raw = json.dumps(row, ensure_ascii=False)
            existing.last_seen_at = now
    session.flush()
    return seen, new


def get_sync_state(session: Session) -> SyncState:
    st = session.get(SyncState, 1)
    if st is None:
        st = SyncState(id=1)
        session.add(st)
        session.flush()
    return st


def record_sync(session: Session, *, ok: bool, status: str, error: str = "", seen: int = 0, new: int = 0) -> None:
    st = get_sync_state(session)
    st.last_attempt_at = utcnow()
    st.status = status
    if ok:
        st.last_success_at = st.last_attempt_at
        st.last_error = ""
        st.rows_last_sync, st.new_rows_last_sync = seen, new
    else:
        st.last_error = error[:2000]


# ---------------------------------------------------------------- verify

@dataclass
class VerifyResult:
    result: str  # verified | not_found | mismatch | ineligible | already_used | order_already_paid
    #              | invalid_input | rate_limited | service_unavailable
    message: str
    verified: bool = False
    idempotent: bool = False
    retry_after_seconds: int | None = None
    transaction: dict | None = None
    internal_reason: str = field(default="", repr=False)

    def public(self) -> dict:
        d = {"result": self.result, "verified": self.verified, "message": self.message}
        if self.idempotent:
            d["idempotent"] = True
        if self.retry_after_seconds is not None:
            d["retry_after_seconds"] = self.retry_after_seconds
        if self.transaction is not None:
            d["transaction"] = self.transaction
        return d


def _txn_public(t: Transaction) -> dict:
    return {
        "trx_id": t.trx_id,
        "amount": f"{t.amount_paisa / 100:.2f}",
        "sender": t.from_wallet,
        "type": t.txn_type,
        "time": _aware(t.txn_time).isoformat() if t.txn_time else None,
        "claimed_at": _aware(t.claimed_at).isoformat() if t.claimed_at else None,
    }


def _rate_limited(session: Session, s: Settings, *, ip: str, trx_id: str, order_id: str, client_id: str) -> str | None:
    now = utcnow()
    q = select(func.count()).select_from(VerifyAttempt)
    if ip and session.scalar(q.where(VerifyAttempt.ip == ip, VerifyAttempt.created_at >= now - timedelta(minutes=10))) \
            >= s.rate_limit_per_ip_per_10min:
        return "ip"
    if trx_id and session.scalar(q.where(
            VerifyAttempt.trx_id == trx_id,
            VerifyAttempt.result.in_(("mismatch", "already_used", "ineligible")),
            VerifyAttempt.created_at >= now - timedelta(hours=1))) >= s.rate_limit_failures_per_trx_per_hour:
        return "trx"
    if order_id and session.scalar(q.where(
            VerifyAttempt.client_id == client_id, VerifyAttempt.order_id == order_id,
            VerifyAttempt.created_at >= now - timedelta(hours=1))) >= s.rate_limit_per_order_per_hour:
        return "order"
    return None


def _log(session: Session, *, client_id: str, ip: str, trx_id: str, order_id: str, phone: str,
         amount_paisa: int | None, res: VerifyResult) -> VerifyResult:
    session.add(VerifyAttempt(
        client_id=client_id, ip=ip, trx_id=trx_id[:64], order_id=order_id[:128],
        phone_hint=mask_phone(phone) if phone else "", amount_paisa=amount_paisa,
        result=res.result, reason=(res.internal_reason or res.message)[:255],
    ))
    return res


def verify_and_claim(
    session: Session,
    settings: Settings,
    *,
    client_id: str,
    ip: str,
    trx_id: str,
    phone: str,
    amount: str,
    order_id: str,
) -> VerifyResult:
    raw_trx = str(trx_id or "")[:64]
    order_id = str(order_id or "").strip()[:128]
    phone_n = ""
    amount_paisa: int | None = None

    def done(r: VerifyResult) -> VerifyResult:
        return _log(session, client_id=client_id, ip=ip, trx_id=trx or raw_trx, order_id=order_id,
                    phone=phone_n, amount_paisa=amount_paisa, res=r)

    trx = ""
    # 1. Validate input
    try:
        trx = normalize_trx_id(raw_trx)
        phone_n = normalize_phone(phone)
        amount_paisa = money_to_paisa(amount)
        if amount_paisa <= 0:
            raise InvalidInput("amount must be positive")
        if not order_id:
            raise InvalidInput("order_id is required")
    except InvalidInput as e:
        return done(VerifyResult("invalid_input", str(e)))

    # 2. Rate limits (before touching the transaction, so brute force is bounded)
    which = _rate_limited(session, settings, ip=ip, trx_id=trx, order_id=order_id, client_id=client_id)
    if which:
        return done(VerifyResult("rate_limited", "Too many attempts, try again later.",
                                 retry_after_seconds=600, internal_reason=f"rate_limit:{which}"))

    txn = session.get(Transaction, trx)

    # 3. Idempotent replay: same order asking again about the trx it already claimed.
    if txn is not None and txn.claimed_order_id is not None:
        if txn.claimed_order_id == order_id and txn.claimed_client_id == client_id:
            return done(VerifyResult("verified", "Payment already verified for this order.", verified=True,
                                     idempotent=True, transaction=_txn_public(txn)))
        return done(VerifyResult("already_used", "This transaction ID has already been used.",
                                 internal_reason=f"claimed_by={txn.claimed_client_id}:{txn.claimed_order_id}"))

    # 4. Not in our DB yet
    if txn is None:
        st = get_sync_state(session)
        last_ok = _aware(st.last_success_at)
        if last_ok is None or utcnow() - last_ok > timedelta(seconds=settings.stale_sync_seconds):
            return done(VerifyResult("service_unavailable",
                                     "Payment records are temporarily out of date. Please try again shortly.",
                                     retry_after_seconds=settings.poll_interval_seconds,
                                     internal_reason=f"sync_status={st.status}"))
        return done(VerifyResult("not_found",
                                 "Transaction not found yet. If you just paid, wait a few minutes and try again.",
                                 retry_after_seconds=settings.poll_interval_seconds))

    # 5. Eligibility: must be a completed incoming payment of an accepted type, recent enough.
    flows, types, statuses = settings.accepted_flow_set, settings.accepted_type_set, settings.accepted_status_set
    why = None
    if txn.flow.lower() not in flows:
        why = f"flow={txn.flow}"
    elif statuses and txn.status.lower() not in statuses:
        why = f"status={txn.status}"
    elif types and txn.txn_type.lower() not in types:
        why = f"type={txn.txn_type}"
    elif txn.txn_time is None:
        why = "no_time"
    elif utcnow() - _aware(txn.txn_time) > timedelta(hours=settings.max_txn_age_hours):
        why = "too_old"
    if why:
        return done(VerifyResult("ineligible", "This transaction cannot be used for payment.", internal_reason=why))

    # 6. Match amount + sender. One generic message, so attackers can't tell which field was wrong.
    amount_ok = txn.amount_paisa == amount_paisa
    phone_ok = masked_phone_matches(txn.from_wallet, phone_n)
    if not (amount_ok and phone_ok):
        return done(VerifyResult("mismatch", "Transaction details do not match.",
                                 internal_reason=f"amount_ok={amount_ok} phone_ok={phone_ok}"))

    # 7. Atomic one-time claim. The WHERE clause is the real guard: two concurrent requests
    #    can both reach this line, but only one UPDATE can flip claimed_order_id from NULL.
    now = utcnow()
    try:
        with session.begin_nested():
            res = session.execute(
                update(Transaction)
                .where(Transaction.trx_id == trx,
                       Transaction.claimed_order_id.is_(None),
                       Transaction.amount_paisa == amount_paisa)
                .values(claimed_order_id=order_id, claimed_client_id=client_id, claimed_at=now)
                .execution_options(synchronize_session=False)
            )
    except IntegrityError:
        # Unique (client, order) index: this order already claimed a different transaction.
        return done(VerifyResult("order_already_paid", "This order is already paid with another transaction.",
                                 internal_reason="unique_order"))

    session.refresh(txn)
    if res.rowcount == 1:
        return done(VerifyResult("verified", "Payment verified.", verified=True, transaction=_txn_public(txn)))
    if txn.claimed_order_id == order_id and txn.claimed_client_id == client_id:
        return done(VerifyResult("verified", "Payment already verified for this order.", verified=True,
                                 idempotent=True, transaction=_txn_public(txn)))
    return done(VerifyResult("already_used", "This transaction ID has already been used.",
                             internal_reason="lost_race"))


def order_status(session: Session, *, client_id: str, order_id: str) -> dict:
    t = session.scalar(select(Transaction).where(Transaction.claimed_client_id == client_id,
                                                 Transaction.claimed_order_id == order_id))
    if t is None:
        return {"order_id": order_id, "paid": False}
    return {"order_id": order_id, "paid": True, "transaction": _txn_public(t)}
