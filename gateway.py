#!/usr/bin/env python3
"""Local Anthropic-compatible gateway for Ollama Cloud.

Claude Desktop speaks the Anthropic Messages API. Ollama Cloud speaks the
Ollama API. This server translates between the two protocols while keeping the
real Ollama API key in the local .env file.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


ROOT = os.path.dirname(os.path.abspath(__file__))
LOG = logging.getLogger("ollama-gateway")
MAX_BODY_BYTES = 50 * 1024 * 1024


def load_dotenv(path):
    """Load a small, dependency-free subset of .env syntax."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value


load_dotenv(os.path.join(ROOT, ".env"))


class GatewayError(Exception):
    def __init__(self, status, message, error_type="api_error"):
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.error_type = error_type


class Config:
    def __init__(self):
        self.host = os.getenv("GATEWAY_HOST", "127.0.0.1")
        self.port = int(os.getenv("GATEWAY_PORT", "15721"))
        self.gateway_api_key = os.getenv("GATEWAY_API_KEY", "ollama")
        self.ollama_api_key = os.getenv("OLLAMA_API_KEY", "")
        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "https://ollama.com").rstrip("/")
        self.request_timeout = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "600"))
        self.model_cache_seconds = int(os.getenv("MODEL_CACHE_SECONDS", "300"))
        self.keys_file = os.getenv(
            "OLLAMA_KEYS_FILE", os.path.expanduser("~/.ollama-gateway/keys.txt")
        )
        self.exhausted_statuses = {
            int(s.strip())
            for s in os.getenv("EXHAUSTED_STATUS", "402,429").split(",")
            if s.strip()
        }
        self.exhausted_patterns = [
            p.strip().lower()
            for p in os.getenv(
                "EXHAUSTED_BODY_PATTERNS", "quota,limit,usage,insufficient,exhausted"
            ).split(",")
            if p.strip()
        ]
        self.key_cooldown_seconds = int(os.getenv("KEY_COOLDOWN_SECONDS", "3600"))
        # Usage-based rotation: the gateway reads each key's weekly usage
        # fraction from OLLAMA_BASE_URL/api/usage and routes to the least-used
        # active key. A key whose weekly usage rose by more than its daily cap
        # over the rolling DAILY_USAGE_WINDOW_SECONDS is locked (skipped) until
        # the oldest sample in the window rolls out.
        # The daily cap is DYNAMIC per key: dynamic_cap = clamp(
        #   remaining_weekly / days_left, DYNAMIC_CAP_MIN, DYNAMIC_CAP_MAX)
        # where days_left comes from the per-key reset anchor in resets_file
        # and remaining = 1.0 - weekly.usage. days_left is ceiled to match
        # Ollama's "N days remaining" display (5d5h -> 6), which also absorbs
        # the partial-day imprecision so the budget can't run out before
        # reset. If no reset anchor is configured for a key, the cap
        # falls back to the fixed MAX_DAILY_USAGE_FRACTION.
        self.usage_poll_seconds = int(os.getenv("USAGE_POLL_SECONDS", "60"))
        # Minimum seconds between stored usage samples. Without this, the
        # statusbar's 5s /usage polls (and per-request refreshes) would spam
        # dozens of identical near-identical samples into the persisted file.
        self.usage_min_sample_gap_seconds = int(
            os.getenv("USAGE_MIN_SAMPLE_GAP_SECONDS", "30")
        )
        # The daily cap resets at local midnight (not a rolling 24h window).
        # DAILY_RESET_TZ is an IANA timezone name; empty = system local tz.
        self.daily_reset_tz = os.getenv("DAILY_RESET_TZ", "")
        self.daily_usage_window_seconds = int(
            os.getenv("DAILY_USAGE_WINDOW_SECONDS", str(24 * 3600))
        )
        self.max_daily_usage_fraction = float(
            os.getenv("MAX_DAILY_USAGE_FRACTION", "0.14")
        )
        self.resets_file = os.getenv(
            "OLLAMA_RESETS_FILE",
            os.path.expanduser("~/.ollama-gateway/resets.json"),
        )
        # Where the rolling daily-usage samples are persisted so the "today"
        # usage bar/counter survives gateway restarts (without this, a restart
        # zeroes daily_delta, which lets a user overspend that day). Contains
        # only {key_index: [[wall_epoch, usage_fraction], ...]} — no key text.
        self.samples_file = os.getenv(
            "OLLAMA_SAMPLES_FILE",
            os.path.expanduser("~/.ollama-gateway/usage-samples.json"),
        )
        # Per-key daily baseline (weekly_usage at last local midnight) so the
        # daily cap resets at local midnight instead of a rolling 24h window.
        self.baseline_file = os.getenv(
            "OLLAMA_BASELINE_FILE",
            os.path.expanduser("~/.ollama-gateway/daily-baseline.json"),
        )
        self.dynamic_cap_min = float(os.getenv("DYNAMIC_CAP_MIN", "0.02"))
        self.dynamic_cap_max = float(os.getenv("DYNAMIC_CAP_MAX", "0.5"))
        # After a reset anchor passes, auto-advance it +7 days if True
        # (assume a fixed weekly cadence). Self-correction will still push the
        # anchor forward if usage does not actually drop on the reset day.
        self.reset_auto_advance = os.getenv("RESET_AUTO_ADVANCE", "1") == "1"
        self.route_overrides = {
            "claude-sonnet-4-6": os.getenv("OLLAMA_SONNET_MODEL", "kimi-k2.7-code"),
            "claude-opus-4-8": os.getenv("OLLAMA_OPUS_MODEL", "deepseek-v4-pro"),
            "claude-haiku-4-5-20251001": os.getenv("OLLAMA_HAIKU_MODEL", "gpt-oss:20b"),
        }

        if not self.gateway_api_key:
            raise GatewayError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "GATEWAY_API_KEY must not be empty.",
                "configuration_error",
            )


def _parse_iso_utc(text):
    """Parse an ISO-8601 timestamp (with trailing Z or offset) to epoch seconds.

    Returns None if the text is blank or unparseable. Ollama's usage endpoint
    uses "...Z" UTC; resets.json is written the same way.
    """
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    # Python's fromisoformat gained Z support in 3.11; normalize for older.
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _format_iso_utc(epoch):
    """Format epoch seconds as an ISO-8601 UTC string with trailing Z."""
    if epoch is None:
        return None
    import datetime as _dt
    try:
        return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


