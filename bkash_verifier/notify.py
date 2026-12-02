from __future__ import annotations

import logging
import time

import httpx

from .config import Settings

log = logging.getLogger("bkash.notify")


class Notifier:
    """Logs every alert; also sends to Telegram if configured. Repeats of the same alert are throttled."""

    def __init__(self, settings: Settings, repeat_after_seconds: int = 1800):
        self.s = settings
        self.repeat_after = repeat_after_seconds
        self._last: dict[str, float] = {}

    def alert(self, key: str, text: str) -> None:
        log.warning("ALERT [%s] %s", key, text)
        now = time.monotonic()
        if now - self._last.get(key, -1e9) < self.repeat_after:
            return
        self._last[key] = now
        self._telegram(f"bKash monitor: {text}")

    def clear(self, key: str) -> None:
        if self._last.pop(key, None) is not None:
            self._telegram(f"bKash monitor: resolved ({key})")

    def _telegram(self, text: str) -> None:
        if not (self.s.telegram_bot_token and self.s.telegram_chat_id):
            return
        try:
            httpx.post(
                f"https://api.telegram.org/bot{self.s.telegram_bot_token.get_secret_value()}/sendMessage",
                json={"chat_id": self.s.telegram_chat_id, "text": text},
                timeout=10,
            )
        except Exception as e:  # never let alerting crash the monitor
            log.error("telegram send failed: %s", e)
