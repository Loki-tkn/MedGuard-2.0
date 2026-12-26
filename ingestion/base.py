"""Shared HTTP, retry, rate-limit and adapter base for ingestion."""
import logging
import time

import requests

logger = logging.getLogger("medguard.ingestion")


class FetchError(Exception):
    """Raised when an official source cannot be fetched reliably."""


class HttpClient:
    """Small HTTP client with rate limiting, timeout and retry backoff."""

    def __init__(
        self,
        min_interval: float = 0.0,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        session=None,
        sleep=None,
        clock=None,
    ):
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.session = session or requests.Session()
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._last_request = None

    def _wait_for_rate_limit(self):
        if self.min_interval <= 0:
            return
        now = self._clock()
        if self._last_request is not None:
            wait = self.min_interval - (now - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def request(self, method, url, *, params=None, json_body=None, headers=None, timeout=None):
        """Return the response. Retry on network errors, 429 and 5xx.

        404 is returned as-is, because openFDA uses it for "no results".
        Other 4xx responses raise FetchError.
        """
        use_timeout = timeout or self.timeout
        last_error = None
        for attempt in range(self.max_retries + 1):
            self._wait_for_rate_limit()
            try:
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=use_timeout,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    self._sleep(self.backoff_base * (2 ** attempt))
                    continue
                raise FetchError(f"Request failed for {url}: {exc}") from exc

            status = getattr(response, "status_code", 200)
            if status == 429 or 500 <= status < 600:
                last_error = FetchError(f"HTTP {status} for {url}")
                if attempt < self.max_retries:
                    delay = self.backoff_base * (2 ** attempt)
                    retry_after = None
                    if getattr(response, "headers", None):
                        retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = max(delay, float(retry_after))
                        except (TypeError, ValueError):
                            pass
                    self._sleep(delay)
                    continue
                raise last_error
            if status >= 400 and status != 404:
                raise FetchError(f"HTTP {status} for {url}")
            return response
        raise FetchError(f"Request failed for {url}: {last_error}")

    def get_json(self, url, *, params=None, headers=None, timeout=None):
        """Return JSON data, or None for HTTP 404 (no results)."""
        response = self.request("GET", url, params=params, headers=headers, timeout=timeout)
        if getattr(response, "status_code", 200) == 404:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise FetchError(f"Invalid JSON from {url}: {exc}") from exc

    def post_json(self, url, payload, *, headers=None, timeout=None):
        response = self.request(
            "POST", url, json_body=payload, headers=headers, timeout=timeout
        )
        if getattr(response, "status_code", 200) == 404:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise FetchError(f"Invalid JSON from {url}: {exc}") from exc


class SourceAdapter:
    """Base class for every medicine data source adapter."""

    code = ""
    display_name = ""
    base_url = None
    country_code = None
    authority = None
    license_note = None
    min_interval = 0.0
    default_limit = 50
    supports_file = False
    enabled_by_default = True

    def iter_records(self, ctx):
        """Yield canonical record dicts. Adapters must not write to SQLite."""
        raise NotImplementedError


class SyncContext:
    """State passed to one adapter run."""

    def __init__(
        self,
        conn,
        client: HttpClient,
        source_id: int,
        *,
        query=None,
        limit=None,
        full=False,
        since=None,
        page_size=None,
        resource=None,
        file=None,
        incremental=True,
    ):
        self.conn = conn
        self.client = client
        self.source_id = source_id
        self.query = (query or "").strip() or None
        self.limit = limit
        self.full = bool(full)
        self.since = since
        self.page_size = page_size
        self.resource = resource
        self.file = file
        self.incremental = incremental
        self.cursor_to = None
        self.skipped = 0
        self.errors = []

    def record_skipped(self, count: int = 1):
        self.skipped += int(count)

    def is_unchanged(self, record: dict) -> bool:
        from .persist import is_record_unchanged

        return is_record_unchanged(self.conn, self.source_id, record)
