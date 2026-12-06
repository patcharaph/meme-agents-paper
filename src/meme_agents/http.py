"""Polite HTTP client: per-host rate limit, retry/backoff on 429 and 5xx, short TTL cache for GETs."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable

import httpx

log = logging.getLogger(__name__)


_URL_RX = re.compile(r"(?P<base>[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s?#'\"]+)[^\s'\"<>]*")
_KEYVAL_RX = re.compile(r"(?i)(api[-_]?key|apikey|token|secret|password|auth)(\s*[=:]\s*)[^\s&'\",;]+")


def redact(text: object) -> str:
    """Strip path/query from every URL (RPC providers put keys there) and mask key=value secrets."""
    s = str(text)
    s = _URL_RX.sub(lambda m: m.group("base") + "/<redacted>" if m.group(0) != m.group("base") else m.group(0), s)
    return _KEYVAL_RX.sub(lambda m: m.group(1) + m.group(2) + "<redacted>", s)


class SourceError(RuntimeError):
    """A data source is down, rate-limited past our retries, or returned garbage. Callers skip the round.

    The message is always redacted, so it is safe to log, alert and store.
    """

    def __init__(self, message: object = ""):
        super().__init__(redact(message))


class RateLimiter:
    """Simple minimum-interval limiter (requests per second)."""

    def __init__(self, per_second: float, sleep: Callable[[float], None] = time.sleep, clock=time.monotonic):
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self._next = 0.0
        self._lock = threading.Lock()
        self._sleep = sleep
        self._clock = clock

    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            wait = self._next - now
            self._next = max(now, self._next) + self.interval
        if wait > 0:
            self._sleep(wait)


class ApiClient:
    def __init__(
        self,
        base_url: str,
        per_second: float,
        cache_ttl_s: float = 0,
        headers: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 3,
        backoff_s: float = 2.0,
        timeout_s: float = 15.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.limiter = RateLimiter(per_second, sleep=sleep)
        self.cache_ttl_s = cache_ttl_s
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self._sleep = sleep
        self._cache: dict[str, tuple[float, Any]] = {}
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"User-Agent": "meme-agents-demo/0.1", **(headers or {})},
            timeout=timeout_s,
            transport=transport,
        )

    def get_json(self, path: str, params: dict | None = None, use_cache: bool = True) -> Any:
        key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        if use_cache and self.cache_ttl_s > 0:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < self.cache_ttl_s:
                return hit[1]
        data = self._request("GET", path, params=params)
        if use_cache and self.cache_ttl_s > 0:
            self._cache[key] = (time.monotonic(), data)
        return data

    def post_json(self, path: str, body: dict, headers: dict | None = None) -> Any:
        return self._request("POST", path, json=body, headers=headers)

    def _request(self, method: str, path: str, **kw) -> Any:
        last: str = ""
        for attempt in range(self.max_retries + 1):
            self.limiter.acquire()
            try:
                resp = self._client.request(method, path, **kw)
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}: {e}"
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    last = f"HTTP {resp.status_code}"
                    retry_after = _retry_after(resp)
                    if attempt < self.max_retries:
                        delay = retry_after if retry_after is not None else self.backoff_s * (2**attempt)
                        log.warning("%s %s%s -> %s, retry in %.1fs", method, self.base_url, path, last, delay)
                        self._sleep(min(delay, 60))
                        continue
                elif resp.status_code >= 400:
                    raise SourceError(f"{method} {self.base_url}{path}: HTTP {resp.status_code} {resp.text[:200]}")
                else:
                    try:
                        return resp.json()
                    except ValueError as e:
                        raise SourceError(f"{method} {self.base_url}{path}: invalid JSON") from e
            if attempt < self.max_retries:
                self._sleep(self.backoff_s * (2**attempt))
        raise SourceError(f"{method} {self.base_url}{path} failed after retries: {last}")

    def close(self) -> None:
        self._client.close()


def _retry_after(resp: httpx.Response) -> float | None:
    ra = resp.headers.get("retry-after")
    if ra:
        try:
            return float(ra)
        except ValueError:
            return None
    reset = resp.headers.get("x-ratelimit-reset")  # Jupiter: unix seconds
    if reset:
        try:
            return max(0.0, float(reset) - time.time())
        except ValueError:
            return None
    return None