class ResetAnchor:
    """Per-key weekly-limit reset anchor, persisted to a JSON file.

    Each entry is an ISO-8601 UTC timestamp of that key's next weekly-limit
    reset. The gateway uses ``days_left = ceil((reset_at - now) / 86400)`` to
    compute a dynamic daily cap (ceil matches Ollama's "N days remaining"
    display, which rounds partial days up). Ollama does not expose a reset
    timestamp, so
    the anchor is seeded by the user and then **self-corrected** from observed
    usage behavior:

    - If a key's ``weekly.usage`` *drops* before its anchor (old spend rolled
      off early -> the real window reset sooner than expected), the anchor is
      pulled forward to now and (if auto-advance is on) +7 days is added.
    - If now passes the anchor and usage has *not* dropped (the reset didn't
      happen on the seeded day), the anchor is pushed +1 day at a time until
      usage finally drops, then auto-advanced +7 days.

    This converges on the true cadence over ~1-2 weeks without the user
    hand-correcting. Missing/empty file -> all anchors None -> callers fall
    back to the fixed MAX_DAILY_USAGE_FRACTION. File access is lock-protected
    and best-effort: a read/write error never raises (routing falls back).
    """

    SECONDS_PER_DAY = 86400

    def __init__(self, config, clock=time.time):
        self.config = config
        self._clock = clock  # wall-clock (time.time), NOT monotonic
        self._lock = threading.Lock()
        self._anchors = {}  # index -> epoch seconds (or None)
        self._last_usage = {}  # index -> last seen weekly.usage, for drop detection
        self._load()

    def _load(self):
        path = getattr(self.config, "resets_file", None)
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle) or {}
        except (OSError, ValueError):
            return
        for key, value in raw.items():
            try:
                index = int(key)
            except (TypeError, ValueError):
                continue
            self._anchors[index] = _parse_iso_utc(value)

    def _save(self):
        path = getattr(self.config, "resets_file", None)
        if not path:
            return
        out = {str(i): _format_iso_utc(e) for i, e in self._anchors.items()}
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(out, handle, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except OSError:
            pass  # never let a write failure break routing

    def days_left(self, index):
        """Whole-day count of usage days until this key's reset, or None.

        Rounds UP (ceil) so it matches Ollama's "N days remaining" display,
        which counts any partial day as a full day of remaining usage
        opportunity (5 days 5h -> 6). Returns 0 only once the reset has passed.
        None means "no anchor" -> caller uses the fixed fallback cap.
        """
        with self._lock:
            anchor = self._anchors.get(index)
        if anchor is None:
            return None
        now = self._clock()
        remaining_seconds = anchor - now
        if remaining_seconds <= 0:
            return 0
        import math
        return int(math.ceil(remaining_seconds / self.SECONDS_PER_DAY))

    def anchor_iso(self, index):
        with self._lock:
            return _format_iso_utc(self._anchors.get(index))

    def observe(self, index, weekly_usage):
        """Feed the latest weekly.usage for a key so the anchor can self-correct.

        Called from KeyPool.refresh_usage after a successful fetch. Detects a
        usage *drop* (rolloff) and advances the anchor; also handles a passed
        anchor with no drop by pushing it forward a day. No-op if no anchor.
        """
        if weekly_usage is None:
            return
        auto = getattr(self.config, "reset_auto_advance", True)
        week = 7 * self.SECONDS_PER_DAY
        now = self._clock()
        with self._lock:
            anchor = self._anchors.get(index)
            prev = self._last_usage.get(index)
            self._last_usage[index] = weekly_usage
            if anchor is None:
                return
            dropped = prev is not None and weekly_usage < prev - 0.005
            passed = now >= anchor
            changed = False
            if dropped and passed:
                # Rolloff happened on/after the anchor -> reset landed. Advance.
                self._anchors[index] = anchor + week if auto else now
                changed = True
            elif dropped and not passed:
                # Rolloff BEFORE the anchor -> real reset was earlier than seeded.
                # Pull the anchor to now and advance a week (if auto).
                self._anchors[index] = (now + week) if auto else now
                changed = True
            elif passed and not dropped:
                # Anchor passed but usage hasn't dropped -> reset is later than
                # seeded. Nudge +1 day; keep nudging on subsequent observes.
                self._anchors[index] = anchor + self.SECONDS_PER_DAY
                changed = True
        if changed:
            self._save()


class KeyPool:
    """A rotating pool of Ollama Cloud API keys.

    Selection is usage-aware: the gateway reads each key's weekly usage
    fraction (via UsageClient) and routes new requests to the least-used
    active key, so load spreads across accounts and neither is burned first.
    A key whose weekly usage rose by more than its DYNAMIC daily cap over the
    rolling DAILY_USAGE_WINDOW_SECONDS is "daily-capped": it is skipped until
    the oldest sample in its window rolls out, pacing usage across the week.
    The dynamic cap = clamp(remaining / days_left, MIN, MAX) per key,
    derived from the reset anchor (see ResetAnchor); if no anchor is set it
    falls back to MAX_DAILY_USAGE_FRACTION. Exhaustion failover (402/429 from
    Ollama) remains the last line of defense and is handled by
    mark_exhausted()/advance(). Key text is never exposed through snapshot();
    only per-index state is.
    """

    def __init__(self, config, usage_client=None, reset_anchor=None,
                 clock=time.monotonic, wall_clock=time.time):
        self.config = config
        self._clock = clock
        self._wall_clock = wall_clock  # for usage-sample timestamps (persisted)
        self.usage_client = usage_client
        self.reset_anchor = reset_anchor
        self.keys = self._load()
        self.active_index = 0
        self.state = [
            {"status": "active", "exhausted_at": None, "last_error": None}
            for _ in self.keys
        ]
        # Per-key rolling usage samples for the daily cap:
        # index -> list of (wall_epoch, weekly_usage_fraction), ascending.
        # Persisted to samples_file so a restart doesn't zero the "today" bar.
        self.usage_samples = {i: [] for i in range(len(self.keys))}
        self._load_samples()
        # Per-key daily baseline for the midnight-reset model:
        # index -> {"date": "YYYY-MM-DD" (local), "usage": <weekly_usage at last midnight>}
        # daily_delta = current_usage - baseline.usage; resets to 0 at local midnight.
        # Persisted alongside samples (same file) so restarts preserve it.
        self.daily_baseline = {i: None for i in range(len(self.keys))}
        self._load_baseline()
        # Per-key daily-cap lock: index -> clock time the cap was hit, or None.
        # (Process-lifetime; not persisted — a restart clears a daily cap, which
        # is safe because the persisted baseline will re-trigger it if needed.)
        self.daily_capped_at = {i: None for i in range(len(self.keys))}
        # Last computed per-key dynamic cap (for snapshot visibility).
        self.dynamic_cap = {i: None for i in range(len(self.keys))}
        # Latest known weekly_usage per key (for snapshot, since refresh_usage
        # no longer relies on rolling samples for the cap).
        self.latest_usage = {i: None for i in range(len(self.keys))}
        self._lock = threading.Lock()
        if not self.keys:
            raise GatewayError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "No Ollama API keys configured. Add one per line to OLLAMA_KEYS_FILE "
                "(default ~/.ollama-gateway/keys.txt) or set OLLAMA_API_KEY.",
                "configuration_error",
            )

    def _load(self):
        keys = []
        path = self.config.keys_file
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                for raw in handle:
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    keys.append(line)
        if not keys and self.config.ollama_api_key:
            keys = [self.config.ollama_api_key]
        return keys

    def _load_samples(self):
        """Load persisted rolling usage samples so the "today" bar survives restarts.

        File shape: {"0": [[epoch, usage], ...], "1": [[...], ...]}. Samples
        older than the daily window are dropped on load. Best-effort: a missing
        or corrupt file just starts the day at zero (the old behavior).
        """
        path = getattr(self.config, "samples_file", None)
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle) or {}
        except (OSError, ValueError):
            return
        window = getattr(self.config, "daily_usage_window_seconds", 24 * 3600)
        now = self._wall_clock()
        cutoff = now - window
        for k, v in raw.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if idx not in self.usage_samples:
                continue
            pairs = []
            for entry in v:
                if not isinstance(entry, list) or len(entry) != 2:
                    continue
                t, u = entry[0], entry[1]
                if not isinstance(t, (int, float)) or not isinstance(u, (int, float)):
                    continue
                if t < cutoff:
                    continue  # aged out before the restart
                pairs.append((float(t), float(u)))
            self.usage_samples[idx] = pairs

    def _save_samples(self):
        """Persist the current rolling usage samples (called under self._lock)."""
        path = getattr(self.config, "samples_file", None)
        if not path:
            return
        out = {str(i): [[t, u] for (t, u) in samples]
               for i, samples in self.usage_samples.items()}
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(out, handle)
            os.replace(tmp, path)
        except OSError:
            pass  # never let a write failure break routing

    # ---- daily baseline (midnight-reset model) ----

    def _tz(self):
        """The timezone for daily-cap midnight reset (config or system local)."""
        import datetime as _dt
        name = getattr(self.config, "daily_reset_tz", "") or ""
        if name:
            try:
                import zoneinfo
                return zoneinfo.ZoneInfo(name)
            except Exception:
                pass
        return _dt.datetime.now().astimezone().tzinfo  # system local

    def _local_date(self, wall_epoch):
        """YYYY-MM-DD of wall_epoch in the configured tz (e.g. '2026-08-18')."""
        import datetime as _dt
        return _dt.datetime.fromtimestamp(wall_epoch, self._tz()).strftime("%Y-%m-%d")

    def _next_midnight_epoch(self, wall_epoch):
        """Epoch of the next local midnight after wall_epoch."""
        import datetime as _dt
        tz = self._tz()
        now_local = _dt.datetime.fromtimestamp(wall_epoch, tz)
        midnight = (now_local + _dt.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return midnight.timestamp()

    def _load_baseline(self):
        """Load persisted daily baselines: {index: {"date":..., "usage":...}}."""
        path = getattr(self.config, "baseline_file", None)
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle) or {}
        except (OSError, ValueError):
            return
        today = self._local_date(self._wall_clock())
        for k, v in raw.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if idx not in self.daily_baseline:
                continue
            if not isinstance(v, dict):
                continue
            # Drop a baseline whose date is not today (stale from a past day);
            # refresh_usage will re-seed it from the current usage.
            if v.get("date") != today:
                continue
            self.daily_baseline[idx] = {"date": v.get("date"), "usage": v.get("usage")}

    def _save_baseline(self):
        """Persist the current daily baselines (called under self._lock)."""
        path = getattr(self.config, "baseline_file", None)
        if not path:
            return
        out = {str(i): v for i, v in self.daily_baseline.items() if v is not None}
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(out, handle)
            os.replace(tmp, path)
        except OSError:
            pass

    def size(self):
        return len(self.keys)

    def revive_expired(self):
        with self._lock:
            cooldown = self.config.key_cooldown_seconds
            if cooldown <= 0:
                return
            now = self._clock()
            for record in self.state:
                if record["status"] == "exhausted" and record["exhausted_at"] is not None:
                    if now - record["exhausted_at"] >= cooldown:
                        record["status"] = "active"
                        record["exhausted_at"] = None
                        record["last_error"] = None

    def _dynamic_cap_for(self, index, weekly_usage):
        """Compute this key's current daily cap.

        With a reset anchor: clamp(remaining / days_left, MIN, MAX) where
        remaining = 1.0 - weekly_usage and days_left is the ceiled whole-day
        count from ResetAnchor (matching Ollama's "N days remaining" display,
        which rounds 5d5h up to 6). Ceil already absorbs the partial-day
        imprecision, so the budget can't run out before reset and no +1 is
        needed. Without an anchor (or unknown usage), fall back to
        MAX_DAILY_USAGE_FRACTION. days_left is always >= 1 here (ResetAnchor
        returns 0 only after the reset passes, at which point remaining is
        spendable freely), so division is safe.
        """
        fallback = getattr(self.config, "max_daily_usage_fraction", 0.14)
        cap_min = getattr(self.config, "dynamic_cap_min", 0.02)
        cap_max = getattr(self.config, "dynamic_cap_max", 0.5)
        if self.reset_anchor is None or weekly_usage is None:
            return fallback
        days_left = self.reset_anchor.days_left(index)
        if days_left is None:
            return fallback
        if days_left <= 0:
            # Reset has passed: spend whatever remains until usage rolls off.
            remaining = max(0.0, 1.0 - weekly_usage)
            return max(cap_min, min(cap_max, remaining))
        remaining = max(0.0, 1.0 - weekly_usage)
        cap = remaining / days_left
        return max(cap_min, min(cap_max, cap))

    def refresh_usage(self):
        """Pull each key's weekly usage and update the daily-cap state.

        The daily cap uses a MIDNIGHT-RESET model: each key has a daily baseline
        (its weekly_usage at last local midnight), and daily_delta = current_usage
        - baseline. The delta resets to 0 at local midnight (when the date
        changes), not on a rolling 24h window. A key is daily-capped (hard-locked
        from routing) when its daily_delta >= its dynamic cap (remaining /
        days_left). A weekly rolloff (usage drops below baseline) re-seeds the
        baseline. Each fetched usage is also fed to the ResetAnchor so the
        per-key weekly reset time can self-correct. Usage-fetch failures are
        swallowed (UsageClient returns the last cached value or None), so a
        flaky upstream never breaks routing.
        """
        if self.usage_client is None:
            return
        now = self._clock()
        wall_now = self._wall_clock()
        today = self._local_date(wall_now)
        # Fetch each key's usage outside the lock; failures yield None.
        fetched = {}
        for index in range(len(self.keys)):
            fetched[index] = self.usage_client.get(index, self.keys[index])
        with self._lock:
            for index, usage in fetched.items():
                if usage is None:
                    continue
                # Compute this cycle's cap BEFORE feeding the anchor, so the cap
                # reflects the current (pre-correction) reset time.
                cap = self._dynamic_cap_for(index, usage)
                self.dynamic_cap[index] = cap
                self.latest_usage[index] = usage
                # Daily baseline: re-seed on a new local day, or first-ever, or
                # on a weekly rolloff (usage dropped well below the baseline).
                baseline = self.daily_baseline[index]
                need_reseed = (
                    baseline is None
                    or baseline.get("date") != today
                    or (isinstance(baseline.get("usage"), (int, float))
                        and usage < baseline["usage"] - 0.005)
                )
                if need_reseed:
                    self.daily_baseline[index] = {"date": today, "usage": usage}
                    self.daily_capped_at[index] = None
                    baseline = self.daily_baseline[index]
                # daily_delta = how much spent since local midnight.
                base_usage = baseline["usage"] if isinstance(baseline.get("usage"), (int, float)) else usage
                delta = max(0.0, usage - base_usage)
                # Hard cap: lock the key if today's spend exceeds the daily cap.
                if delta >= cap:
                    if self.daily_capped_at[index] is None:
                        self.daily_capped_at[index] = now
                else:
                    # Under cap for today -> unlock (midnight reset cleared it
                    # above, but also recover if usage somehow dropped).
                    self.daily_capped_at[index] = None
            self._save_baseline()
        # Feed the reset anchor (wall-clock self-correction) AFTER cap
        # computation so this cycle's cap used the pre-correction anchor.
        if self.reset_anchor is not None:
            for index, usage in fetched.items():
                if usage is not None:
                    self.reset_anchor.observe(index, usage)

    def _is_daily_capped(self, index):
        return self.daily_capped_at.get(index) is not None

    def current(self):
        with self._lock:
            if not self.state:
                return None
            record = self.state[self.active_index]
            if record["status"] == "active":
                return self.keys[self.active_index]
            return None

    def acquire(self):
        """Atomically return (index, key) for the best active key, or (None, None).

        Selection is usage-aware: among active keys that are not daily-capped,
        pick the one with the lowest weekly usage fraction (least-used routing,
        so load spreads across accounts). Ties break to the lowest index. Keys
        whose usage is unknown (never fetched / upstream down) are treated as
        having usage +inf so known-usage keys are preferred but an unknown key
        is still usable if it's the only active one. Daily-capped keys are HARD-
        BLOCKED: if every active key is daily-capped, return (None, None) so
        with_rotation raises 503 — the cap actually enforces pacing rather than
        falling back to a capped key (which would let users overspend a day).
        Capturing the index under the lock lets callers mark exactly the key
        they used even if another thread changes state before they finish.
        """
        with self._lock:
            if not self.state:
                return None, None
            active = [
                i for i, r in enumerate(self.state) if r["status"] == "active"
            ]
            if not active:
                return None, None
            uncapped = [i for i in active if not self._is_daily_capped(i)]
            if not uncapped:
                # All active keys are daily-capped: hard-block (503) rather than
                # serve a capped key. The caller (with_rotation) surfaces this.
                return None, None
            usage_of = {}
            for i in uncapped:
                base = self.daily_baseline.get(i) or {}
                latest = base.get("usage")
                usage_of[i] = latest if isinstance(latest, (int, float)) else float("inf")
            best = min(uncapped, key=lambda i: (usage_of[i], i))
            return best, self.keys[best]

    def mark_exhausted(self, index, error):
        with self._lock:
            if not (0 <= index < len(self.state)):
                return
            self.state[index] = {
                "status": "exhausted",
                "exhausted_at": self._clock(),
                "last_error": {"status": error[0], "snippet": (error[1] or "")[:200]},
            }

    def advance(self):
        """Move active_index to the next active key. Returns False if all exhausted."""
        with self._lock:
            n = len(self.state)
            for offset in range(1, n + 1):
                candidate = (self.active_index + offset) % n
                if self.state[candidate]["status"] == "active":
                    self.active_index = candidate
                    return True
            return False

    def all_exhausted(self):
        with self._lock:
            return all(record["status"] != "active" for record in self.state)

    def snapshot(self):
        import math as _math
        with self._lock:
            cooldown = self.config.key_cooldown_seconds
            fallback_cap = getattr(self.config, "max_daily_usage_fraction", 0.14)
            wall_now = self._wall_clock()
            out = []
            for index, record in enumerate(self.state):
                cooldown_until = None
                if record["status"] == "exhausted" and record["exhausted_at"] is not None and cooldown > 0:
                    cooldown_until = record["exhausted_at"] + cooldown
                weekly_usage = self.latest_usage.get(index)
                capped_at = self.daily_capped_at.get(index)
                # daily delta = usage now - baseline (since local midnight)
                delta = None
                base = self.daily_baseline.get(index) or {}
                base_u = base.get("usage")
                if weekly_usage is not None and isinstance(base_u, (int, float)):
                    delta = max(0.0, weekly_usage - base_u)
                days_left = None
                reset_at = None
                remaining = None
                if self.reset_anchor is not None:
                    days_left = self.reset_anchor.days_left(index)
                    reset_at = self.reset_anchor.anchor_iso(index)
                if weekly_usage is not None:
                    remaining = max(0.0, 1.0 - weekly_usage)
                dyn_cap = self.dynamic_cap.get(index)
                if dyn_cap is None:
                    dyn_cap = fallback_cap
                # Hours until the daily cap resets (next local midnight).
                hours_until_daily = None
                try:
                    hours_until_daily = round(
                        (self._next_midnight_epoch(wall_now) - wall_now) / 3600.0, 1
                    )
                except Exception:
                    pass
                # Hours until the weekly reset (from the reset anchor).
                hours_until_weekly = None
                if reset_at is not None:
                    try:
                        weekly_epoch = _parse_iso_utc(reset_at)
                        if weekly_epoch is not None:
                            hours_until_weekly = round(
                                max(0.0, (weekly_epoch - wall_now) / 3600.0), 1
                            )
                    except Exception:
                        pass
                out.append(
                    {
                        "index": index,
                        "status": record["status"],
                        "active": index == self.active_index,
                        "exhausted_at": record["exhausted_at"],
                        "cooldown_until": cooldown_until,
                        "last_error": record["last_error"],
                        "weekly_usage": weekly_usage,
                        "remaining": remaining,
                        "daily_usage_delta": delta,
                        "daily_capped": capped_at is not None,
                        "daily_capped_at": capped_at,
                        "daily_cap": dyn_cap,
                        "days_left": days_left,
                        "reset_at": reset_at,
                        "hours_until_daily_reset": hours_until_daily,
                        "hours_until_weekly_reset": hours_until_weekly,
                    }
                )
            return {"total": len(out), "active_index": self.active_index, "keys": out}

    def reload(self):
        """Re-read the keys file and merge in any newly added keys."""
        with self._lock:
            new_keys = self._load()
            existing = set(self.keys)
            for key in new_keys:
                if key not in existing:
                    self.keys.append(key)
                    self.state.append(
                        {"status": "active", "exhausted_at": None, "last_error": None}
                    )
                    self.usage_samples[len(self.keys) - 1] = []
                    self.daily_capped_at[len(self.keys) - 1] = None
                    self.dynamic_cap[len(self.keys) - 1] = None
                    self.daily_baseline[len(self.keys) - 1] = None
                    self.latest_usage[len(self.keys) - 1] = None
                    existing.add(key)


