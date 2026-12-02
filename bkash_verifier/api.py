"""
Verifier API.  Run:  uvicorn bkash_verifier.api:app --host 127.0.0.1 --port 8000

POST /v1/verify            {trx_id, phone, amount, order_id}  -> verified true/false (signed)
GET  /v1/orders/{order_id} -> was this order paid, and with which trx (signed)
GET  /health               -> monitor freshness (public, no data)
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from .config import Settings, get_settings
from .db import init_db, session_scope, utcnow
from .security import authenticate, client_ip, purge_old_nonces
from .service import _aware, get_sync_state, order_status, verify_and_claim

log = logging.getLogger("bkash.api")


class VerifyRequest(BaseModel):
    trx_id: str = Field(..., max_length=64)
    phone: str = Field(..., max_length=32)
    # Send the amount from YOUR order record, never the one the customer typed.
    amount: str = Field(..., max_length=32)
    order_id: str = Field(..., min_length=1, max_length=128)
    # The shopper's IP as seen by your website. Requests are signed, so it's trusted; it makes the
    # per-IP rate limit apply per shopper instead of to your web server's single IP.
    customer_ip: str | None = Field(None, max_length=64)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    init_db(s.database_url)
    if not s.api_client_secrets:
        log.warning("API_CLIENTS is empty (or secrets < 32 chars): every signed endpoint will return 401")

    async def janitor():
        while True:
            try:
                await asyncio.to_thread(purge_old_nonces, s)
            except Exception:
                log.exception("nonce purge failed")
            await asyncio.sleep(600)

    task = asyncio.create_task(janitor())
    yield
    task.cancel()


app = FastAPI(title="bKash Transaction Verifier", version="1.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


async def signed_client(request: Request, settings: Settings = Depends(get_settings)) -> str:
    return await authenticate(request, settings)


# Status codes per result so a website can branch on either the code or the JSON.
_HTTP = {
    "verified": 200, "not_found": 200, "mismatch": 200, "ineligible": 200, "already_used": 200,
    "order_already_paid": 200, "invalid_input": 422, "rate_limited": 429, "service_unavailable": 503,
}


@app.post("/v1/verify")
async def verify(request: Request, client_id: str = Depends(signed_client),
                 settings: Settings = Depends(get_settings)):
    # Parse the already-authenticated raw body ourselves (signature was computed over these bytes).
    try:
        req = VerifyRequest.model_validate(json.loads(await request.body()))
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail="body must be JSON with trx_id, phone, amount, order_id")

    ip = (req.customer_ip or "").strip() or client_ip(request, settings)

    def work():
        with session_scope() as db:
            return verify_and_claim(db, settings, client_id=client_id, ip=ip, trx_id=req.trx_id,
                                    phone=req.phone, amount=req.amount, order_id=req.order_id)

    res = await asyncio.to_thread(work)
    log.info("verify client=%s order=%s trx=%s -> %s (%s)", client_id, req.order_id, req.trx_id[:14],
             res.result, res.internal_reason)
    headers = {"Retry-After": str(res.retry_after_seconds)} if res.retry_after_seconds else None
    return JSONResponse(res.public(), status_code=_HTTP.get(res.result, 200), headers=headers)


@app.get("/v1/orders/{order_id}")
async def get_order(order_id: str, client_id: str = Depends(signed_client)):
    def work():
        with session_scope() as db:
            return order_status(db, client_id=client_id, order_id=order_id[:128])
    return await asyncio.to_thread(work)


@app.get("/health")
async def health(settings: Settings = Depends(get_settings)):
    def work():
        with session_scope() as db:
            st = get_sync_state(db)
            return st.status, _aware(st.last_success_at)

    status, last_ok = await asyncio.to_thread(work)
    fresh = last_ok is not None and utcnow() - last_ok <= timedelta(seconds=settings.stale_sync_seconds)
    age = int((utcnow() - last_ok).total_seconds()) if last_ok else None
    return JSONResponse({"ok": fresh, "monitor_status": status, "last_sync_age_seconds": age},
                        status_code=200 if fresh else 503)
