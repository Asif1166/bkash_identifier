import hashlib
import hmac
import json
import secrets
import threading
import time
from datetime import datetime, timedelta

import pytest

from bkash_verifier import db as dbmod
from bkash_verifier.config import DHAKA_TZ, Settings, get_settings
from bkash_verifier.parsing import masked_phone_matches, money_to_paisa, normalize_phone, parse_portal_time
from bkash_verifier.service import record_sync, upsert_rows, verify_and_claim

SECRET = "s" * 40


def make_settings(tmp_path, **kw) -> Settings:
    return Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}",
                    api_clients=f"site1:{SECRET}", **kw)


def portal_row(trx="AB12CD34EF", amount="৳ 4,900.00", sender="0194XXXX366", flow="Credit",
               status="Completed", when=None):
    when = when or datetime.now(DHAKA_TZ) - timedelta(minutes=5)
    return {"Date Time": when.strftime("%d/%m/%Y %I:%M %p"), "From": sender, "To": "01975279801",
            "Transaction Type": "Payment", "Channel": "App", "Transaction Amount": amount,
            "Amount Credited": amount, "Charges": "৳ 0.00", "Transaction Flow": flow,
            "Transaction ID": trx, "Transaction Reference": "", "Transaction Status": status}


@pytest.fixture
def env(tmp_path):
    s = make_settings(tmp_path)
    dbmod.init_db(s.database_url)
    with dbmod.session_scope() as d:
        upsert_rows(d, [portal_row(), portal_row(trx="ZZ99YY88XX", flow="Debit"),
                        portal_row(trx="OLD1234567", when=datetime.now(DHAKA_TZ) - timedelta(days=5))])
        record_sync(d, ok=True, status="ok")
    return s


def verify(s, **kw):
    args = dict(client_id="site1", ip="1.2.3.4", trx_id="AB12CD34EF", phone="01941234366",
                amount="4900", order_id="O-1")
    args.update(kw)
    with dbmod.session_scope() as d:
        return verify_and_claim(d, s, **args)


# ------------------------------------------------------------ parsing

def test_parsing_helpers():
    assert money_to_paisa("৳ 4,900.00") == 490000
    assert money_to_paisa("0.1") == 10
    assert normalize_phone("+880 1941-234366") == "01941234366"
    assert masked_phone_matches("0194XXXX366", "01941234366")
    assert not masked_phone_matches("0194XXXX366", "01941234367")
    assert not masked_phone_matches("XXXXXXXXXXX", "01941234366")  # fully masked never matches
    assert parse_portal_time("01/12/2026 07:02 AM") == datetime(2026, 12, 1, 7, 2, tzinfo=DHAKA_TZ)


# ------------------------------------------------------------ verify rules

def test_happy_path_then_reuse_blocked(env):
    r = verify(env)
    assert r.result == "verified" and r.verified
    # same order again -> idempotent success, not a second claim
    r2 = verify(env)
    assert r2.verified and r2.idempotent
    # different order, same trx -> rejected
    r3 = verify(env, order_id="O-2")
    assert r3.result == "already_used" and not r3.verified
    # different client (another website) -> rejected
    r4 = verify(env, client_id="site2")
    assert r4.result == "already_used"


def test_mismatch_and_ineligible(env):
    assert verify(env, amount="4899").result == "mismatch"
    assert verify(env, phone="01941234367").result == "mismatch"
    assert verify(env, trx_id="ZZ99YY88XX").result == "ineligible"  # debit, not incoming
    assert verify(env, trx_id="OLD1234567").result == "ineligible"  # too old
    assert verify(env, trx_id="NOPE123456").result == "not_found"
    assert verify(env, trx_id="bad id!").result == "invalid_input"
    # none of the failures consumed the transaction
    assert verify(env).verified


def test_txn_time_round_trips_correctly(env):
    with dbmod.session_scope() as d:
        upsert_rows(d, [{**portal_row(trx="TIME123456"), "Date Time": "01/12/2026 07:02 AM"}])
    with dbmod.session_scope() as d:
        from bkash_verifier.service import _aware
        t = _aware(d.get(dbmod.Transaction, "TIME123456").txn_time)
    assert t == datetime(2026, 12, 1, 7, 2, tzinfo=DHAKA_TZ)


def test_trx_input_is_normalised(env):
    assert verify(env, trx_id="  ab12cd34ef ").verified