def upstream_error(status, payload):
    message = "Ollama Cloud request failed"
    try:
        decoded = json.loads(payload.decode("utf-8", errors="replace"))
        if isinstance(decoded.get("error"), str):
            message = decoded["error"]
        elif isinstance(decoded.get("error"), dict):
            message = decoded["error"].get("message", message)
        elif decoded.get("message"):
            message = str(decoded["message"])
    except (ValueError, AttributeError):
        text = payload.decode("utf-8", errors="replace").strip()
        if text:
            message = text[:500]

    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return GatewayError(
            HTTPStatus.BAD_GATEWAY,
            "Ollama Cloud rejected OLLAMA_API_KEY (upstream status %s)." % status,
            "upstream_authentication_error",
        )
    return GatewayError(status, message[:1000], "upstream_api_error")


class UsageClient:
    """Reads per-key weekly usage fraction from OLLAMA_BASE_URL/api/usage.

    Ollama Cloud exposes ``GET /api/usage`` (Bearer-authed with the Ollama key)
    returning ``{"limits":{"weekly":{"usage":<0.0-1.0>, ...}, ...}}``. The gateway
    uses the weekly fraction to route to the least-used key and to enforce a
    rolling daily cap. Results are cached per-key for USAGE_POLL_SECONDS so we
    don't hit the upstream on every request. On any error the cached value is
    left unchanged (stale data is safer than no data) and None is returned for
    a never-seen key. Key text is never logged.
    """

    def __init__(self, config, clock=time.monotonic, opener=urlopen):
        self.config = config
        self._clock = clock
        self._opener = opener
        self._lock = threading.Lock()
        # index -> {"usage": float|None, "fetched_at": float|None}
        self._cache = {}

    def _fetch(self, key):
        request = Request(
            self.config.ollama_base_url + "/api/usage",
            method="GET",
            headers={
                "Authorization": "Bearer " + key,
                "Accept": "application/json",
                "User-Agent": "ollama-claude-desktop-gateway/1.0",
            },
        )
        with self._opener(request, timeout=getattr(self.config, "request_timeout", 10)) as response:
            payload = json.load(response)
        weekly = (payload or {}).get("limits", {}).get("weekly", {})
        usage = weekly.get("usage")
        if isinstance(usage, (int, float)):
            return float(usage)
        return None

    def get(self, index, key):
        """Return the cached weekly usage fraction for a key, refreshing if stale.

        Returns None if usage has never been successfully fetched for this key
        (e.g. upstream unreachable). Errors never raise: routing falls back to
        the least-used known value or to round-robin if all are unknown.
        """
        now = self._clock()
        poll = getattr(self.config, "usage_poll_seconds", 60)
        with self._lock:
            entry = self._cache.get(index)
            fresh = (
                entry is not None
                and entry.get("fetched_at") is not None
                and now - entry["fetched_at"] < poll
            )
            if fresh:
                return entry.get("usage")
        # Fetch outside the lock so concurrent fetches of different keys don't
        # serialize; a per-key race just re-fetches harmlessly.
        try:
            usage = self._fetch(key)
        except Exception:
            return entry.get("usage") if entry else None
        with self._lock:
            self._cache[index] = {"usage": usage, "fetched_at": now}
        return usage

    def snapshot(self):
        with self._lock:
            return {
                index: dict(entry) for index, entry in self._cache.items()
            }


