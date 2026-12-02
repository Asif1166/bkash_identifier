"""
HMAC request signing for server-to-server calls.

Your website's BACKEND signs every request (never do this in browser JS - the secret would leak):

    X-Client-Id:  site1
    X-Timestamp:  1764556800            (unix seconds)
    X-Nonce:      <random, 16-128 chars, never reused>
    X-Signature:  hex(HMAC_SHA256(secret, f"{timestamp}\n{nonce}\n{METHOD}\n{path}\n{sha256_hex(body)}"))
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import timedelta

from fastapi import HTTPException, Request
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from .config import Settings
from .db import UsedNonce, session_scope, utcnow

_NONCE_RE = re.compile(r"^[A-Za-z0-9_\-]{16,128}$")


def sign(secret: bytes, timestamp: str, nonce: str, method: str, path: str, body: bytes) -> str:
    msg = f"{timestamp}\n{nonce}\n{method.upper()}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _deny(detail: str = "unauthorized") -> HTTPException:
    return HTTPException(status_code=401, detail=detail)


async def authenticate(request: Request, settings: Settings) -> str:
    """Returns the client id, or raises 401. Constant-time compare, timestamp window, single-use nonce."""
    clients = settings.api_client_secrets
    cid = request.headers.get("x-client-id", "")
    ts = request.headers.get("x-timestamp", "")
    nonce = request.headers.get("x-nonce", "")
    sig = request.headers.get("x-signature", "")

    secret = clients.get(cid)
    if not secret or not ts.isdigit() or not _NONCE_RE.match(nonce) or not re.fullmatch(r"[0-9a-f]{64}", sig):
        raise _deny()
    if abs(time.time() - int(ts)) > settings.signature_max_skew_seconds:
        raise _deny("stale timestamp")

    body = await request.body()
    expected = sign(secret, ts, nonce, request.method, request.url.path, body)
    if not hmac.compare_digest(expected, sig):
        raise _deny()

    # Only burn the nonce after the signature checks out, so nobody can pre-poison nonces.
    try:
        with session_scope() as db:
            db.add(UsedNonce(nonce=f"{cid}:{nonce}"[:128], client_id=cid))
    except IntegrityError:
        raise _deny("replayed request")
    return cid


def purge_old_nonces(settings: Settings) -> None:
    cutoff = utcnow() - timedelta(seconds=settings.signature_max_skew_seconds * 2)
    with session_scope() as db:
        db.execute(delete(UsedNonce).where(UsedNonce.created_at < cutoff))


def client_ip(request: Request, settings: Settings) -> str:
    if settings.trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]
