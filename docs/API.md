# bKash Transaction Verifier: API Reference & Implementation Guide

Your website asks this API: *"did customer X really pay amount Y with bKash TrxID Z?"* The API answers from the transactions it reads from your bKash Merchant Portal. Each TrxID can be used for **one order only, ever**.

```
 Customer ──pays──► your bKash merchant wallet
    │
    │ enters TrxID + bKash number on checkout
    ▼
 Your website (browser) ──form POST──► Your website BACKEND ──signed HTTPS──► Verifier API ──► database
                                                                                 ▲
                                    bKash Merchant Portal ──every 3 min── Monitor ┘
```

---

## Part 1: API Reference

### Base URL

| Where your website runs | Base URL |
|---|---|
| Same PC as the verifier | `http://127.0.0.1:8000` |
| Another server / hosting | Your public HTTPS URL, e.g. `https://verify.yourdomain.com` (see [Exposing the API](#2-expose-the-api-to-your-website)) |

All request and response bodies are JSON (UTF-8).

### Authentication: HMAC signature (required on `/v1/*`)

Every `/v1/*` request must carry these 4 headers:

| Header | Value |
|---|---|
| `X-Client-Id` | Your client id from `API_CLIENTS` in `.env` (e.g. `site1`) |
| `X-Timestamp` | Current Unix time in seconds, e.g. `1764556800`. Must be within ±5 minutes of the API server's clock. |
| `X-Nonce` | A fresh random string for every request: 16–128 chars of `A-Z a-z 0-9 _ -`. **Never reuse.** |
| `X-Signature` | Lowercase hex `HMAC_SHA256(secret, string_to_sign)` |

```
string_to_sign = X-Timestamp + "\n" +
                 X-Nonce     + "\n" +
                 HTTP_METHOD + "\n" +        # "POST" or "GET", uppercase
                 PATH        + "\n" +        # e.g. "/v1/verify" (no host, no query string)
                 lowercase_hex( SHA256( raw_request_body_bytes ) )   # empty body for GET → sha256("")
```

Rules:
- Sign the **exact bytes** you send. Serialize the JSON once, sign that string, and send that same string.
- **Only call this from your server.** Never put the secret in browser JavaScript, a mobile app, or HTML.
- If anything fails (wrong secret, altered body, timestamp more than 5 minutes off, reused nonce), you get `401 {"detail": "..."}`.

---

### `POST /v1/verify`: verify and claim a payment

Checks that the transaction exists, is an incoming completed payment, and matches the amount and phone. If all of that holds, it **permanently assigns the TrxID to your order**.

**Request body**

| Field | Type | Required | Notes |
|---|---|---|---|
| `trx_id` | string | yes | What the customer typed. Spaces and case are ignored (`dl168g80yk` = `DL168G80YK`). |
| `phone` | string | yes | Customer's bKash number. `01XXXXXXXXX`, `+8801…` and `8801…` are all accepted. |
| `amount` | string | yes | **The amount from your order record**, never from the form, e.g. `"4900"` or `"4900.00"`. Must match exactly to the paisa. |
| `order_id` | string | yes | Your order's id, 1–128 chars. Use the same value on retries. |
| `customer_ip` | string | recommended | The shopper's IP as your website sees it. Rate limits then apply per shopper, not to your whole web server. |

```json
{
  "trx_id": "DL168G80YK",
  "phone": "01941234366",
  "amount": "4900.00",
  "order_id": "ORD-1001",
  "customer_ip": "103.120.45.10"
}
```

**Response** (always JSON)

```json
{
  "result": "verified",
  "verified": true,
  "message": "Payment verified.",
  "transaction": {
    "trx_id": "DL168G80YK",
    "amount": "4900.00",
    "sender": "0194XXXX366",
    "type": "Payment",
    "time": "2026-12-01T01:02:00+00:00",
    "claimed_at": "2026-12-01T09:40:12.511+00:00"
  }
}
```

Only treat the payment as good if **`verified` is `true`**. Everything else is a refusal or a "try later".

**All possible `result` values**

| `result` | HTTP | Meaning | What your website should do |
|---|---|---|---|
| `verified` | 200 | Payment matches and is now locked to this order. If you repeat the same call for the same order, you get `verified` again with `"idempotent": true`. | Mark the order **paid**. |
| `not_found` | 200 | TrxID isn't in the report yet. The monitor reads the portal every few minutes. | "We haven't received this payment yet. Please wait 2–3 minutes and try again." Retry after `retry_after_seconds`. |
| `mismatch` | 200 | Amount or bKash number doesn't match. The API deliberately doesn't say which. | "The transaction details don't match this order." |
| `ineligible` | 200 | Not usable: not incoming (Debit), not Completed, or older than 72 h. | "This transaction can't be used for payment." |
| `already_used` | 200 | This TrxID was already used for a different order. | "This transaction ID has already been used." |
| `order_already_paid` | 200 | This order was already paid with a different TrxID. | Show the order as paid; check with `GET /v1/orders/{id}`. |
| `invalid_input` | 422 | Bad TrxID format, bad phone, amount ≤ 0, or no order_id. `message` says what. | Show the message and let the customer fix it. |
| `rate_limited` | 429 | Too many attempts (per shopper IP, per TrxID, or per order). Has a `Retry-After` header. | "Too many attempts, try again in 10 minutes." |
| `service_unavailable` | 503 | The monitor hasn't synced for 15+ minutes (logged out, PC off, etc.). | "Payment check is temporarily unavailable, please try again shortly." **Don't** reject the payment as fake. |

Other HTTP errors (not in the table): `401` for a bad or missing signature, and `422` with `{"detail": …}` when the body isn't valid JSON with the required fields. Treat network errors and timeouts like `service_unavailable`.

---

### `GET /v1/orders/{order_id}`: was this order paid?

Signed like any request; the body is empty, so the body hash is the SHA-256 of an empty string. Use it to show order status, or to recover after a timeout.

```json
{ "order_id": "ORD-1001", "paid": true,
  "transaction": { "trx_id": "DL168G80YK", "amount": "4900.00", "sender": "0194XXXX366",
                   "type": "Payment", "time": "…", "claimed_at": "…" } }
```
```json
{ "order_id": "ORD-1002", "paid": false }
```

> Use order ids made of `A-Z a-z 0-9 _ -` so the URL path you sign is exactly the path you send.

---

### `GET /health`: monitor freshness (public, no signature)

```json
{ "ok": true, "monitor_status": "ok", "last_sync_age_seconds": 74 }
```
Returns HTTP **200** when the last successful sync is under 15 minutes old, otherwise **503**. `monitor_status` is one of `ok`, `needs_human` (login, Cloudflare check or OTP waiting for you), `error` or `never_run`. Point an uptime monitor (e.g. UptimeRobot) at it.

---

## Part 2: Implementation Guide

### 1. Get the verifier running

1. **Create `.env`** (copy `.env.example`), then generate a secret:
   ```powershell
   .\.venv\Scripts\python.exe -m bkash_verifier.cli gen-secret
   ```
   ```ini
   BKASH_EMAIL=you@example.com
   BKASH_PASSWORD=your-portal-password
   API_CLIENTS=site1:<paste the generated secret>
   POLL_INTERVAL_SECONDS=180
   HEADLESS=false
   ```
   Put the **same** secret in your website's config as `VERIFIER_SECRET`. To give several websites access, use `site1:secretA,site2:secretB`. Orders are kept separate per client.

2. **Start both processes.** They run on the PC that is logged in to the portal:
   - `run_monitor.bat` reads the portal every 3 minutes and logs to `data\monitor.log`.
   - `run_api.bat` runs the API on `127.0.0.1:8000` and logs to `data\api.log`.

   Both restart automatically if they crash.

3. **Make them start at boot:** open Task Scheduler → *Create Task* for each `.bat`:
   - Trigger: **At log on** of your user. The monitor needs a desktop because it opens a visible browser.
   - Turn on *"Run only when user is logged on"*.
   - Settings: turn **off** "Stop the task if it runs longer than…".

   Also set Windows **Power → Sleep: Never**.

4. **Check it works:**
   ```powershell
   .\.venv\Scripts\python.exe -m bkash_verifier.cli status
   ```
   You should see `monitor: ok`.

### 2. Expose the API to your website

**If the website is on the same PC,** use `http://127.0.0.1:8000` and skip this step.

**If it's hosted elsewhere** (cPanel, VPS, etc.), the API needs a public **HTTPS** URL. The simplest option without opening router ports is a **Cloudflare Tunnel**:

```powershell
winget install Cloudflare.cloudflared
cloudflared tunnel login
cloudflared tunnel create bkash-verifier
cloudflared tunnel route dns bkash-verifier verify.yourdomain.com
cloudflared tunnel run --url http://127.0.0.1:8000 bkash-verifier
```

Then:
- Set `VERIFIER_URL=https://verify.yourdomain.com` on your website.
- Set `TRUST_PROXY_HEADERS=true` in the verifier's `.env`.
- Run the tunnel as a service: `cloudflared service install`.

Any HTTPS reverse proxy (nginx, Caddy) works as well. Never expose plain HTTP to the internet.

### 3. Checkout flow on your website

1. Customer places the order. You save it with status `pending_payment` and the exact `amount`.
2. The payment page shows:
   - your bKash merchant number,
   - the exact amount,
   - a reference (e.g. the order id),
   - a form with **TrxID** and **bKash number used to pay**.
3. Customer pays in the bKash app, then submits the form.
4. **Your backend:**
   - loads the order from your database and checks it belongs to this user and is still unpaid;
   - calls `POST /v1/verify` with the order's own amount;
   - acts on `result` as in the table above.
5. On `verified`, mark the order paid in your database. Make that update idempotent, e.g. `UPDATE orders SET status='paid', trx_id=? WHERE id=? AND status='pending_payment'`.

**UX tips**
- Put a "Check again" button next to `not_found`. Payments show up within one poll interval (3 min by default).
- Tell customers to send **exactly** the order amount. A different amount gives `mismatch`, and you'll have to handle it manually.

### 4. Backend code

Pick your stack. Each snippet is a full, working client.

#### PHP (plain PHP, WordPress, Laravel…)

```php
<?php
// config (keep out of web root / version control)
const VERIFIER_URL       = 'https://verify.yourdomain.com';
const VERIFIER_CLIENT_ID = 'site1';
const VERIFIER_SECRET    = 'paste-the-secret-here';

function verifier_call(string $method, string $path, ?array $payload = null): array
{
    $body  = $payload === null ? '' : json_encode($payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    $ts    = (string) time();
    $nonce = rtrim(strtr(base64_encode(random_bytes(24)), '+/', '-_'), '=');   // 32 url-safe chars
    $toSign = $ts . "\n" . $nonce . "\n" . strtoupper($method) . "\n" . $path . "\n" . hash('sha256', $body);
    $sig   = hash_hmac('sha256', $toSign, VERIFIER_SECRET);

    $ch = curl_init(VERIFIER_URL . $path);
    curl_setopt_array($ch, [
        CURLOPT_CUSTOMREQUEST  => strtoupper($method),
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_CONNECTTIMEOUT => 10,
        CURLOPT_TIMEOUT        => 20,
        CURLOPT_HTTPHEADER     => [
            'Content-Type: application/json',
            'X-Client-Id: ' . VERIFIER_CLIENT_ID,
            'X-Timestamp: ' . $ts,
            'X-Nonce: ' . $nonce,
            'X-Signature: ' . $sig,
        ],
    ]);
    if ($body !== '') {
        curl_setopt($ch, CURLOPT_POSTFIELDS, $body);
    }
    $raw  = curl_exec($ch);
    $http = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
    $err  = curl_error($ch);
    curl_close($ch);

    if ($raw === false) {
        return ['result' => 'service_unavailable', 'verified' => false, 'message' => 'Verifier unreachable: ' . $err];
    }
    $data = json_decode($raw, true) ?: [];
    $data['_http'] = $http;
    if ($http === 401) {
        $data['result'] = 'auth_error';           // your config is wrong - log it, don't show it
        $data['verified'] = false;
    }
    return $data;
}

// ---- checkout handler: POST /pay/bkash ----
session_start();
$order = find_order_for_user((int) $_POST['order_id'], current_user_id());   // YOUR function
if (!$order || $order['status'] !== 'pending_payment') {
    exit('Order not found or already paid.');
}

$r = verifier_call('POST', '/v1/verify', [
    'trx_id'      => trim($_POST['trx_id'] ?? ''),
    'phone'       => trim($_POST['phone'] ?? ''),
    'amount'      => number_format((float) $order['total'], 2, '.', ''),   // from DB, not the form
    'order_id'    => 'ORD-' . $order['id'],
    'customer_ip' => $_SERVER['REMOTE_ADDR'] ?? '',
]);

if (!empty($r['verified'])) {
    $pdo->prepare("UPDATE orders SET status='paid', bkash_trx_id=? WHERE id=? AND status='pending_payment'")
        ->execute([$r['transaction']['trx_id'], $order['id']]);
    redirect('/order/' . $order['id'] . '/success');
}

$messages = [
    'not_found'           => 'We have not received this payment yet. Please wait 2–3 minutes and press "Check again".',
    'mismatch'            => 'The transaction details do not match this order. Check the TrxID, bKash number and amount.',
    'ineligible'          => 'This transaction cannot be used for payment.',
    'already_used'        => 'This transaction ID has already been used.',
    'order_already_paid'  => 'This order is already paid.',
    'invalid_input'       => $r['message'] ?? 'Please check what you entered.',
    'rate_limited'        => 'Too many attempts. Please try again in 10 minutes.',
    'service_unavailable' => 'Payment check is temporarily unavailable. Please try again shortly.',
    'auth_error'          => 'Payment check is temporarily unavailable. Please try again shortly.',
];
show_payment_form($order, $messages[$r['result'] ?? 'service_unavailable'] ?? 'Unexpected error.');
```

> **Laravel:** you can use `Http::withHeaders([...])->withBody($body, 'application/json')->post(...)`, but build `$body` with `json_encode` yourself and sign that exact string. Don't pass an array, because Laravel would re-encode it differently.

#### Node.js (18+, Express / Next.js API route)

```js
import crypto from "node:crypto";

const { VERIFIER_URL, VERIFIER_CLIENT_ID, VERIFIER_SECRET } = process.env;

export async function verifierCall(method, path, payload) {
  const body = payload ? JSON.stringify(payload) : "";
  const ts = Math.floor(Date.now() / 1000).toString();
  const nonce = crypto.randomBytes(24).toString("base64url");
  const bodyHash = crypto.createHash("sha256").update(body).digest("hex");
  const sig = crypto.createHmac("sha256", VERIFIER_SECRET)
    .update(`${ts}\n${nonce}\n${method}\n${path}\n${bodyHash}`).digest("hex");
  try {
    const res = await fetch(VERIFIER_URL + path, {
      method,
      body: body || undefined,
      headers: { "Content-Type": "application/json", "X-Client-Id": VERIFIER_CLIENT_ID,
                 "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sig },
      signal: AbortSignal.timeout(20000),
    });
    const data = await res.json().catch(() => ({}));
    return { _http: res.status, ...data };
  } catch (e) {
    return { result: "service_unavailable", verified: false, message: String(e) };
  }
}

// Express route
app.post("/pay/bkash", async (req, res) => {
  const order = await db.orders.findOwnedPending(req.body.order_id, req.user.id); // YOUR code
  if (!order) return res.status(404).send("Order not found or already paid");

  const r = await verifierCall("POST", "/v1/verify", {
    trx_id: String(req.body.trx_id || "").trim(),
    phone: String(req.body.phone || "").trim(),
    amount: order.total.toFixed(2),          // from DB
    order_id: `ORD-${order.id}`,
    customer_ip: req.ip,
  });

  if (r.verified) {
    await db.orders.markPaidIfPending(order.id, r.transaction.trx_id);
    return res.redirect(`/order/${order.id}/success`);
  }
  res.render("pay", { order, error: r.message, retryAfter: r.retry_after_seconds });
});
```

#### Python (Django / Flask / FastAPI)

[`client_example.py`](../client_example.py) in this repo has a working `signed_post()`. Copy it and add `customer_ip` to the payload.

#### Checking an order's status (any language)

```php
$r = verifier_call('GET', '/v1/orders/ORD-1001');   // ['order_id'=>..., 'paid'=>true|false, ...]
```

### 5. Security checklist

- [ ] The secret lives only on your web server, in config or env, not in git, HTML or JS.
- [ ] `amount` comes from **your order record**, never from the customer's form.
- [ ] `order_id` is checked to belong to the logged-in customer and still be unpaid before calling.
- [ ] You trust only `verified === true`. Every other result, network errors included, means not paid.
- [ ] Marking paid is idempotent (`… WHERE status='pending_payment'`).
- [ ] You send `customer_ip`.
- [ ] The API is reachable only over HTTPS, or on localhost.
- [ ] Your web server's clock is correct (NTP), because signatures expire after 5 minutes.

What the verifier itself guarantees (covered by its automated tests):
- One TrxID can be claimed by one order only. Of 12 simultaneous requests for one TrxID, exactly one wins.
- One order can't claim two TrxIDs.
- Only incoming (`Credit`), `Completed` transactions from the last 72 h are accepted.
- Amount must match exactly, and the sender's number must match the digits bKash shows (first 4 + last 3).
- Requests are signed; replays and altered requests are rejected.
- Brute-force attempts are rate-limited, and every attempt is logged.

### 6. Testing before going live

1. With the verifier running, call it from your web server once to confirm the signature works. A made-up TrxID like `TEST000000` should return `not_found`, not `401`.
2. Make a real **small payment** (e.g. ৳10) to your merchant number from another bKash account.
3. Wait one poll (≤ 3 min) and run:
   ```powershell
   .\.venv\Scripts\python.exe -m bkash_verifier.cli show <TrxID>
   ```
   It should show `flow Credit`, `status Completed`.
4. Create a ৳10 test order on your site and submit that TrxID and phone. You should get `verified`.
5. Submit the same TrxID on another test order. You should get `already_used`.
6. Undo the test claim if you like:
   ```powershell
   .\.venv\Scripts\python.exe -m bkash_verifier.cli release <TrxID>
   ```

> If your real customer payments show a different **Transaction Type** than you expect (e.g. `Payment` vs `Send Money`), you can restrict it with `ACCEPTED_TYPES=Payment` in `.env`.

### 7. Operations & troubleshooting

| Symptom | Cause / fix |
|---|---|
| Everything returns `service_unavailable`; `/health` is 503 | Monitor not syncing. Run `cli status`. `needs_human` means look at the monitor's browser window and finish the login, Cloudflare check or OTP. |
| Telegram alerts | Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` to get pinged when the monitor needs you. |
| Always `401` | Wrong secret or client id, server clock off, reused nonce, or you changed the body after signing it (frameworks re-encoding JSON is the usual culprit). |
| Customer paid but gets `mismatch` | Wrong number or amount. Check with `cli show <TrxID>` and `cli attempts`. If it's genuine, mark the order paid manually. |
| An order was cancelled and the TrxID must be reusable | `cli release <TrxID>` |
| Payment right before midnight not found | Known limit: the monitor reads the "Today" view, with a last poll at 23:59:30. Check that TrxID manually in the portal. |

Admin commands:
```powershell
.\.venv\Scripts\python.exe -m bkash_verifier.cli status
.\.venv\Scripts\python.exe -m bkash_verifier.cli show DL168G80YK
.\.venv\Scripts\python.exe -m bkash_verifier.cli attempts -n 50
.\.venv\Scripts\python.exe -m bkash_verifier.cli release DL168G80YK
```