class OllamaClient:
    def __init__(self, config):
        self.config = config
        self._models = None
        self._models_at = 0.0
        self._model_lock = threading.Lock()

    def _open(self, path, method="GET", body=None, api_key=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            self.config.ollama_base_url + path,
            method=method,
            data=data,
            headers={
                "Authorization": "Bearer " + (api_key or self.config.ollama_api_key),
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ollama-claude-desktop-gateway/1.0",
            },
        )
        try:
            return urlopen(request, timeout=self.config.request_timeout)
        except HTTPError as exc:
            payload = exc.read()
            raise upstream_error(exc.code, payload) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise GatewayError(
                HTTPStatus.BAD_GATEWAY,
                "Could not reach Ollama Cloud: %s" % getattr(exc, "reason", exc),
                "upstream_connection_error",
            ) from exc

    def list_models(self, force=False, api_key=None):
        with self._model_lock:
            fresh = time.monotonic() - self._models_at < self.config.model_cache_seconds
            if self._models is not None and fresh and not force:
                return list(self._models)
            response = self._open("/api/tags", api_key=api_key)
            try:
                payload = json.load(response)
            finally:
                response.close()
            models = payload.get("models", [])
            self._models = [item for item in models if item.get("model") or item.get("name")]
            self._models_at = time.monotonic()
            return list(self._models)

    def chat(self, body, api_key=None):
        response = self._open("/api/chat", method="POST", body=body, api_key=api_key)
        try:
            return json.load(response)
        finally:
            response.close()

    def chat_stream(self, body, api_key=None):
        response = self._open("/api/chat", method="POST", body=body, api_key=api_key)

        def chunks():
            try:
                for raw_line in response:
                    line = raw_line.strip()
                    if line:
                        yield json.loads(line.decode("utf-8"))
            finally:
                response.close()

        return chunks()


