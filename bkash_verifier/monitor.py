"""
Polls the bKash Merchant Portal "Detailed Report" with a SeleniumBase CDP-mode browser and stores rows.

It behaves like a normal user's browser:
  * a persistent profile, so you stay logged in between runs;
  * if logged out, it fills in your email/password from .env and presses "Log In";
  * if Cloudflare shows a check, or bKash asks for an OTP, it does NOT try to solve it. It alerts you
    and waits for you to finish it in the visible browser window, then carries on.

Run:  python -m bkash_verifier.monitor            (loop forever)
      python -m bkash_verifier.monitor --once     (single poll, for testing)
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import signal
import time
from collections import deque
from datetime import datetime, timedelta

from .config import DHAKA_TZ, Settings, get_settings
from .db import init_db, session_scope
from .notify import Notifier
from .service import record_sync, upsert_rows

log = logging.getLogger("bkash.monitor")

PAGE_SIZE = 25

# ---------------------------------------------------------------- page scripts

JS_STATE = r"""
(() => {
  const body = (document.body && document.body.innerText) || '';
  const hasPw = !!document.querySelector('input[type=password]');
  if (/just a moment/i.test(document.title) ||
      document.querySelector('#challenge-form, #cf-challenge-running, #challenge-stage') ||
      (!hasPw && /verify you are human|checking your browser|checking if the site connection is secure/i.test(body)))
    return 'challenge';
  if (document.querySelector('table.mr-table')) return 'report';
  if (hasPw) return 'login';
  if (/\bOTP\b|verification code|one[- ]time/i.test(body) && document.querySelector('input')) return 'otp';
  if (location.pathname.startsWith('/login')) return 'login';
  return 'other';
})()
"""

JS_TAG_LOGIN = r"""
(() => {
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const ins = [...document.querySelectorAll('input')].filter(vis);
  const pw = ins.find(i => i.type === 'password');
  const attrs = i => [i.name, i.id, i.placeholder, i.getAttribute('autocomplete'), i.getAttribute('aria-label')].join(' ');
  const em = ins.find(i => i.type === 'email' || /mail|user/i.test(attrs(i)))
          || ins.find(i => i !== pw && (i.type === 'text' || i.type === ''));
  const btn = [...document.querySelectorAll('button, input[type=submit]')].filter(vis)
          .find(b => /log\s*in|sign\s*in/i.test(b.innerText || b.value || ''));
  document.querySelectorAll('[data-bkv]').forEach(e => e.removeAttribute('data-bkv'));
  if (em) em.setAttribute('data-bkv', 'email');
  if (pw) pw.setAttribute('data-bkv', 'password');
  if (btn) btn.setAttribute('data-bkv', 'login');
  const turnstile = !!document.querySelector('iframe[src*="challenges.cloudflare.com"], .cf-turnstile, input[name="cf-turnstile-response"]');
  return JSON.stringify({email: !!em, password: !!pw, button: !!btn, turnstile});
})()
"""

# True when there is no Turnstile widget, or Cloudflare has already issued its token (passed on its own or by you).
JS_TURNSTILE_DONE = r"""
(() => {
  const i = document.querySelector('input[name="cf-turnstile-response"]');
  const w = document.querySelector('iframe[src*="challenges.cloudflare.com"], .cf-turnstile');
  if (!i && !w) return true;
  return !!(i && i.value);
})()
"""

JS_LOGIN_ERROR = r"""
(() => {
  const t = (document.body && document.body.innerText) || '';
  const m = t.match(/[^\n]*(invalid|incorrect|wrong|locked|blocked|failed)[^\n]*/i);
  return m ? m[0].slice(0, 200) : '';
})()
"""

JS_EXTRACT = r"""
(() => {
  const t = document.querySelector('table.mr-table');
  if (!t) return JSON.stringify(null);
  const h = [...t.querySelectorAll('thead th')].map(x => x.innerText.trim());
  const rows = [...t.querySelectorAll('tbody tr')].map(tr => {
    const c = [...tr.children].map(td => td.innerText.trim());
    const o = {};
    h.forEach((k, i) => { if (k) o[k] = c[i] ?? ''; });
    return o;
  }).filter(o => o['Transaction ID']);
  return JSON.stringify(rows);
})()
"""

JS_PAGE_SIZE = r"""
(() => {
  const s = document.querySelector('select.options-list');
  if (!s) return 'none';
  const o = [...s.options].find(o => o.text.trim() === '%d' || o.value === '%d');
  if (!o) return 'no-option';
  if (s.value === o.value) return 'already';
  s.value = o.value;
  s.dispatchEvent(new Event('input', {bubbles: true}));
  s.dispatchEvent(new Event('change', {bubbles: true}));
  return 'set';
})()
""" % (PAGE_SIZE, PAGE_SIZE)

JS_NEXT = r"""
(() => {
  const b = [...document.querySelectorAll('button')].find(b => /^\s*Next\b/.test(b.innerText || ''));
  if (!b) return 'none';
  if (b.disabled || b.getAttribute('aria-disabled') === 'true') return 'disabled';
  b.click();
  return 'clicked';
})()
"""


# ---------------------------------------------------------------- errors

class HumanActionRequired(Exception):
    """Something only a person should do (Cloudflare check, OTP, wrong password, no credentials)."""


class PortalError(Exception):
    pass


# ---------------------------------------------------------------- portal driver

class BkashPortal:
    def __init__(self, settings: Settings, notifier: Notifier):
        self.s = settings
        self.n = notifier
        self.sb = None
        self.login_url = settings.portal_base_url.rstrip("/") + "/login"
        self.report_url = settings.portal_base_url.rstrip("/") + "/reports/detailed-reports"
        self._login_times: deque[float] = deque()

    # -- lifecycle
    def start(self) -> None:
        from seleniumbase import sb_cdp

        self.s.profile_dir.mkdir(parents=True, exist_ok=True)
        kwargs = {"user_data_dir": str(self.s.profile_dir), "headless": self.s.headless}
        if self.s.browser_executable_path:
            kwargs["browser_executable_path"] = self.s.browser_executable_path
        log.info("starting browser (profile=%s, headless=%s)", self.s.profile_dir, self.s.headless)
        self.sb = sb_cdp.Chrome(self.report_url, **kwargs)
        self.sb.sleep(3)

    def stop(self) -> None:
        if self.sb is not None:
            try:
                self.sb.quit()
            except Exception:
                log.debug("browser quit failed", exc_info=True)
            self.sb = None

    def restart(self) -> None:
        self.stop()
        time.sleep(3)
        self.start()

    # -- helpers
    def _eval(self, js: str):
        return self.sb.evaluate(js)

    def state(self) -> str:
        try:
            return str(self._eval(JS_STATE))
        except Exception:
            return "other"

    def _wait_state(self, wanted: set[str], timeout: float) -> str:
        end = time.monotonic() + timeout
        st = self.state()
        while st not in wanted and time.monotonic() < end:
            time.sleep(1)
            st = self.state()
        return st

    def _open_report(self) -> str:
        self.sb.open(self.report_url)
        return self._wait_state({"report", "login", "challenge", "otp"}, self.s.page_load_timeout)

    # -- session handling
    def ensure_on_report(self) -> None:
        st = self._open_report()
        if st == "report":
            return
        if st == "challenge":
            self._wait_for_human("Cloudflare check is showing in the monitor's browser window. Please complete it.")
        elif st == "otp":
            self._wait_for_human("bKash is asking for an OTP in the monitor's browser window. Please enter it.")
        elif st == "login":
            self._login()
        else:
            raise PortalError(f"unexpected page state '{st}' at {self.sb.get_current_url()}")
        if self._open_report() != "report":
            raise PortalError("still not on the report page after login")
        self.n.clear("session")

    def _login(self) -> None:
        s = self.s
        if not (s.bkash_email and s.bkash_password):
            self._wait_for_human("Portal is logged out and no BKASH_EMAIL/BKASH_PASSWORD is set. Please log in in the monitor's browser window.")
            return

        now = time.monotonic()
        while self._login_times and now - self._login_times[0] > 3600:
            self._login_times.popleft()
        if len(self._login_times) >= s.max_auto_logins_per_hour:
            self._wait_for_human("Auto-login limit reached for this hour. Please log in manually in the monitor's browser window.")
            return
        self._login_times.append(now)

        if "/login" not in (self.sb.get_current_url() or ""):
            self.sb.open(self.login_url)
        self._wait_state({"login", "challenge"}, s.page_load_timeout)
        tags = json.loads(self._eval(JS_TAG_LOGIN))
        if not (tags["email"] and tags["password"] and tags["button"]):
            raise PortalError(f"login form not recognised: {tags}")

        log.info("logged out - signing in with credentials from .env")
        self.sb.type('[data-bkv="email"]', s.bkash_email)
        self.sb.sleep(0.4)
        self.sb.type('[data-bkv="password"]', s.bkash_password.get_secret_value())
        self.sb.sleep(0.6)

        if tags["turnstile"] and not self._eval(JS_TURNSTILE_DONE):
            # Give Cloudflare a moment to pass on its own; otherwise a person has to do it.
            end = time.monotonic() + 20
            while time.monotonic() < end and not self._eval(JS_TURNSTILE_DONE):
                time.sleep(1)
            if not self._eval(JS_TURNSTILE_DONE):
                self._wait_for_human(
                    "Login page shows a Cloudflare check. Email/password are filled in - please complete the check "
                    "and press Log In in the monitor's browser window.")
                return

        self.sb.click('[data-bkv="login"]')
        st = self._wait_state({"report", "other", "otp", "challenge"}, s.page_load_timeout)
        if st == "login":
            err = self._eval(JS_LOGIN_ERROR) or "still on login page"
            # Don't keep retrying a bad password (account lock risk) - hand over to a person.
            self._login_times.extend([time.monotonic()] * s.max_auto_logins_per_hour)
            self._wait_for_human(f"Auto-login failed ({err}). Please log in manually in the monitor's browser window.")
        elif st in ("otp", "challenge"):
            self._wait_for_human("bKash needs an OTP / security check after login. Please finish it in the monitor's browser window.")
        else:
            log.info("login succeeded")

    def _wait_for_human(self, message: str) -> None:
        if self.s.headless:
            self.n.alert("session", message + " (Browser is headless - set HEADLESS=false so you can do this.)")
            raise HumanActionRequired(message)
        self.n.alert("session", message)
        end = time.monotonic() + self.s.human_wait_minutes * 60
        while time.monotonic() < end:
            time.sleep(10)
            st = self.state()
            if st == "report":
                return
            if st == "other":  # logged in, landed on dashboard
                if self._open_report() == "report":
                    return
        raise HumanActionRequired(f"Timed out waiting: {message}")

    # -- scraping
    def _extract(self) -> list[dict]:
        return json.loads(self._eval(JS_EXTRACT)) or []

    def _wait_rows_stable(self, timeout: float = 20) -> list[dict]:
        """The table is filled by an async API call; wait until its content stops changing."""
        end = time.monotonic() + timeout
        prev = None
        time.sleep(1.5)
        while time.monotonic() < end:
            cur = self._extract()
            if cur == prev:
                return cur
            prev = cur
            time.sleep(1.2)
        return prev or []

    def fetch_today(self) -> list[dict]:
        self.ensure_on_report()
        rows = self._wait_rows_stable()
        if self._eval(JS_PAGE_SIZE) == "set":
            rows = self._wait_rows_stable()

        out = list(rows)
        for _ in range(self.s.max_pages_per_poll - 1):
            if len(rows) < PAGE_SIZE:
                break
            first = rows[0]["Transaction ID"] if rows else None
            if self._eval(JS_NEXT) != "clicked":
                break
            end = time.monotonic() + 20
            while time.monotonic() < end:
                time.sleep(1)
                cur = self._extract()
                if cur and cur[0]["Transaction ID"] != first:
                    break
            rows = self._wait_rows_stable(10)
            if not rows or rows[0]["Transaction ID"] == first:
                log.warning("pagination did not advance; stopping at %d rows", len(out))
                break
            out.extend(rows)
        return out


# ---------------------------------------------------------------- loop

def _next_run(interval: int, jitter: int) -> datetime:
    """Next poll time. If that would skip past midnight (Dhaka), poll at 23:59:30 first so the 'Today'
    report doesn't lose the last transactions of the day."""
    now = datetime.now(DHAKA_TZ)
    nxt = now + timedelta(seconds=interval + random.uniform(-jitter, jitter))
    last_call = now.replace(hour=23, minute=59, second=30, microsecond=0)
    if now < last_call < nxt:
        return last_call
    return nxt


