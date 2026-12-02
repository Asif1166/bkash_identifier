"""
How your website's BACKEND calls the verifier. Port this to PHP/Node as needed - the signing
recipe is the same in every language (see bkash_verifier/security.py).

    python client_example.py DL168G80YK 01941234366 4900 ORDER-1001
"""

import hashlib
import hmac
import json
import os
import secrets
import sys
import time

import httpx

API = os.environ.get("VERIFIER_URL", "http://127.0.0.1:8000")
CLIENT_ID = os.environ.get("VERIFIER_CLIENT_ID", "site1")
SECRET = os.environ["VERIFIER_SECRET"].encode()


def signed_post(path: str, payload: dict) -> httpx.Response:
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts, nonce = str(int(time.time())), secrets.token_urlsafe(24)
    msg = f"{ts}\n{nonce}\nPOST\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
    sig = hmac.new(SECRET, msg, hashlib.sha256).hexdigest()
    return httpx.post(API + path, content=body, timeout=15, headers={
        "Content-Type": "application/json", "X-Client-Id": CLIENT_ID,
        "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sig,
    })


if __name__ == "__main__":
    trx, phone, amount, order = sys.argv[1:5]
    r = signed_post("/v1/verify", {"trx_id": trx, "phone": phone, "amount": amount, "order_id": order})
    print(r.status_code, r.json())