def model_name(item):
    return item.get("model") or item.get("name")


def direct_alias(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "model"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:6]
    return "claude-ollama-%s-%s" % (slug, digest)


def anthropic_family_tier(name):
    """Choose Claude Desktop's picker tier for an Ollama model.

    This is UI routing metadata, not a claim that the model is made by Anthropic.
    """
    lowered = name.lower()
    if any(marker in lowered for marker in ("397b", "675b", "120b", "pro", "ultra", "glm-5.2", "minimax-m3")):
        return "opus"
    if any(marker in lowered for marker in ("20b", "30b", "nano", "flash")):
        return "haiku"
    return "sonnet"


class ModelRegistry:
    """Expose Claude-looking aliases while retaining access to every cloud model."""

    def __init__(self, client, config, pool=None):
        self.client = client
        self.config = config
        self.pool = pool
        self._aliases = {}

    def _build(self, force=False):
        api_key = None
        if self.pool is not None:
            api_key = self.pool.current()
        upstream = self.client.list_models(force=force, api_key=api_key)
        available = {model_name(item): item for item in upstream}
        aliases = {}

        for alias, target in self.config.route_overrides.items():
            if target in available:
                aliases[alias] = target
            else:
                LOG.warning("Configured route %s -> %s is not available", alias, target)

        for name in available:
            aliases[direct_alias(name)] = name

        self._aliases = aliases
        return upstream, aliases

    def resolve(self, requested):
        upstream, aliases = self._build()
        available = {model_name(item) for item in upstream}
        if requested in aliases:
            return aliases[requested]
        if requested in available:
            return requested
        upstream, aliases = self._build(force=True)
        available = {model_name(item) for item in upstream}
        if requested in aliases:
            return aliases[requested]
        if requested in available:
            return requested
        raise GatewayError(
            HTTPStatus.BAD_REQUEST,
            "Unknown model '%s'. Call GET /v1/models for available aliases." % requested,
            "invalid_request_error",
        )

    def list_for_anthropic(self, force=False):
        upstream, aliases = self._build(force=force)
        metadata = {model_name(item): item for item in upstream}
        records = []
        route_labels = {
            "claude-sonnet-4-6": "Sonnet route",
            "claude-opus-4-8": "Opus route",
            "claude-haiku-4-5-20251001": "Haiku route",
        }
        ordered_aliases = list(self.config.route_overrides) + sorted(
            alias for alias in aliases if alias not in self.config.route_overrides
        )
        for alias in ordered_aliases:
            target = aliases.get(alias)
            if not target:
                continue
            item = metadata.get(target, {})
            label = route_labels.get(alias, "direct")
            records.append(
                {
                    "id": alias,
                    "display_name": "Ollama: %s (%s)" % (target, label),
                    "created_at": item.get("modified_at", "2026-01-01T00:00:00Z"),
                    "type": "model",
                    "anthropic_family_tier": (
                        alias.split("-")[1]
                        if alias in self.config.route_overrides
                        else anthropic_family_tier(target)
                    ),
                    "is_family_default": alias in self.config.route_overrides,
                }
            )
        return records


