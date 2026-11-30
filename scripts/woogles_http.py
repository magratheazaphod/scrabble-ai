"""The one HTTP client for woogles.io. Every script talks to Woogles through here.

Woogles is a volunteer-run site with rate limiting (added 2026-11-26 after this
pipeline's sweeps caused load spikes). This module is how we stay a good
citizen, so nothing else should open its own `requests.post` to woogles.io:

- **Pacing.** One process-wide throttle spaces requests at least
  MIN_INTERVAL apart, however many threads are fanned out. Thread pools
  therefore buy overlap of latency, never a burst.
- **429 means slow down for everyone.** A 429 sets a shared cooldown that every
  thread waits out, honouring the server's Retry-After when it sends one.
  Retrying threads do not stampede the server the moment it recovers.
- **Bounded, capped backoff with full jitter** on 429, 5xx and dropped
  connections, for reads.
- **Writes are never replayed after a 5xx or a timeout.** ImportGCG and
  comments are not idempotent, and an imported finished game can never be
  deleted, so a write is retried only on 429 (the server refused it before
  doing anything). See CLAUDE.md "Irreversibility".
- **Every 429 is logged** to stderr, so a rate-limited run is visible in the
  Actions log instead of silently absorbed.
"""

import atexit
import email.utils
import os
import random
import sys
import threading
import time

import requests

BASE = "https://woogles.io/api"

# At most ~4 requests/second from this process. A full uncached sweep is
# therefore minutes, not seconds; the snapshot cache keeps normal runs small.
MIN_INTERVAL = 0.25
READ_ATTEMPTS = 6          # ~1+2+4+8+16 s of backoff before giving up, capped below
MAX_BACKOFF = 60.0
DEFAULT_429_COOLDOWN = 30.0  # when a 429 arrives without Retry-After
TIMEOUT = 30

USER_AGENT = "scrabble-ai-pipeline (+https://github.com/magratheazaphod/scrabble-ai)"

_session = requests.Session()
_lock = threading.Lock()
_next_slot = 0.0       # monotonic time the next request may start
_cooldown_until = 0.0  # monotonic time before which nobody may send
stats = {"requests": 0, "rate_limited": 0, "retries": 0}


def _headers(api_key):
    hdrs = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    key = os.environ.get("WOOGLES_API_KEY", "").strip() if api_key else ""
    if key:
        hdrs["X-Api-Key"] = key
    return hdrs


def _wait_turn():
    """Block until this thread may send: past any cooldown and its throttle slot."""
    global _next_slot
    with _lock:
        now = time.monotonic()
        start = max(now, _next_slot, _cooldown_until)
        _next_slot = start + MIN_INTERVAL
        stats["requests"] += 1
    delay = start - time.monotonic()
    if delay > 0:
        time.sleep(delay)


def _retry_after_seconds(resp):
    value = (resp.headers.get("Retry-After") or "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def _note_429(endpoint, resp):
    global _cooldown_until
    wait = _retry_after_seconds(resp)
    if wait is None:
        wait = DEFAULT_429_COOLDOWN
    wait = min(wait, 15 * 60)
    with _lock:
        stats["rate_limited"] += 1
        _cooldown_until = max(_cooldown_until, time.monotonic() + wait)
    print(f"woogles_http: 429 from {endpoint}; all requests paused {wait:.0f}s",
          file=sys.stderr)


def _backoff(attempt):
    stats["retries"] += 1
    time.sleep(random.uniform(0, min(MAX_BACKOFF, 2 ** attempt)))


def send(endpoint, body, *, write=False, api_key=True, attempts=READ_ATTEMPTS):
    """POST {BASE}/{endpoint} and return the final `requests.Response`.

    Retries are handled here; the caller decides what a non-200 means. `write=True`
    marks a non-idempotent call: retried on 429 only, never after a 5xx or a
    timeout, because the server may already have acted on it.
    """
    url = f"{BASE}/{endpoint}"
    for attempt in range(attempts):
        last = attempt == attempts - 1
        _wait_turn()
        try:
            resp = _session.post(url, json=body, headers=_headers(api_key), timeout=TIMEOUT)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if write or last:
                raise
            _backoff(attempt)
            continue
        if resp.status_code == 429:
            _note_429(endpoint, resp)
            if last:
                return resp
            stats["retries"] += 1
            continue  # the shared cooldown is the wait
        if resp.status_code >= 500 and not write and not last:
            _backoff(attempt)
            continue
        return resp
    return resp


def post(endpoint, body, *, write=False, api_key=True):
    """POST and return parsed JSON; raises requests.HTTPError on any non-2xx."""
    resp = send(endpoint, body, write=write, api_key=api_key)
    resp.raise_for_status()
    return resp.json()


def summary():
    """One line for the end of a run's log."""
    return (f"woogles_http: {stats['requests']} requests, "
            f"{stats['rate_limited']} rate-limited (429), {stats['retries']} retries")


@atexit.register
def _log_summary():
    if stats["requests"]:
        print(summary(), file=sys.stderr)