def test_one_order_cannot_claim_two_transactions(env):
    with dbmod.session_scope() as d:
        upsert_rows(d, [portal_row(trx="SECOND1234")])
    assert verify(env).verified
    assert verify(env, trx_id="SECOND1234").result == "order_already_paid"


def test_stale_sync_reports_unavailable(env):
    with dbmod.session_scope() as d:
        st = d.get(dbmod.SyncState, 1)
        st.last_success_at = dbmod.utcnow() - timedelta(hours=2)
    assert verify(env, trx_id="NOPE123456").result == "service_unavailable"


def test_rate_limit_per_trx(env):
    for _ in range(env.rate_limit_failures_per_trx_per_hour):
        assert verify(env, amount="1").result == "mismatch"
    assert verify(env).result == "rate_limited"


def test_resync_never_clears_claim(env):
    assert verify(env).verified
    with dbmod.session_scope() as d:
        upsert_rows(d, [portal_row()])
    assert verify(env, order_id="O-2").result == "already_used"


def test_concurrent_claims_only_one_wins(env):
    results, barrier = [], threading.Barrier(12)

    def worker(i):
        barrier.wait()
        results.append(verify(env, order_id=f"RACE-{i}", ip=f"10.0.0.{i}").result)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(results) == 12, results
    assert results.count("verified") == 1, results
    # Losers get already_used; once 8 failures pile up on the trx, the per-trx rate limit kicks in.
    assert set(results) - {"verified"} <= {"already_used", "rate_limited"}, results


# ------------------------------------------------------------ HTTP + signing

@pytest.fixture
def client(env, monkeypatch):
    from fastapi.testclient import TestClient
    from bkash_verifier import api

    monkeypatch.setattr(api, "init_db", lambda *_: None)
    api.app.dependency_overrides[get_settings] = lambda: env
    monkeypatch.setattr(api, "get_settings", lambda: env)
    with TestClient(api.app) as c:
        yield c
    api.app.dependency_overrides.clear()


def signed(payload, secret=SECRET, ts=None, nonce=None, path="/v1/verify"):
    body = json.dumps(payload).encode()
    ts = ts or str(int(time.time()))
    nonce = nonce or secrets.token_urlsafe(24)
    msg = f"{ts}\n{nonce}\nPOST\n{path}\n{hashlib.sha256(body).hexdigest()}"
    sig = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return body, {"Content-Type": "application/json", "X-Client-Id": "site1", "X-Timestamp": ts,
                  "X-Nonce": nonce, "X-Signature": sig}


PAYLOAD = {"trx_id": "AB12CD34EF", "phone": "01941234366", "amount": "4900", "order_id": "WEB-1"}


def test_api_signed_verify(client):
    body, h = signed(PAYLOAD)
    r = client.post("/v1/verify", content=body, headers=h)
    assert r.status_code == 200 and r.json()["verified"] is True
    # replaying the exact same signed request is refused
    assert client.post("/v1/verify", content=body, headers=h).status_code == 401


def test_api_rate_limits_by_customer_ip(client, env):
    env.rate_limit_per_ip_per_10min = 3
    for i in range(3):
        body, h = signed({**PAYLOAD, "order_id": f"IP-{i}", "trx_id": "NOPE123456", "customer_ip": "9.9.9.9"})
        assert client.post("/v1/verify", content=body, headers=h).json()["result"] == "not_found"
    body, h = signed({**PAYLOAD, "order_id": "IP-x", "trx_id": "NOPE123456", "customer_ip": "9.9.9.9"})
    assert client.post("/v1/verify", content=body, headers=h).status_code == 429
    # a different shopper behind the same web server is unaffected
    body, h = signed({**PAYLOAD, "customer_ip": "8.8.8.8"})
    assert client.post("/v1/verify", content=body, headers=h).json()["verified"] is True


def test_api_rejects_bad_auth(client):
    body, h = signed(PAYLOAD, secret="x" * 40)
    assert client.post("/v1/verify", content=body, headers=h).status_code == 401
    body, h = signed(PAYLOAD, ts=str(int(time.time()) - 3600))
    assert client.post("/v1/verify", content=body, headers=h).status_code == 401
    # tampered body with a valid signature for the original body
    body, h = signed(PAYLOAD)
    tampered = json.dumps({**PAYLOAD, "amount": "1"}).encode()
    assert client.post("/v1/verify", content=tampered, headers=h).status_code == 401
    assert client.post("/v1/verify", json=PAYLOAD).status_code == 401


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True