def flatten_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (int, float, bool)):
        return str(content)
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text", ""))
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, dict) and block.get("type") == "image":
                parts.append("[image returned by tool]")
            elif block is not None:
                parts.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(part for part in parts if part)
    return str(content)


def system_text(system):
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n\n".join(
            str(block.get("text", ""))
            for block in system
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def translate_messages(messages):
    translated = []
    tool_names = {}

    for message in messages:
        role = message.get("role")
        content = message.get("content", "")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            raise GatewayError(HTTPStatus.BAD_REQUEST, "Message content must be a string or list.", "invalid_request_error")

        if role in ("system", "developer"):
            translated.append({"role": "system", "content": flatten_text(blocks)})
            continue

        if role in ("tool", "function"):
            outgoing = {"role": "tool", "content": flatten_text(blocks)}
            tool_name = message.get("name") or message.get("tool_name")
            if tool_name:
                outgoing["tool_name"] = tool_name
            translated.append(outgoing)
            continue

        if role in ("assistant", "ai"):
            texts = []
            thinking = []
            calls = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    texts.append(str(block.get("text", "")))
                elif kind in ("thinking", "redacted_thinking"):
                    if block.get("thinking"):
                        thinking.append(str(block["thinking"]))
                elif kind == "tool_use":
                    tool_id = block.get("id")
                    name = block.get("name")
                    if tool_id and name:
                        tool_names[tool_id] = name
                    calls.append(
                        {
                            "function": {
                                "name": name,
                                "arguments": block.get("input", {}),
                            }
                        }
                    )
            outgoing = {"role": "assistant", "content": "\n".join(texts)}
            if thinking:
                outgoing["thinking"] = "\n".join(thinking)
            if calls:
                outgoing["tool_calls"] = calls
            translated.append(outgoing)
            continue

        if role not in ("user", "human"):
            LOG.warning("Unsupported message role: %r", role)
            raise GatewayError(
                HTTPStatus.BAD_REQUEST,
                "Unsupported message role '%s'." % role,
                "invalid_request_error",
            )

        texts = []
        images = []
        tool_messages = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text", "")))
            elif kind == "image":
                source = block.get("source", {})
                if source.get("type") != "base64" or not source.get("data"):
                    raise GatewayError(
                        HTTPStatus.BAD_REQUEST,
                        "Only base64 image inputs are supported by this gateway.",
                        "invalid_request_error",
                    )
                images.append(source["data"])
            elif kind == "tool_result":
                tool_id = block.get("tool_use_id", "")
                result = flatten_text(block.get("content"))
                if block.get("is_error"):
                    result = "Tool error: " + result
                tool_message = {"role": "tool", "content": result}
                if tool_id in tool_names:
                    tool_message["tool_name"] = tool_names[tool_id]
                tool_messages.append(tool_message)
            elif kind in ("document", "search_result"):
                texts.append(flatten_text(block))

        translated.extend(tool_messages)
        if texts or images or not tool_messages:
            outgoing = {"role": "user", "content": "\n".join(texts)}
            if images:
                outgoing["images"] = images
            translated.append(outgoing)

    return translated


def translate_tools(tools, tool_choice):
    translated = []
    requested_name = None
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "none":
            return []
        if tool_choice.get("type") == "tool":
            requested_name = tool_choice.get("name")

    for tool in tools or []:
        if tool.get("type") not in (None, "custom"):
            continue
        name = tool.get("name")
        if not name or (requested_name and name != requested_name):
            continue
        translated.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
        )
    return translated


