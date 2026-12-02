# bKash Transaction Verifier

> **Website integration:** see [docs/API.md](docs/API.md) (API reference, PHP/Node code, deployment).

Two processes sharing one database:

| Process | What it does |
|---|---|
| `python -m bkash_verifier.monitor` | SeleniumBase **CDP-mode** browser with a persistent profile. Every `POLL_INTERVAL_SECONDS` it opens *Reports → Detailed Report* (Today), sets 25 rows/page, reads every page, upserts rows by TrxID. Logs back in from `.env` if the session expired. |
| `uvicorn bkash_verifier.api:app` | HMAC-signed API your website's **backend** calls with `{trx_id, phone, amount, order_id}`. Claims each TrxID exactly once. |

## Setup

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python -m bkash_verifier.cli gen-secret     # paste into API_CLIENTS=site1:<secret>
```

Fill `BKASH_EMAIL` / `BKASH_PASSWORD` in `.env` (optional - without them the monitor asks you to log in manually).

## Run

```powershell
python -m bkash_verifier.monitor --once      # first run: watch the window, finish any login/Cloudflare check yourself
python -m bkash_verifier.monitor             # then leave it running
uvicorn bkash_verifier.api:app --host 127.0.0.1 --port 8000
```

### Login behaviour
* The browser profile lives in `data/browser-profile`, so a login normally survives restarts.
* Logged out → fills email + password and clicks **Log In** (max `MAX_AUTO_LOGINS_PER_HOUR`, default 2; a wrong-password message stops auto-login entirely so the account is not locked).
* **Cloudflare check / OTP → it does not solve them.** It sends an alert (log + Telegram if configured) and waits up to `HUMAN_WAIT_MINUTES` for you to finish it in the visible window. So keep `HEADLESS=false`.
* While the monitor can't sync, `/verify` returns `service_unavailable` (not "fake") once data is older than `STALE_SYNC_SECONDS`.

## API

`POST /v1/verify` (signed)
```json
{"trx_id": "DL168G80YK", "phone": "01941234366", "amount": "4900", "order_id": "ORDER-1001"}
```
Response `result` is one of:

| result | meaning | website should |
|---|---|---|
| `verified` | matched and now claimed by this order (`idempotent: true` on repeats) | mark order paid |
| `not_found` | not in the report yet | ask user to wait, retry after `retry_after_seconds` |
| `mismatch` | amount or sender doesn't match (deliberately not saying which) | reject |
| `ineligible` | not an incoming, completed, recent payment | reject |
| `already_used` | claimed by another order | reject |
| `order_already_paid` | this order already claimed a different TrxID | show existing payment |
| `rate_limited` / `service_unavailable` | 429 / 503 | retry later |

`GET /v1/orders/{order_id}` (signed) - whether an order is paid. `GET /health` - public, monitor freshness only.

### Signing (backend only)
```
X-Client-Id, X-Timestamp (unix s), X-Nonce (16-128 chars [A-Za-z0-9_-]), X-Signature =
hex(HMAC_SHA256(secret, "{ts}\n{nonce}\nPOST\n/v1/verify\n{sha256_hex(raw_body)}"))
```
See `client_example.py`. Requests older than 5 min, reused nonces, or altered bodies are rejected.

## Why it can't be gamed
* **Atomic one-time claim**: `UPDATE … WHERE trx_id=? AND claimed_order_id IS NULL` - with 12 simultaneous requests for one TrxID exactly one wins (tested).
* Unique index on `(client, order_id)` - one order can't be paid with two TrxIDs.
* Only `Credit` + `Completed` + age ≤ `MAX_TXN_AGE_HOURS` rows are accepted; debits/refunds can't be used.
* Amount must match exactly (integer paisa). **Send the amount from your order record, never from the customer's form.**
* Phone: the portal masks the sender (`0194XXXX366`), so the first 4 + last 3 digits are matched. Amount + TrxID + those digits together are what make it strong.
* Rate limits per IP, per TrxID failures (8/h), per order. Every attempt is logged (`cli attempts`).
* The monitor never overwrites claim fields when it re-syncs.

## Admin
```powershell
python -m bkash_verifier.cli status
python -m bkash_verifier.cli show DL168G80YK
python -m bkash_verifier.cli release DL168G80YK    # undo a claim (cancelled order)
python -m bkash_verifier.cli attempts -n 50
```

## Known limits
* Reads the **Today** view only, plus a forced poll at 23:59:30 (Dhaka). A payment made in the last ~30 s before midnight may be missed.
* Depends on the portal's page layout (`table.mr-table`, header names, `select.options-list`, "Next" button). If bKash redesigns the page, update the JS snippets in `monitor.py`.
* For a source that doesn't depend on a browser at all, ask bKash for Payment Gateway API access (Search Transaction); only `monitor.py` would change.
