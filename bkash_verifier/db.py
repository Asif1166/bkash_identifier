from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from sqlalchemy import (
    BigInteger,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Transaction(Base):
    """One row from the portal's Detailed Report. TrxID is the primary key, so re-syncing never duplicates."""

    __tablename__ = "transactions"

    trx_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    txn_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    from_wallet: Mapped[str] = mapped_column(String(32), default="")
    to_wallet: Mapped[str] = mapped_column(String(32), default="")
    txn_type: Mapped[str] = mapped_column(String(64), default="")
    channel: Mapped[str] = mapped_column(String(64), default="")
    amount_paisa: Mapped[int] = mapped_column(BigInteger, default=0)
    credited_paisa: Mapped[int] = mapped_column(BigInteger, default=0)
    charge_paisa: Mapped[int] = mapped_column(BigInteger, default=0)
    flow: Mapped[str] = mapped_column(String(16), default="")
    reference: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(32), default="")
    raw: Mapped[str] = mapped_column(Text, default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    # One-time claim. Only ever set via a conditional UPDATE ... WHERE claimed_order_id IS NULL.
    claimed_order_id: Mapped[str | None] = mapped_column(String(128))
    claimed_client_id: Mapped[str | None] = mapped_column(String(64))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # An order can be paid by at most one transaction (NULLs are allowed many times).
        Index("ux_transactions_claimed_order", "claimed_client_id", "claimed_order_id", unique=True),
        Index("ix_transactions_txn_time", "txn_time"),
    )


class VerifyAttempt(Base):
    """Audit log of every /verify call; also the source for rate limits."""

    __tablename__ = "verify_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    client_id: Mapped[str] = mapped_column(String(64), default="")
    ip: Mapped[str] = mapped_column(String(64), default="", index=True)
    trx_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    order_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    phone_hint: Mapped[str] = mapped_column(String(16), default="")
    amount_paisa: Mapped[int | None] = mapped_column(BigInteger)
    result: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(255), default="")


class UsedNonce(Base):
    """Prevents replay of a signed API request."""

    __tablename__ = "used_nonces"

    nonce: Mapped[str] = mapped_column(String(128), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SyncState(Base):
    """Single row (id=1) describing the monitor's health."""

    __tablename__ = "sync_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="never_run")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str] = mapped_column(Text, default="")
    rows_last_sync: Mapped[int] = mapped_column(Integer, default=0)
    new_rows_last_sync: Mapped[int] = mapped_column(Integer, default=0)


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def _make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        path = url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")  # API and monitor run in separate processes
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        return engine
    return create_engine(url, pool_pre_ping=True)


def init_db(url: str | None = None) -> Engine:
    global _engine, _SessionLocal
    _engine = _make_engine(url or get_settings().database_url)
    Base.metadata.create_all(_engine)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    if _SessionLocal is None:
        init_db()
    assert _SessionLocal is not None
    s = _SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