def to_ollama_request(payload, registry):
    requested_model = payload.get("model")
    if not requested_model:
        raise GatewayError(HTTPStatus.BAD_REQUEST, "model is required", "invalid_request_error")
    messages = translate_messages(payload.get("messages", []))
    system = system_text(payload.get("system"))
    if system:
        messages.insert(0, {"role": "system", "content": system})

    body = {
        "model": registry.resolve(requested_model),
        "messages": messages,
        "stream": bool(payload.get("stream", False)),
    }
    tools = translate_tools(payload.get("tools"), payload.get("tool_choice"))
    if tools:
        body["tools"] = tools

    options = {}
    if payload.get("max_tokens") is not None:
        options["num_predict"] = int(payload["max_tokens"])
    for name in ("temperature", "top_p", "top_k"):
        if payload.get(name) is not None:
            options[name] = payload[name]
    if payload.get("stop_sequences"):
        options["stop"] = payload["stop_sequences"]
    if options:
        body["options"] = options

    output_format = payload.get("output_config", {}).get("format")
    if isinstance(output_format, dict):
        if output_format.get("type") == "json_schema" and output_format.get("schema"):
            body["format"] = output_format["schema"]
        elif output_format.get("type") == "json_object":
            body["format"] = "json"
    return body


def parse_arguments(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            return {"value": value}
    return {}


def tool_content_blocks(tool_calls):
    blocks = []
    for call in tool_calls or []:
        function = call.get("function", {})
        blocks.append(
            {
                "type": "tool_use",
                "id": "toolu_" + uuid.uuid4().hex,
                "name": function.get("name", "unknown_tool"),
                "input": parse_arguments(function.get("arguments", {})),
            }
        )
    return blocks


def stop_reason(response, has_tools):
    if has_tools:
        return "tool_use"
    reason = response.get("done_reason")
    if reason in ("length", "max_tokens"):
        return "max_tokens"
    return "end_turn"


def anthropic_response(response, requested_model):
    message = response.get("message", {})
    content = []
    text = message.get("content") or ""
    if text:
        content.append({"type": "text", "text": text})
    tools = tool_content_blocks(message.get("tool_calls"))
    content.extend(tools)
    if not content:
        content.append({"type": "text", "text": ""})
    return {
        "id": "msg_" + uuid.uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": requested_model,
        "content": content,
        "stop_reason": stop_reason(response, bool(tools)),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(response.get("prompt_eval_count") or 0),
            "output_tokens": int(response.get("eval_count") or 0),
        },
    }


def is_exhausted(exc, config):
    """True if a GatewayError from the upstream looks like a quota/usage failure."""
    if exc.status in config.exhausted_statuses:
        return True
    if 400 <= exc.status < 500:
        message = (exc.message or "").lower()
        if any(pattern and pattern in message for pattern in config.exhausted_patterns):
            return True
    return False


def all_exhausted_error():
    return GatewayError(
        HTTPStatus.SERVICE_UNAVAILABLE,
        "All Ollama Cloud API keys are exhausted. Add a key to the keys file and "
        "POST /keys/reload, or wait for the cooldown reset.",
        "all_keys_exhausted",
    )