def run(once: bool = False) -> None:
    s = get_settings()
    init_db(s.database_url)
    notifier = Notifier(s)
    portal = BkashPortal(s, notifier)

    stopping = False

    def _stop(*_):
        nonlocal stopping
        stopping = True
        log.info("stopping after current step...")

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    portal.start()
    errors = 0
    try:
        while not stopping:
            started = time.monotonic()
            try:
                rows = portal.fetch_today()
                with session_scope() as db:
                    seen, new = upsert_rows(db, rows)
                    record_sync(db, ok=True, status="ok", seen=seen, new=new)
                log.info("sync ok: %d rows on report, %d new (%.1fs)", seen, new, time.monotonic() - started)
                errors = 0
                notifier.clear("errors")
            except HumanActionRequired as e:
                with session_scope() as db:
                    record_sync(db, ok=False, status="needs_human", error=str(e))
            except Exception as e:
                errors += 1
                log.exception("sync failed (%d in a row)", errors)
                with session_scope() as db:
                    record_sync(db, ok=False, status="error", error=f"{type(e).__name__}: {e}")
                if errors >= s.restart_browser_after_errors:
                    notifier.alert("errors", f"{errors} sync failures in a row; restarting browser. Last: {e}")
                    try:
                        portal.restart()
                    except Exception:
                        log.exception("browser restart failed")
                    errors = 0

            if once:
                break
            wake = _next_run(s.poll_interval_seconds, s.poll_jitter_seconds)
            log.info("next poll at %s", wake.strftime("%H:%M:%S"))
            while not stopping and datetime.now(DHAKA_TZ) < wake:
                time.sleep(1)
    finally:
        portal.stop()


def main() -> None:
    p = argparse.ArgumentParser(description="bKash merchant portal transaction monitor")
    p.add_argument("--once", action="store_true", help="poll once and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # SeleniumBase logs harmless tracebacks when the browser closes.
    for noisy in ("uc.connection", "seleniumbase.undetected.cdp_driver.browser"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    run(once=a.once)


if __name__ == "__main__":
    main()
