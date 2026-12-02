"""Pure helpers for normalising portal rows and user input. No I/O here, so it's easy to test."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .config import DHAKA_TZ

TRX_RE = re.compile(r"^[A-Z0-9]{8,14}$")
_MONEY_STRIP = re.compile(r"[^\d.\-]")


class InvalidInput(ValueError):
    pass


def normalize_trx_id(value: str) -> str:
    v = re.sub(r"\s+", "", str(value or "")).upper()
    if not TRX_RE.match(v):
        raise InvalidInput("trx_id must be 8-14 letters/digits")
    return v


def normalize_phone(value: str) -> str:
    """Return an 11-digit Bangladeshi mobile number (01XXXXXXXXX)."""
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("880"):
        digits = digits[2:]
    elif digits.startswith("88") and len(digits) == 13:
        digits = digits[2:]
    if not re.fullmatch(r"01[3-9]\d{8}", digits):
        raise InvalidInput("phone must be a valid 11-digit BD mobile number")
    return digits


def money_to_paisa(value: str | int | float | Decimal) -> int:
    """'৳ 4,900.00' / '4900' / 4900.5 -> integer paisa. Never uses float arithmetic."""
    if isinstance(value, Decimal):
        d = value
    else:
        s = _MONEY_STRIP.sub("", str(value))
        if s in ("", "-", "."):
            raise InvalidInput(f"not a money value: {value!r}")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise InvalidInput(f"not a money value: {value!r}") from e
    if d.is_nan() or d.is_infinite():
        raise InvalidInput("amount must be finite")
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def safe_paisa(value: str) -> int:
    try:
        return money_to_paisa(value)
    except InvalidInput:
        return 0


def parse_portal_time(value: str) -> datetime | None:
    """Portal shows e.g. '01/12/2026 07:02 AM' (dd/mm/yyyy, Dhaka local time)."""
    v = " ".join(str(value or "").split())
    for fmt in ("%d/%m/%Y %I:%M %p", "%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M", "%d.%m.%Y %I:%M %p"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=DHAKA_TZ)
        except ValueError:
            continue
    return None


def masked_phone_matches(masked: str, phone: str, min_visible_digits: int = 6) -> bool:
    """
    Compare a portal number like '0194XXXX366' to a full number '01941234366'.
    Masked characters (X, *, •) match anything; every visible digit must match exactly.
    Requires a minimum number of visible digits so a fully-masked value can never match.
    """
    m = re.sub(r"\s+", "", str(masked or "")).upper()
    if m.startswith("+880"):
        m = m[3:]
    elif m.startswith("880") and len(m) == 13:
        m = m[2:]
    if len(m) != len(phone) or len(phone) != 11:
        return False
    visible = 0
    for mc, pc in zip(m, phone):
        if mc.isdigit():
            if mc != pc:
                return False
            visible += 1
        elif mc not in "X*•":
            return False
    return visible >= min_visible_digits


def mask_phone(phone: str) -> str:
    """For logs: keep the same digits the portal shows."""
    return phone[:4] + "XXXX" + phone[-3:] if len(phone) == 11 else "?"


# Header text in the portal table -> our field name.
COLUMN_MAP = {
    "Date Time": "txn_time",
    "From": "from_wallet",
    "To": "to_wallet",
    "Transaction Type": "txn_type",
    "Channel": "channel",
    "Transaction Amount": "amount",
    "Amount Credited": "credited",
    "Charges": "charge",
    "Transaction Flow": "flow",
    "Transaction ID": "trx_id",
    "Transaction Reference": "reference",
    "Transaction Status": "status",
}


def row_to_record(row: dict[str, str]) -> dict | None:
    """Convert one scraped row (header -> cell text) into DB fields. Returns None for unusable rows."""
    try:
        trx = normalize_trx_id(row.get("Transaction ID", ""))
    except InvalidInput:
        return None
    return {
        "trx_id": trx,
        # Stored as UTC: SQLite drops tz offsets, and the service treats naive datetimes as UTC.
        "txn_time": (t.astimezone(timezone.utc) if (t := parse_portal_time(row.get("Date Time", ""))) else None),
        "from_wallet": row.get("From", "").strip(),
        "to_wallet": row.get("To", "").strip(),
        "txn_type": row.get("Transaction Type", "").strip(),
        "channel": row.get("Channel", "").strip(),
        "amount_paisa": safe_paisa(row.get("Transaction Amount", "")),
        "credited_paisa": safe_paisa(row.get("Amount Credited", "")),
        "charge_paisa": safe_paisa(row.get("Charges", "")),
        "flow": row.get("Transaction Flow", "").strip(),
        "reference": row.get("Transaction Reference", "").strip(),
        "status": row.get("Transaction Status", "").strip(),
    }
