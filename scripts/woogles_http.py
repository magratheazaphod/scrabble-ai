"""The one HTTP client for woogles.io. Every script talks to Woogles through here.

Woogles is a volunteer-run site with rate limiting (added 2026-11-26 after this
pipeline's sweeps caused load spikes). This module is how we stay a good
citizen, so nothing else should open its own `requests.post` to woogles.io:

- **Pacing.** One process-wide throttle spaces requests MIN_INTERVAL apart
  (HEAVY_INTERVAL for the endpoints Woogles rate-limits as "heavy": 120/min per
  user), however many threads are fanned out. Thread pools buy overlap of
  latency, never a burst.
- **429 means slow down for everyone.** A 429 sets a shared cooldown that every
  thread waits out, including ones already holding a slot, honouring the
  server's Retry-After.
- **Bounded, capped backoff with full jitter** on 5xx and dropped connections,
  for reads, and a deadline so one call can't block a run indefinitely.
- **Writes are never replayed after a 5xx or a timeout.** Whether a call is a
  write is decided here from the RPC name (READ_VERBS), not by callers, so no
  wrapper can misclassify one. ImportGCG, CreateCollection, comments and
  RequestAnalysis are not idempotent, and an imported finished game can never
  be deleted (CLAUDE.md "Irreversibility"). A write is retried only on 429:
  liwords' rate-limit middleware rejects before the handler runs
  (pkg/ratelimit/middleware.go), so a 429'd write did nothing.
- **Every 429 is logged**, and a request summary is printed at exit.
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

MIN_INTERVAL = 0.25     # ~4 req/s overall
HEAVY_INTERVAL = 1.0    # 60/min, half of Woogles' heavy bucket (120/min per user)
HEAVY_RPCS = {"GetAnalysisResult", "GetGCG", "GetGameHistory", "GetGameDocument",
              "GetRecentGames"}  # liwords pkg/ratelimit/rules.go heavyBucket
READ_VERBS = ("Get", "List", "Search", "Define")
READ_ATTEMPTS = 6
MAX_BACKOFF = 60.0
DEFAULT_429_COOLDOWN = 30.0  # when a 429 arrives without Retry-After
MAX_COOLDOWN = 5 * 60.0
DEADLINE = 15 * 60.0         # give up on one call after this long in retries
TIMEOUT = 30

USER_AGENT = "scrabble-ai-pipeline (+https://github.com/magratheazaphod/scrabble-ai)"

_session = requests.Session()
_lock = threading.Lock()
_next_slot = 0.0        # monotonic time the next request may start
_next_heavy = 0.0       # same, for heavy endpoints
_cooldown_until = 0.0   # monotonic time before which nobody may send
stats = {"requests": 0, "rate_limited": 0, "retries": 0}


def is_write(endpoint):
    """Anything that is not plainly a read is treated as a write."""
    return not endpoint.rsplit("/", 1)[-1].startswith(READ_VERBS)


def _count(key):
    with _lock:
        stats[key] += 1


def _headers(api_key):
    hdrs = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    key = os.environ.get("WOOGLES_API_KEY", "").strip() if api_key else ""
    if key:
        hdrs["X-Api-Key"] = key
    return hdrs


def _wait_turn(heavy):
    """Block until this thread may send: past its throttle slot and any cooldown,
    including a cooldown that started while it was waiting for its slot."""
    global _next_slot, _next_heavy
    with _lock:
        now = time.monotonic()
        start = max(now, _next_slot, _cooldown_until, _next_heavy if heavy else 0.0)
        _next_slot = start + MIN_INTERVAL
        if heavy:
            _next_heavy = start + HEAVY_INTERVAL
        stats["requests"] += 1
    while True:
        delay = start - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        with _lock:
            if time.monotonic() >= _cooldown_until:
                return
            start = _cooldown_until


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
    wait = min(wait, MAX_COOLDOWN)
    with _lock:
        stats["rate_limited"] += 1
        stats["retries"] += 1
        _cooldown_until = max(_cooldown_until, time.monotonic() + wait)
    print(f"woogles_http: 429 from {endpoint}; all requests paused {wait:.0f}s",
          file=sys.stderr)


def _backoff(attempt):
    _count("retries")
    time.sleep(random.uniform(0, min(MAX_BACKOFF, 2 ** attempt)))


def send(endpoint, body, *, api_key=True, attempts=READ_ATTEMPTS):
    """POST {BASE}/{endpoint} and return the final `requests.Response`.

    Retries happen here; the caller decides what a non-200 means. Writes (see
    is_write) are retried on 429 only, never after a 5xx or a timeout, because
    the server may already have acted on them.
    """
    url = f"{BASE}/{endpoint}"
    write = is_write(endpoint)
    heavy = endpoint.rsplit("/", 1)[-1] in HEAVY_RPCS
    give_up_at = time.monotonic() + DEADLINE
    resp = None
    for attempt in range(attempts):
        last = attempt == attempts - 1 or time.monotonic() >= give_up_at
        _wait_turn(heavy)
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
            continue  # the shared cooldown is the wait
        if resp.status_code >= 500 and not write and not last:
            _backoff(attempt)
            continue
        return resp
    return resp


def post(endpoint, body, *, api_key=True):
    """POST and return parsed JSON; raises requests.HTTPError on any non-2xx."""
    resp = send(endpoint, body, api_key=api_key)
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
