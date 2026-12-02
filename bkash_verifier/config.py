from __future__ import annotations

from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Bangladesh has no DST, so a fixed offset avoids needing the tzdata package on Windows.
DHAKA_TZ = timezone(timedelta(hours=6), name="Asia/Dhaka")

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # --- Storage ---
    database_url: str = f"sqlite:///{(BASE_DIR / 'data' / 'bkash.db').as_posix()}"

    # --- Portal / monitor ---
    portal_base_url: str = "https://merchantportal.bkash.com"
    bkash_email: str | None = None
    bkash_password: SecretStr | None = None
    profile_dir: Path = BASE_DIR / "data" / "browser-profile"
    # Optional: path to brave.exe / chrome.exe. Empty = SeleniumBase picks Chrome.
    browser_executable_path: str | None = None
    headless: bool = False
    poll_interval_seconds: int = Field(180, ge=60)
    poll_jitter_seconds: int = Field(20, ge=0)
    max_pages_per_poll: int = Field(20, ge=1)
    page_load_timeout: int = 45
    # How long to wait for you to finish a login / Cloudflare check / OTP in the visible window.
    human_wait_minutes: int = 30
    # Cap automatic login attempts so a wrong password can't lock the account.
    max_auto_logins_per_hour: int = 2
    restart_browser_after_errors: int = 3

    # --- Verification rules ---
    accepted_flows: str = "Credit"
    # Comma list of accepted "Transaction Type" values; empty = any type.
    accepted_types: str = ""
    accepted_statuses: str = "Completed"
    max_txn_age_hours: int = 72
    # If the last successful sync is older than this, /verify answers "service_unavailable"
    # instead of a misleading "not_found".
    stale_sync_seconds: int = 900

    # --- API security ---
    # "site1:long-random-secret,site2:another-secret"
    api_clients: str = ""
    signature_max_skew_seconds: int = 300
    trust_proxy_headers: bool = False
    rate_limit_per_ip_per_10min: int = 60
    rate_limit_failures_per_trx_per_hour: int = 8
    rate_limit_per_order_per_hour: int = 20

    # --- Notifications (optional) ---
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    @staticmethod
    def _csv(value: str) -> set[str]:
        return {v.strip().lower() for v in value.split(",") if v.strip()}

    @property
    def accepted_flow_set(self) -> set[str]:
        return self._csv(self.accepted_flows)

    @property
    def accepted_type_set(self) -> set[str]:
        return self._csv(self.accepted_types)

    @property
    def accepted_status_set(self) -> set[str]:
        return self._csv(self.accepted_statuses)

    @property
    def api_client_secrets(self) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for pair in self.api_clients.split(","):
            if ":" not in pair:
                continue
            cid, secret = pair.split(":", 1)
            cid, secret = cid.strip(), secret.strip()
            if cid and len(secret) >= 32:
                out[cid] = secret.encode()
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()
