"""Optional webhook notifier for high-value operational events."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger("tvagent.notify")


class Notifier:
    """Fire-and-forget webhook delivery for critical tvagent events.

    Disabled whenever ``TVAGENT_WEBHOOK_URL`` is empty. Deduplicates noisy
    events like repeated ``update.available`` sweeps for the same version.
    """

    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._sent_keys: set[str] = set()
        self._client: httpx.AsyncClient | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._s.webhook_url.strip())

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict[str, Any] = {"timeout": 8.0, "follow_redirects": True}
            if self._s.http_proxy.strip():
                kwargs["proxy"] = self._s.http_proxy.strip()
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

    async def notify(
        self,
        event: str,
        title: str,
        message: str,
        *,
        data: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> bool:
        url = self._s.webhook_url.strip()
        if not url:
            return False
        if dedupe_key and dedupe_key in self._sent_keys:
            return False

        payload = {
            "source": "tvagent",
            "event": event,
            "title": title,
            "message": message,
            "ts": time.time(),
            "data": data or {},
        }
        try:
            resp = await self._http().post(url, json=payload)
            resp.raise_for_status()
            if dedupe_key:
                # Record dedupe key only after successful delivery so transient
                # network failures remain retryable.
                self._sent_keys.add(dedupe_key)
                if len(self._sent_keys) > 256:
                    self._sent_keys.clear()
                    self._sent_keys.add(dedupe_key)
            return True
        except Exception as exc:  # noqa: BLE001 - notification must never crash caller
            log.warning("webhook delivery for %s failed: %s", event, exc)
            return False
