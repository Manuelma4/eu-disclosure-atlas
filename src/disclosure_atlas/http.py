"""Polite HTTP client: identifies the project, rate-limits per host, retries transient errors."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from . import __version__

USER_AGENT = f"eu-disclosure-atlas/{__version__} (+https://github.com/Manuelma4/eu-disclosure-atlas)"
_RETRY_STATUS = {429, 500, 502, 503, 504}


def _retry_delay(value: str, fallback: float) -> float:
    """Interpret the delay-seconds and HTTP-date forms from RFC 9110 §10.2.3."""
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0, when.timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        return fallback


class PoliteClient:
    def __init__(self, min_interval: float = 1.0, timeout: float = 90.0, retries: int = 4,
                 *, max_retry_wait: float = 60.0) -> None:
        """Bound each retry delay. Surface an error if retrying would require a longer wait."""
        if not math.isfinite(max_retry_wait) or max_retry_wait < 0:
            raise ValueError("max_retry_wait must be finite and nonnegative")
        self.min_interval = min_interval
        self.retries = retries
        self.max_retry_wait = max_retry_wait
        self._client = httpx.Client(
            timeout=timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        self._last_request: dict[str, float] = {}

    def get(self, url: str, params: Mapping[str, Any] | None = None) -> httpx.Response:
        return self.request("GET", url, params=params)

    def post(self, url: str, data: Mapping[str, Any] | None = None) -> httpx.Response:
        """Form POST (some registers are stateful search forms); cookies persist across calls."""
        return self.request("POST", url, data=data)

    def post_json(self, url: str, payload: Any, headers: Mapping[str, str] | None = None) -> httpx.Response:
        """JSON POST (batch lookup APIs such as OpenFIGI)."""
        return self.request("POST", url, json=payload, headers=headers)

    def request(
        self,
        method: str,
        url: str,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        host = httpx.URL(url).host
        for attempt in range(self.retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last_request.get(host, 0.0))
            if wait > 0:
                time.sleep(wait)
            try:
                response = self._client.request(method, url, params=params, data=data, json=json, headers=headers)
            except httpx.TransportError:
                delay = 2**attempt
                if attempt == self.retries or delay > self.max_retry_wait:
                    raise
                time.sleep(delay)
                continue
            finally:
                self._last_request[host] = time.monotonic()
            if response.status_code in _RETRY_STATUS and attempt < self.retries:
                retry_after = response.headers.get("Retry-After", "")
                delay = _retry_delay(retry_after, 2**attempt)
                if delay <= self.max_retry_wait:
                    if delay:
                        time.sleep(delay)
                    continue
            response.raise_for_status()
            return response
        raise RuntimeError("unreachable")

    def close(self) -> None:
        self._client.close()