class GatewayApp:
    def __init__(self, config, client=None, usage_client=None, reset_anchor=None):
        self.config = config
        self.usage_client = usage_client or UsageClient(config)
        self.reset_anchor = reset_anchor or ResetAnchor(config)
        self.pool = KeyPool(
            config, usage_client=self.usage_client, reset_anchor=self.reset_anchor
        )
        self.client = client or OllamaClient(config)
        self.registry = ModelRegistry(self.client, config, self.pool)

    def with_rotation(self, fn):
        self.pool.revive_expired()
        self.pool.refresh_usage()
        attempts = 0
        while attempts < self.pool.size():
            index, key = self.pool.acquire()
            if key is None:
                if not self.pool.advance():
                    break
                continue
            try:
                return fn(key)
            except GatewayError as exc:
                if is_exhausted(exc, self.config):
                    self.pool.mark_exhausted(index, (exc.status, exc.message))
                    if not self.pool.advance():
                        break
                    attempts += 1
                    continue
                raise
        raise all_exhausted_error()

    def chat_with_rotation(self, body):
        return self.with_rotation(lambda key: self.client.chat(body, api_key=key))

    def chat_stream_with_rotation(self, body):
        return self.with_rotation(lambda key: self.client.chat_stream(body, api_key=key))

    def list_models_with_rotation(self, force=False):
        return self.with_rotation(lambda key: self.client.list_models(force=force, api_key=key))


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OllamaClaudeGateway/1.0"
    app = None

    def log_request(self, code="-", size="-"):
        # Never log headers, bodies, query values, or malformed request lines.
        path = urlparse(getattr(self, "path", "")).path[:200]
        LOG.info("%s %s %s -> %s", self.client_address[0], getattr(self, "command", "?"), path, code)

    def log_error(self, _fmt, *_args):
        LOG.warning("%s rejected a malformed HTTP request", self.client_address[0])

    def log_message(self, _fmt, *_args):
        pass

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Expose-Headers", "request-id")

    def _json(self, status, payload, request_id=None):
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("request-id", request_id or "req_" + uuid.uuid4().hex)
        if self.close_connection:
            self.send_header("Connection", "close")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(encoded)

    def _error(self, error):
        # Authentication may be rejected before a POST body is consumed. Closing
        # prevents those bytes from being parsed as a second HTTP request.
        self.close_connection = True
        self._json(
            error.status,
            {"type": "error", "error": {"type": error.error_type, "message": error.message}},
        )

    def _authorized(self):
        expected = self.app.config.gateway_api_key
        bearer = self.headers.get("Authorization", "")
        if bearer.lower().startswith("bearer "):
            candidate = bearer[7:].strip()
        else:
            candidate = self.headers.get("x-api-key", "").strip()
        return bool(candidate) and hmac.compare_digest(candidate, expected)

    def _require_auth(self):
        if not self._authorized():
            raise GatewayError(HTTPStatus.UNAUTHORIZED, "Invalid gateway API key.", "authentication_error")

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.", "invalid_request_error") from exc
        if length <= 0:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "A JSON request body is required.", "invalid_request_error")
        if length > MAX_BODY_BYTES:
            raise GatewayError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large.", "invalid_request_error")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "Request body must be valid JSON.", "invalid_request_error") from exc

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def do_HEAD(self):
        if urlparse(self.path).path not in ("/", "/health"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/", "/health"):
                self._json(
                    HTTPStatus.OK,
                    {"status": "ok", "service": "ollama-claude-desktop-gateway", "version": "1.0"},
                )
                return
            self._require_auth()
            if path == "/keys":
                self._json(HTTPStatus.OK, self.app.pool.snapshot())
                return
            if path == "/usage":
                self.app.pool.refresh_usage()
                self._json(HTTPStatus.OK, self.app.pool.snapshot())
                return
            if path == "/v1/models":
                query = parse_qs(urlparse(self.path).query)
                try:
                    limit = max(1, min(1000, int(query.get("limit", [1000])[0])))
                except ValueError:
                    limit = 1000
                models = self.app.registry.list_for_anthropic()[:limit]
                self._json(
                    HTTPStatus.OK,
                    {
                        "data": models,
                        "has_more": False,
                        "first_id": models[0]["id"] if models else None,
                        "last_id": models[-1]["id"] if models else None,
                    },
                )
                return
            if path.startswith("/v1/models/"):
                model_id = path[len("/v1/models/") :]
                models = self.app.registry.list_for_anthropic()
                found = next((item for item in models if item["id"] == model_id), None)
                if not found:
                    raise GatewayError(HTTPStatus.NOT_FOUND, "Model not found.", "not_found_error")
                self._json(HTTPStatus.OK, found)
                return
            raise GatewayError(HTTPStatus.NOT_FOUND, "Endpoint not found.", "not_found_error")
        except GatewayError as exc:
            self._error(exc)
        except Exception:
            LOG.exception("Unhandled GET failure")
            self._error(GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal gateway error."))

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        request_id = "req_" + uuid.uuid4().hex
        try:
            self._require_auth()
            if path == "/keys/reload":
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    length = 0
                if length > 0:
                    self.rfile.read(length)
                self.app.pool.reload()
                self._json(HTTPStatus.OK, self.app.pool.snapshot(), request_id)
                return
            payload = self._read_json()
            if path == "/v1/messages/count_tokens":
                text = system_text(payload.get("system"))
                for message in payload.get("messages", []):
                    text += "\n" + flatten_text(message.get("content"))
                self._json(HTTPStatus.OK, {"input_tokens": max(1, (len(text) + 3) // 4)}, request_id)
                return
            if path != "/v1/messages":
                raise GatewayError(HTTPStatus.NOT_FOUND, "Endpoint not found.", "not_found_error")

            upstream_body = to_ollama_request(payload, self.app.registry)
            if payload.get("stream"):
                chunks = self.app.chat_stream_with_rotation(upstream_body)
                self._stream(chunks, payload["model"], request_id)
            else:
                response = self.app.chat_with_rotation(upstream_body)
                self._json(HTTPStatus.OK, anthropic_response(response, payload["model"]), request_id)
        except GatewayError as exc:
            self._error(exc)
        except BrokenPipeError:
            LOG.info("Client disconnected from request %s", request_id)
        except Exception:
            LOG.exception("Unhandled POST failure for request %s", request_id)
            try:
                self._error(GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal gateway error."))
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _sse(self, event, payload):
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(("event: %s\ndata: %s\n\n" % (event, data)).encode("utf-8"))
        self.wfile.flush()

    def _stream(self, chunks, requested_model, request_id):
        message_id = "msg_" + uuid.uuid4().hex
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("request-id", request_id)
        self._cors_headers()
        self.end_headers()
        self.close_connection = True

        self._sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": message_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": requested_model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )

        block_index = 0
        text_open = False
        had_block = False
        used_tool = False
        final_chunk = {}
        try:
            for chunk in chunks:
                final_chunk = chunk
                message = chunk.get("message", {})
                text = message.get("content") or ""
                if text:
                    if not text_open:
                        self._sse(
                            "content_block_start",
                            {"type": "content_block_start", "index": block_index, "content_block": {"type": "text", "text": ""}},
                        )
                        text_open = True
                        had_block = True
                    self._sse(
                        "content_block_delta",
                        {"type": "content_block_delta", "index": block_index, "delta": {"type": "text_delta", "text": text}},
                    )
                elif message.get("thinking"):
                    # Keep Claude's SSE connection active without exposing private
                    # reasoning traces that Ollama returns separately from content.
                    self._sse("ping", {"type": "ping"})

                calls = message.get("tool_calls") or []
                if calls:
                    if text_open:
                        self._sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
                        block_index += 1
                        text_open = False
                    for call in calls:
                        function = call.get("function", {})
                        tool_id = "toolu_" + uuid.uuid4().hex
                        self._sse(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": block_index,
                                "content_block": {"type": "tool_use", "id": tool_id, "name": function.get("name", "unknown_tool"), "input": {}},
                            },
                        )
                        arguments = json.dumps(parse_arguments(function.get("arguments", {})), ensure_ascii=False, separators=(",", ":"))
                        self._sse(
                            "content_block_delta",
                            {"type": "content_block_delta", "index": block_index, "delta": {"type": "input_json_delta", "partial_json": arguments}},
                        )
                        self._sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
                        block_index += 1
                        had_block = True
                        used_tool = True
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:
            LOG.exception("Ollama stream failed for request %s", request_id)
            self._sse(
                "error",
                {"type": "error", "error": {"type": "upstream_api_error", "message": "Ollama stream ended unexpectedly."}},
            )
            return

        if text_open:
            self._sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
        elif not had_block:
            self._sse(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            )
            self._sse("content_block_stop", {"type": "content_block_stop", "index": 0})

        self._sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason(final_chunk, used_tool), "stop_sequence": None},
                # Ollama's final streaming chunk carries both counts; include
                # input_tokens so clients (Claude Code's session usage) report
                # input tokens instead of 0.
                "usage": {
                    "input_tokens": int(final_chunk.get("prompt_eval_count") or 0),
                    "output_tokens": int(final_chunk.get("eval_count") or 0),
                },
            },
        )
        self._sse("message_stop", {"type": "message_stop"})


def make_handler(app):
    class BoundGatewayHandler(GatewayHandler):
        pass

    BoundGatewayHandler.app = app
    return BoundGatewayHandler


def main():
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = Config()
        app = GatewayApp(config)
        models = app.registry.list_for_anthropic(force=True)
        server = ThreadingHTTPServer((config.host, config.port), make_handler(app))
    except GatewayError as exc:
        LOG.error(exc.message)
        return 1
    except OSError as exc:
        LOG.error("Could not start gateway: %s", exc)
        return 1

    def stop_server(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop_server)
    signal.signal(signal.SIGTERM, stop_server)
    LOG.info("Gateway listening on http://%s:%s", config.host, config.port)
    LOG.info("Discovered %s Claude-compatible Ollama routes", len(models))
    try:
        server.serve_forever()
    finally:
        server.server_close()
        LOG.info("Gateway stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
