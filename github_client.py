"""Minimal GitHub REST API client with retries for transient failures.

Reads are retried with backoff, honoring Retry-After and rate-limit reset
headers. Writes are not retried on errors, because they may have been applied
and callers reconcile that. A write is retried only when the request provably
never reached the server. When GitHub rate-limits a request and the required
wait is not worth sleeping through, RateLimitDeferred is raised so the caller
can stop and try again on its next scheduled run.
"""

import email.utils
import enum
import http.client
import json
import logging
import math
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

GITHUB_API_URL = "https://api.github.com"
REQUEST_ATTEMPTS = 4
RETRY_BASE_DELAY = 2.0
# Longest server-requested wait (Retry-After / rate-limit reset) that is worth sleeping through.
MAX_RETRY_WAIT = 60.0
# HTTPError and TimeoutError are subclasses of OSError; RemoteDisconnected is not wrapped by urllib.
NETWORK_ERRORS = (OSError, http.client.HTTPException)
API_ERRORS = (*NETWORK_ERRORS, ValueError)

log = logging.getLogger("orchestrator")


class RateLimitDeferred(Exception):
    """No more GitHub requests should be made during this scan."""


class Kind(enum.Enum):
    PERMANENT = "permanent"
    TRANSIENT = "transient"
    RATE_LIMITED = "rate-limited"


def _is_rate_limited(error):
    if error.code == 429:
        return True
    if error.code != 403:
        return False
    headers = error.headers or {}
    if headers.get("Retry-After") is not None or headers.get("X-RateLimit-Remaining") == "0":
        return True
    # GitHub sometimes identifies secondary limits only in the response message.
    return b"secondary rate limit" in getattr(error, "body", b"").lower()


def classify(error):
    """Classify a request error as permanent, transient or rate-limited."""
    if isinstance(error, urllib.error.HTTPError):
        if _is_rate_limited(error):
            return Kind.RATE_LIMITED
        return Kind.TRANSIENT if error.code == 408 or 500 <= error.code < 600 else Kind.PERMANENT
    if isinstance(error, http.client.InvalidURL):
        return Kind.PERMANENT  # A malformed URL never succeeds on retry.
    # A bad certificate is a permanent configuration problem; urllib wraps it in URLError.
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(cause, ssl.SSLCertVerificationError):
        return Kind.PERMANENT
    return Kind.TRANSIENT if isinstance(error, NETWORK_ERRORS) else Kind.PERMANENT


def is_transient(error):
    """Whether an error is a temporary network, rate-limit or GitHub availability problem."""
    return classify(error) is not Kind.PERMANENT


def uncertain_write(error):
    """Whether a failed write may have been applied (GitHub did not definitively reject it)."""
    return not isinstance(error, urllib.error.HTTPError) or classify(error) is Kind.TRANSIENT


def request_not_sent(error):
    """Whether the request provably never reached the server, so even a write is safe to retry."""
    return isinstance(error, urllib.error.URLError) and isinstance(
        error.reason, (ConnectionRefusedError, socket.gaierror),
    )


def _seconds(value):
    """`value` as a finite number of seconds, or None."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) else None


def parse_retry_after(value):
    """Parse a Retry-After header, which is either delay-seconds or an HTTP-date."""
    seconds = _seconds(value)
    if seconds is not None:
        return max(seconds, 0.0)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)


def server_wait(error):
    """Seconds the server asked us to wait (Retry-After or rate-limit reset), if any."""
    if not isinstance(error, urllib.error.HTTPError):
        return None
    headers = error.headers or {}
    wait = parse_retry_after(headers.get("Retry-After", ""))
    if wait is None and headers.get("X-RateLimit-Remaining") == "0":
        reset = _seconds(headers.get("X-RateLimit-Reset"))
        if reset is not None:
            wait = max(reset - time.time() + 1, 0.0)
    return wait


def describe(error):
    """The error message followed by the failed request, when known."""
    return " ".join([str(error), *getattr(error, "__notes__", [])])


def with_retries(func, retryable=is_transient, what=None, attempts=REQUEST_ATTEMPTS):
    """Call `func`, retrying errors for which `retryable(error)` is true."""
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except NETWORK_ERRORS as error:
            if attempt == attempts or not retryable(error):
                raise
            delay = server_wait(error)
            if delay is None and classify(error) is Kind.RATE_LIMITED:
                raise  # Rate-limited without saying when to come back.
            if delay is None:
                delay = RETRY_BASE_DELAY * 2 ** (attempt - 1) * random.uniform(0.5, 1.5)
            if delay > MAX_RETRY_WAIT:
                raise
            log.warning("Transient error on %s (%s); retrying in %.1fs (attempt %d/%d)",
                        what or "request", error, delay, attempt, attempts)
            time.sleep(delay)


def next_link(link_header):
    for part in link_header.split(","):
        match = re.match(r'\s*<([^>]+)>;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


class GitHub:
    """Minimal GitHub REST API client."""

    def __init__(self, token, api_url=GITHUB_API_URL):
        self.token = token
        self.api_url = api_url.rstrip("/")

    def _request(self, method, url, body=None):
        if not url.startswith("http"):
            url = self.api_url + url
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            request.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")

        def attempt():
            try:
                return self._send(request)
            except urllib.error.HTTPError as error:
                try:
                    error.body = error.read(65536)  # Keep it: the stream can only be read once.
                except NETWORK_ERRORS:
                    error.body = b""
                raise

        retryable = is_transient if method == "GET" else request_not_sent
        what = f"{method} {url}"
        try:
            return with_retries(attempt, retryable, what)
        except NETWORK_ERRORS as error:
            error.add_note(what)
            if classify(error) is Kind.RATE_LIMITED:
                raise RateLimitDeferred(describe(error)) from error
            raise

    @staticmethod
    def _send(request):
        with urllib.request.urlopen(request, timeout=60) as response:
            content = response.read()
            payload = json.loads(content) if content else None
            return payload, response.headers.get("Link", "")

    def get(self, path):
        return self._request("GET", path)[0]

    def get_all(self, path, key=None):
        """GET all pages of a list endpoint.

        `key` is the name of the list in the response for endpoints that wrap
        the list in an object (e.g. "check_runs").
        """
        separator = "&" if "?" in path else "?"
        url = f"{path}{separator}per_page=100"
        items = []
        while url:
            payload, link = self._request("GET", url)
            items.extend(payload[key] if key else payload)
            url = next_link(link)
        return items

    def post(self, path, body):
        return self._request("POST", path, body)[0]

    def graphql(self, query, variables):
        response = self.post("/graphql", {"query": query, "variables": variables})
        if response.get("errors"):
            errors = response["errors"]
            messages = "; ".join(error["message"] for error in errors)
            # GitHub can report primary and secondary limits in an HTTP 200 response.
            if any(error.get("type") == "RATE_LIMITED" for error in errors) or any(
                marker in messages.lower() for marker in ("secondary rate limit", "api rate limit exceeded")
            ):
                raise RateLimitDeferred(f"POST {self.api_url}/graphql: {messages}")
            raise ValueError(f"GitHub GraphQL: {messages}")
        return response["data"]

    def put(self, path, body):
        return self._request("PUT", path, body)[0]

    def patch(self, path, body):
        return self._request("PATCH", path, body)[0]

    def delete(self, path):
        return self._request("DELETE", path)[0]
