"""Usage guard: block exactly at the subscription limit, on fresh data.

The only blocking point is a subscription usage window at/over the threshold
(default 100% used = 0% left). No account-level extra-usage or credit policy
is enforced.

Usage evidence lives in this plugin's own cache and is refreshed on a freshness
TTL, bounded by a per-source minimum interval and by any rate-limit backoff.
Every guarded ingress shares that cache, and concurrent ones collapse into a
single read, so the guard's own request rate cannot rate-limit the endpoint it
reads. A read that fails or is rate-limited keeps the last good snapshot and
decides on it; evidence that is stale, missing or malformed denies
(fail-closed), so a long run never acts on usage information the guard could
not confirm. A past ``reset_at`` alone is not such evidence: the last confirmed
reading decides, and only a window at/over the threshold stays guarded until a
fresh snapshot reports a future reset.

Every source is read through the documented
``agent.account_usage.fetch_account_usage``, so no credential reaches this plugin
and no usage endpoint is called from here. Note that upstream's Anthropic parser
(until NousResearch/hermes-agent#139916) scales any ``utilization`` <= 1 by 100
while that payload's values are percentages, so a 1% window arrives as 100%. Such
a lone 100% is treated as unconfirmed rather than full (see
``_mark_unconfirmed_full``). Refusal replies are marked
usage_guard_blocked so host auxiliary paths reject them before provider dispatch.

Where the guard checks a request:

- every main-loop dispatch (``llm_execution``): chat turns, subagent turns, cron
  jobs, background reviews, kanban workers, plugin session forks and side
  questions, and MoA turns (the running preset's enabled slots are checked);
- ``delegate_task`` (``pre_tool_call``): a spawn or continue is refused up front
  when a provider the children would use is confirmed at its limit, instead of
  starting children that are each refused;
- auxiliary calls (compression, titles, vision, MoA advisors, prompt-cache
  keep-alives, the goal judge, ...): refused through ``auxiliary_execution`` on a
  Hermes that has that middleware kind; on one that does not, they are observed
  through ``pre_auxiliary_call`` and every call that reached a provider at its
  limit is logged and counted in ``/usage-guard``.

A provider plugin that enforces the same limit itself is handed over: the
Claude subscription plugin's ``extra_usage`` ``ask``/``stop`` refuses before a
billed request on every path, auxiliary calls included, so the guard stops
gating that provider while it is set (see ``_native_guard``). Other clients,
in-flight requests and credential mismatches remain outside this guard.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Optional

LOG = logging.getLogger("plugins.usage-guard")

DEFAULT_PROVIDER_KEYS: list[str] = [
    "anthropic",
    "openai-codex",
]

# provider-id -> account_usage data-source key. Stock fetchers exist for
# "anthropic", "openai-codex" and "openrouter"; custom provider plugins can
# expose their own fetch_account_usage hook and are gated by listing their
# provider id here (or in the provider_keys/provider_sources settings).
DEFAULT_PROVIDER_SOURCES: dict[str, str] = {
    "anthropic": "anthropic",
    "openai-codex": "openai-codex",
}

# data-source key -> value scale. The host contract for
# ``AccountUsageWindow.used_percent`` is a percentage (its producers clamp to
# 0-100). A source that reports 0-1 fractions must be declared here, or a full
# window (1.0) would read as 1% and never block.
DEFAULT_SOURCE_SCALES: dict[str, str] = {
    "anthropic": "percent",
    "openai-codex": "percent",
    "openrouter": "percent",
}

# data-source key -> smallest safe interval between two network reads, in
# seconds. The providers differ by orders of magnitude, so one global floor
# either starves the freshest source or hammers the most sensitive one:
#
#   anthropic      The OAuth usage endpoint has a small hourly budget per
#                  account that Claude Code itself and every other usage tool
#                  on the machine draw from. Pollers reading it every 30-60s
#                  are documented to hit a persistent 429 loop (and to starve
#                  Claude Code's own usage panel), so ~3 minutes is the
#                  smallest cadence that keeps working.
#   openai-codex   Same class of undocumented backend usage budget; the Codex
#                  TUI's own poller is known to hit 429 there.
#   openrouter     Publishes its limits (20 requests/minute on the free tier,
#                  scaling with credit balance) and tolerates far more.
#
# A source that is not declared here falls back to ``min_fetch_interval_s``.
DEFAULT_SOURCE_MIN_INTERVALS: dict[str, float] = {
    "anthropic": 180.0,
    "openai-codex": 180.0,
    "openrouter": 30.0,
}

# How a usage refusal is delivered to the agent.
#   notice  a synthetic assistant message explaining the refusal. The turn ends
#           there; Hermes sees a normal answer, so a configured fallback provider
#           is NOT tried.
#   empty   an empty assistant message. Hermes's empty-response recovery retries
#           (the retries are refused again at zero cost) and then activates the
#           profile's fallback provider. With no fallback configured the turn ends
#           as "(empty)", so enable this only on profiles that have one. The reason
#           is written to the log either way.
REFUSAL_MODES = ("notice", "empty")

DEFAULTS: dict[str, Any] = {
    "refusal_mode": "notice",
    "provider_keys": list(DEFAULT_PROVIDER_KEYS),
    "provider_sources": dict(DEFAULT_PROVIDER_SOURCES),
    "source_scales": dict(DEFAULT_SOURCE_SCALES),
    "source_min_intervals": dict(DEFAULT_SOURCE_MIN_INTERVALS),
    # Deny when ANY window's used_percent >= threshold (100 = fully used).
    # 100 = the only blocking point is the subscription limit itself (0% left);
    # extra usage may stay enabled on the accounts.
    "threshold_percent": 100.0,
    # Freshness target: evidence older than this triggers a refresh, subject to
    # min_fetch_interval_s (the hard rate cap) and any rate-limit backoff. There
    # is no per-request refresh mode: every guarded ingress shares one cache and
    # concurrent ones collapse into a single network read per interval.
    "max_cache_age_s": 60.0,
    # While a refresh is failing or rate-limited, the last good snapshot stays
    # usable for up to this long instead of refusing the request. 0 disables it
    # (a failed refresh then follows the stale-data policy immediately).
    "stale_grace_s": 900.0,
    # On the stale path, wait at most this long (seconds) for the refresh to
    # land before applying the stale-data policy. 0 disables the wait.
    "poll_wait_timeout_s": 20.0,
    # Hard floor between two network reads of one source, enforced across
    # processes through the cache. This is what keeps the usage endpoint from
    # rate-limiting us when several ingresses (main turn, auxiliary calls, MoA
    # slots, subagents) are guarded at once. 0 disables the floor.
    "min_fetch_interval_s": 30.0,
    # False: deny on stale/missing/unavailable data (recommended). True: allow.
    "fail_open": False,
    # Near-the-wall behaviour. Both read the cache only (never the network).
    # Usage levels (percent used) at which a short note is added to the next
    # turn's context so the agent can wind down before the hard refusal. [] = off.
    "warn_percents": [80.0, 90.0],
    # From this usage level up (and below the threshold), cap the output budget
    # of each request at max_tokens_near_wall tokens, so a request that starts
    # inside the allowance can spill less. 0 = off (default: a cap can truncate
    # answers, so it is opt-in).
    "near_wall_percent": 90.0,
    "max_tokens_near_wall": 0,
    # Files to borrow a usage snapshot from when our own record is not fresh, so
    # the guard can decide without spending a request. The endpoints are budgeted
    # per account, not per plugin: on a machine with another reader, whoever read
    # last holds the fresher numbers. Empty (the default) disables borrowing.
    "hydrate_from_paths": [],
}

# Chat-facing refusals. Desktop and gateways render these as markdown.
_NOTICE_REFUSED = (
    "⏸ **usage-guard did not send this request** to `{provider}`.\n\n"
    "**Why:** {why} — at or over your limit of {threshold:.0f}% used.\n\n"
    "**What to do**\n"
    "- Switch to a provider that is not guarded with `/model`.\n"
    "- Or wait for the reset: the next fresh reading lifts this refusal.\n"
    "- Autonomous runs (`/goal`, cron) should pause until the reset instead of retrying.\n\n"
    "Nothing was sent, so no paid overage was spent."
)
_NOTICE_UNAVAILABLE = (
    "⏸ **usage-guard did not send this request** to `{provider}`: it cannot confirm your "
    "remaining allowance, because {reason}.\n\n"
    "**What to do**\n"
    "- This is usually temporary. Check the reading with `hermes usage --provider {provider}`.\n"
    "- To send requests while the reading is unavailable, set `fail_open: true`. This turns "
    "the check off for every guarded provider.\n\n"
    "Nothing was sent."
)
_NOTICE_CONFIG = (
    "⏸ **usage-guard did not send this request**: its settings are invalid. The "
    "`plugins.usage-guard` log names the setting.\n\n"
    "**What to do:** fix `plugins.entries.usage-guard.settings`, or turn the plugin off with "
    "`hermes plugins disable usage-guard`. Nothing was sent."
)
_NOTICE_INTERNAL = (
    "⏸ **usage-guard did not send this request** after an internal error. The details are in "
    "the `plugins.usage-guard` log. It refused as a precaution, so nothing was sent."
)
_NOTICE_MALFORMED = (
    "⏸ **usage-guard did not send this request**: the request payload was malformed. "
    "Nothing was sent."
)
_NOTICE_MOA = (
    "⏸ **usage-guard did not send this request**: the MoA preset could not be resolved, so "
    "its providers cannot be checked against the usage policy. Check the `moa` section of "
    "config.yaml. Nothing was sent."
)

# Plain-language causes for the unavailable-evidence notice.
_REASON_TEXT = {
    "fetch-error": "the usage endpoint did not answer",
    "no fresh snapshot": "there is no recent usage reading yet",
    "invalid allowance evidence": "the usage reading is empty or unreadable",
    "invalid window": "a usage window in the reading is malformed",
    "unconfirmed reset": "a window's reset time has passed and no fresh reading has confirmed it",
    "Codex server limit": "Codex reports its limit is already reached",
}


def _describe_reason(reason: str) -> str:
    if reason in _REASON_TEXT:
        return _REASON_TEXT[reason]
    if reason.startswith("malformed"):
        return "the usage data is malformed (see the plugins.usage-guard log)"
    return "the usage data reports an unrecognised state (see the plugins.usage-guard log)"


_CACHE_DIRNAME = "usage-guard"
_CACHE_FILENAME = "usage.json"
_CACHE_LOCK_TIMEOUT_S = 10.0

# Rate-limit backoff on a rejected refresh: honour Retry-After, never wait less
# than an exponentially growing floor, cap the wait, and add jitter so several
# processes sharing one endpoint do not retry in lockstep.
_BACKOFF_BASE_S = 30.0
_BACKOFF_MAX_S = 900.0
_BACKOFF_JITTER = 0.2

# In-process lock; the file lock below covers cross-process (desktop backend
# and gateway share HERMES_HOME). RLock would hide nesting bugs; the merge
# helper below never nests _locked.
_cache_thread_lock = threading.Lock()

# Cross-platform advisory file lock: fcntl on POSIX, msvcrt on Windows.
try:
    import fcntl

    def _lock_fh(fh) -> None:
        # Non-blocking: _locked() retries on a deadline, so a stuck holder
        # can never hang a guarded request past _CACHE_LOCK_TIMEOUT_S.
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_fh(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
except ImportError:  # pragma: no cover - windows path
    try:
        import msvcrt

        def _lock_fh(fh) -> None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)

        def _unlock_fh(fh) -> None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except ImportError:  # pragma: no cover - no advisory locking available
        def _lock_fh(fh) -> None:
            pass

        def _unlock_fh(fh) -> None:
            pass


@contextlib.contextmanager
def _locked(path: str):
    """Hold the cache's advisory lock (bounded wait, thread + process safe)."""
    fh = open(path + ".lock", "a+")
    try:
        deadline = time.monotonic() + _CACHE_LOCK_TIMEOUT_S
        while True:
            try:
                _lock_fh(fh)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("usage-guard cache lock timed out") from None
                time.sleep(0.02)
        yield
    finally:
        try:
            _unlock_fh(fh)
        except Exception:
            pass
        fh.close()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp; naive values are read as UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cache_path() -> str:
    """The guard's cache file: its own plugin data dir, which follows the profile.

    ``plugin_data_dir`` resolves the active Hermes home per call (context
    override, then ``HERMES_HOME``, then the platform default), so two profiles
    sharing a machine keep separate usage evidence. The hand-rolled path below
    is the same layout for a Hermes that predates that helper.
    """
    try:
        from plugins.plugin_storage import plugin_data_dir

        return str(plugin_data_dir(_CACHE_DIRNAME) / _CACHE_FILENAME)
    except Exception:
        home = os.environ.get("HERMES_HOME", "").strip() or os.path.join(
            os.path.expanduser("~"), ".hermes"
        )
        return os.path.join(home, "plugin-data", _CACHE_DIRNAME, _CACHE_FILENAME)


def _read_cache(path: Optional[str] = None) -> dict[str, Any]:
    """Read the cache under the advisory lock; returns {} when absent/corrupt."""
    full = path or _cache_path()
    try:
        with _locked(full):
            with open(full, "r", encoding="utf-8") as fh:
                data = json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception:
        LOG.debug("usage-guard cache read failed", exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def _merge_into_cache(source_key: str, record: dict[str, Any],
                      path: Optional[str] = None) -> None:
    """Merge one provider record into the on-disk cache atomically.

    The read-modify-write runs under the advisory file lock (plus the
    in-process lock), so concurrent pollers — same process or the desktop
    backend and gateway sharing HERMES_HOME — cannot drop each other's
    provider records.
    """
    full = path or _cache_path()
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with _cache_thread_lock, _locked(full):
        try:
            with open(full, "r", encoding="utf-8") as fh:
                disk = json.load(fh)
            if not isinstance(disk, dict):
                disk = {}
        except FileNotFoundError:
            disk = {}
        except Exception:
            LOG.debug("usage-guard cache read during merge failed", exc_info=True)
            disk = {}
        providers = disk.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        providers[source_key] = record
        disk["providers"] = providers
        disk["schema"] = 1
        tmp = f"{full}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(disk, fh, sort_keys=True)
        os.replace(tmp, full)


def _write_cache(cache: dict[str, Any], path: Optional[str] = None) -> None:
    """Replace the whole cache under the advisory lock (unique tmp + replace)."""
    full = path or _cache_path()
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with _cache_thread_lock, _locked(full):
            tmp = f"{full}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, sort_keys=True)
            os.replace(tmp, full)
    except Exception:
        LOG.debug("usage-guard cache write failed", exc_info=True)


# ── snapshot → cache record (our own serialization) ─────────────────────────

def _window_record(window: Any) -> Optional[dict[str, Any]]:
    label = getattr(window, "label", None)
    used = getattr(window, "used_percent", None)
    reset_at = getattr(window, "reset_at", None)
    if not isinstance(label, str) or not label:
        return None
    if used is None or isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    record: dict[str, Any] = {"label": label, "used_percent": float(used)}
    if isinstance(reset_at, datetime):
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=timezone.utc)
        record["reset_at"] = reset_at.astimezone(timezone.utc).isoformat()
    return record


def _snapshot_record(snapshot: Any) -> dict[str, Any]:
    """Flatten an AccountUsageSnapshot-shaped object into a JSON record."""
    if snapshot is None:
        return {"ok": False, "reason": "no-data"}
    if not isinstance(getattr(snapshot, "fetched_at", None), datetime):
        return {"ok": False, "reason": "malformed-snapshot"}
    fetched_at = snapshot.fetched_at
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    reason = getattr(snapshot, "unavailable_reason", None)
    windows: list[dict[str, Any]] = []
    codex_rate_blocked = False
    if not reason:
        for window in getattr(snapshot, "windows", None) or ():
            record = _window_record(window)
            if record is not None:
                windows.append(record)
        raw = getattr(snapshot, "raw", None) or {}
        if not isinstance(raw, dict):
            return {"ok": False, "reason": "malformed-raw-usage"}
        # Core/provider adapters may expose only the classic four windows.
        # Preserve *all* account usage windows, including OAuth-app and
        # overage-included/model-entitlement buckets. These OAuth JSON values
        # are percentages, unlike fractional unified response-header values.
        for key, bucket in raw.items():
            if key != "five_hour" and key != "seven_day" and not key.startswith("seven_day_"):
                continue
            if bucket is None:
                continue
            if not isinstance(bucket, dict):
                return {"ok": False, "reason": "malformed-raw-window"}
            used = bucket.get("utilization")
            if used is None:
                continue
            if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used) or used < 0:
                return {"ok": False, "reason": "malformed-raw-window"}
            window = {"label": key, "used_percent": float(used)}
            reset = bucket.get("resets_at")
            if reset is not None:
                if _parse_ts(reset) is None:
                    return {"ok": False, "reason": "malformed-raw-reset"}
                window["reset_at"] = reset
            windows.append(window)
        limits = raw.get("limits")
        if limits is not None:
            if not isinstance(limits, list):
                return {"ok": False, "reason": "malformed-limits"}
            for limit in limits:
                if not isinstance(limit, dict):
                    return {"ok": False, "reason": "malformed-limit"}
                used = limit.get("percent")
                if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used) or used < 0:
                    return {"ok": False, "reason": "malformed-limit"}
                # Conservatively gate every published limit. Scope metadata is
                # not enough to prove the next model/context is exempt.
                window = {"label": "limit:" + str(limit.get("kind") or "unknown"), "used_percent": float(used)}
                reset = limit.get("resets_at")
                if reset is not None:
                    if _parse_ts(reset) is None:
                        return {"ok": False, "reason": "malformed-limit-reset"}
                    window["reset_at"] = reset
                windows.append(window)
        # Codex raw data carries main, per-model and review-specific limits.
        # Conservatively gate all scopes rather than assume a model is exempt.
        groups = []
        for key in ("rate_limit", "code_review_rate_limit"):
            group = raw.get(key)
            if group is not None:
                if not isinstance(group, dict):
                    return {"ok": False, "reason": "malformed-codex-limit"}
                groups.append((key, group))
        additional = raw.get("additional_rate_limits")
        if additional is not None:
            if not isinstance(additional, list):
                return {"ok": False, "reason": "malformed-codex-additional-limits"}
            for group in additional:
                if not isinstance(group, dict):
                    return {"ok": False, "reason": "malformed-codex-limit"}
                inner = group.get("rate_limit", group)
                if not isinstance(inner, dict):
                    return {"ok": False, "reason": "malformed-codex-limit"}
                groups.append((str(group.get("id") or "additional"), inner))
        for label, group in groups:
            for flag in ("allowed", "limit_reached"):
                if flag in group and not isinstance(group[flag], bool):
                    return {"ok": False, "reason": "malformed-codex-limit-flag"}
            codex_rate_blocked |= group.get("allowed") is False or group.get("limit_reached") is True
            for key in ("primary_window", "secondary_window"):
                bucket = group.get(key)
                if bucket is None:
                    continue
                if not isinstance(bucket, dict):
                    return {"ok": False, "reason": "malformed-codex-window"}
                used = bucket.get("used_percent")
                if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used) or used < 0:
                    return {"ok": False, "reason": "malformed-codex-window"}
                window = {"label": "codex:" + label + ":" + key, "used_percent": float(used)}
                reset = bucket.get("reset_at")
                if reset is not None:
                    parsed = _parse_ts(reset) if isinstance(reset, str) else None
                    if parsed is not None:
                        window["reset_at"] = parsed.isoformat()
                    elif (isinstance(reset, (int, float)) and not isinstance(reset, bool)
                          and math.isfinite(reset)):
                        try:
                            window["reset_at"] = datetime.fromtimestamp(reset, timezone.utc).isoformat()
                        except (OverflowError, OSError, ValueError):
                            return {"ok": False, "reason": "malformed-codex-reset"}
                    else:
                        return {"ok": False, "reason": "malformed-codex-reset"}
                windows.append(window)
        if not windows:
            return {"ok": False, "reason": "no-usable-windows"}
    return {
        "ok": True,
        "fetched_at": fetched_at.astimezone(timezone.utc).isoformat(),
        "plan": getattr(snapshot, "plan", None),
        "unavailable_reason": reason if isinstance(reason, str) else None,
        "windows": windows,
        "codex_rate_blocked": codex_rate_blocked,
    }


# ── policy evaluation ────────────────────────────────────────────────────────

def _fresh(record: Optional[dict[str, Any]], max_age_s: float, now: Optional[datetime] = None) -> bool:
    if not record:
        return False
    fetched = _parse_ts(record.get("fetched_at"))
    if fetched is None:
        return False
    now = now or _now_utc()
    try:
        age = (now - fetched).total_seconds()
    except OverflowError:
        return False
    return 0.0 <= age <= max_age_s


def _evidence_age_s(record: Optional[dict[str, Any]], now: datetime) -> Optional[float]:
    """Seconds since the snapshot's windows were captured, or None if unknown."""
    if not isinstance(record, dict):
        return None
    fetched = _parse_ts(record.get("fetched_at"))
    if fetched is None:
        return None
    try:
        age = (now - fetched).total_seconds()
    except OverflowError:
        return None
    return age if age >= 0.0 else None


_stale_evidence_lock = threading.Lock()
_stale_evidence_warned: set[str] = set()


def _warn_stale_evidence_once(source_key: str, age: float) -> None:
    """Log once per source that decisions are using the last good snapshot.

    A rate limit or a transport error is not evidence that allowance changed, so
    the guard keeps deciding on the last snapshot it actually read. The warning
    makes that visible without turning it into a refusal.
    """
    with _stale_evidence_lock:
        if source_key in _stale_evidence_warned:
            return
        _stale_evidence_warned.add(source_key)
    LOG.warning(
        "usage-guard: using the last usage reading for %s (%.0fs old) because the usage endpoint "
        "is rate-limiting or failing; the limit check still applies to that reading.",
        source_key, age,
    )


def _failure_record(
    source_key: str, previous: dict[str, Any], exc: Optional[BaseException]
) -> dict[str, Any]:
    """Build the record for a failed refresh WITHOUT discarding good evidence.

    The windows and their ``fetched_at`` are carried forward: a rate limit says
    nothing about allowance, and ``_decide_provider`` decides how long the last
    good snapshot stays usable (``stale_grace_s``).

    A backoff is set on a 429 — from ``Retry-After`` when the host passes one —
    and on an empty read that raised nothing at all (``exc`` is None). The host
    reports a rate limit and a missing credential the same way, so the guard
    cannot tell them apart, and backing off is the safe reading of both. A
    backoff suppresses new reads rather than refusing requests.
    """
    failures = previous.get("consecutive_failures")
    failures = failures + 1 if isinstance(failures, int) and not isinstance(failures, bool) else 1
    record: dict[str, Any] = {
        "ok": False,
        "unavailable_reason": "fetch-error",
        "last_error_at": _now_utc().isoformat(),
        "consecutive_failures": failures,
        "windows": list(previous.get("windows") or []),
        "fetched_at": previous.get("fetched_at"),
    }
    for carried in ("codex_rate_blocked",):
        if carried in previous:
            record[carried] = previous[carried]
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 429 or exc is None:
        retry_after = (getattr(getattr(exc, "response", None), "headers", {}) or {}).get("Retry-After")
        try:
            requested = float(retry_after) if retry_after else 0.0
        except (TypeError, ValueError):
            requested = 0.0
        grown = min(_BACKOFF_BASE_S * (2 ** (failures - 1)), _BACKOFF_MAX_S)
        backoff_s = min(max(requested, grown), _BACKOFF_MAX_S)
        # Jitter (derived from uuid4, so no extra import) spreads retries across
        # the desktop backend and the gateway sharing one endpoint.
        backoff_s *= 1.0 + _BACKOFF_JITTER * ((uuid.uuid4().int % 1000) / 1000.0)
        record["backoff_until"] = (_now_utc() + timedelta(seconds=backoff_s)).isoformat()
        if status == 429:
            LOG.warning(
                "usage-guard: the usage endpoint rate-limited %s; pausing refreshes for %.0fs "
                "(the last good reading still applies)",
                source_key, backoff_s,
            )
        else:
            LOG.warning(
                "usage-guard: the read for %s came back empty; keeping the last reading (%.0fs old) "
                "and pausing refreshes for %.0fs",
                source_key, _evidence_age_s(previous, _now_utc()) or 0.0, backoff_s,
            )
    return record


# ── a 100% Anthropic reading that may really be 1% ──────────────────────────

_UNCONFIRMED_FULL_REASON = (
    "Anthropic reports a window at 100%, which Hermes also reports for 1% until "
    "hermes-agent#139916; with extra usage off, Anthropic stops requests itself at a real 100%"
)


def _same_window(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("label") != b.get("label"):
        return False
    ra, rb = _parse_ts(a.get("reset_at")), _parse_ts(b.get("reset_at"))
    return ra is not None and rb is not None and abs((ra - rb).total_seconds()) <= 600


def _mark_unconfirmed_full(record: dict[str, Any], previous: Optional[dict[str, Any]], snapshot: Any) -> dict[str, Any]:
    """Flag Anthropic windows read at exactly 100% that may really be 1%.

    Anthropic reports whole percentages, so only 100.0 is ambiguous. Usage never goes
    down inside one window, so an earlier reading of the same window (same label and
    reset) above 1% proves a later 100% is real. No private Hermes code is inspected to
    tell a fixed core apart: on one, the only cost is that a first reading of a full
    window passes while extra usage is off, and Anthropic refuses that request itself.
    Refusing on an unproven 100% locked a profile out: the refusal kept usage at 1%,
    and every later read said 100% again until the window reset.
    """
    if (not record.get("windows") or getattr(snapshot, "provider", None) != "anthropic"
            or getattr(snapshot, "source", None) != "oauth_usage_api"):
        return record
    details = getattr(snapshot, "details", None) or ()
    record["extra_usage"] = any(isinstance(d, str) and d.startswith("Extra usage:") for d in details)
    prior = [w for w in ((previous or {}).get("windows") or []) if isinstance(w, dict)]
    for window in record["windows"]:
        if window.get("used_percent") != 100.0:
            continue
        proven = any(
            _same_window(window, p) and not p.get("unconfirmed_full")
            and isinstance(p.get("used_percent"), (int, float)) and not isinstance(p.get("used_percent"), bool)
            and 1.0 < float(p["used_percent"]) <= 100.0
            for p in prior
        )
        if not proven:
            window["unconfirmed_full"] = True
    return record


def _discounted(record: Optional[dict[str, Any]], window: Any) -> bool:
    """An unconfirmed 100% counts only when extra usage could start spending."""
    return (isinstance(window, dict) and window.get("unconfirmed_full") is True
            and (record or {}).get("extra_usage") is not True)


def _exhausted_windows(
    record: Optional[dict[str, Any]], threshold_percent: float, now: Optional[datetime] = None
) -> list[dict[str, Any]]:
    """Windows at/over threshold (any reset state). Callers decide policy:
    `_decide_provider` denies on past resets before consulting this list."""
    now = now or _now_utc()
    hits: list[dict[str, Any]] = []
    for window in (record or {}).get("windows") or []:
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        if float(used) < threshold_percent:
            continue
        if _discounted(record, window):
            continue
        hits.append(window)
    return hits


def _fmt_reset(window: dict[str, Any]) -> str:
    reset_at = _parse_ts(window.get("reset_at"))
    if reset_at is None:
        return "unknown"
    local = reset_at.astimezone()
    return local.strftime("%Y-%m-%d %H:%M %Z")


# ── background poller (at most one in flight per provider, bounded) ─────────

_poll_lock = threading.Lock()
_poll_inflight: set[str] = set()


def _spawn_poll(source_key: str, fetcher: Callable[[], Any], sync_timeout_s: float = 0.0) -> bool:
    """Start one bounded background fetch; returns False if one is in flight.

    With ``sync_timeout_s`` > 0 the caller waits up to that many seconds for
    the fetch to finish, so the decision can use the refreshed snapshot
    instead of denying on stale data.
    """
    with _poll_lock:
        already_inflight = source_key in _poll_inflight
        if not already_inflight:
            _poll_inflight.add(source_key)
    if already_inflight:
        # Never hold the lock while waiting: the worker needs it to finish.
        deadline = time.monotonic() + sync_timeout_s
        while time.monotonic() < deadline:
            with _poll_lock:
                if source_key not in _poll_inflight:
                    break
            time.sleep(0.05)
        return False

    def _run() -> None:
        previous = _read_cache().get("providers", {}).get(source_key)
        previous = previous if isinstance(previous, dict) else {}
        try:
            snapshot = fetcher()
            record = _mark_unconfirmed_full(_snapshot_record(snapshot), previous, snapshot)
            if not record.get("windows"):
                # An empty read is not evidence about allowance: the host reports a
                # rate limit and a missing credential the same way, so the guard
                # cannot tell them apart. When there is a snapshot to carry, carry
                # it (windows + fetched_at + a backoff) so the exhaustion interlock
                # keeps applying to the last good evidence and a rate limit stops
                # refusing requests. With nothing to carry the record stands as
                # read, keeping the existing fail-closed policy.
                record = (_failure_record(source_key, previous, None)
                          if previous.get("windows")
                          else {"ok": False, "reason": "no-usable-windows"}
                          if record.get("ok") and not record.get("unavailable_reason")
                          else record)
        except Exception as exc:
            LOG.debug("usage-guard poll for %s failed", source_key, exc_info=True)
            # A failed refresh keeps the last good evidence and never refuses a
            # request on its own; only a 429 sets a backoff, and a backoff
            # suppresses new reads rather than denying dispatch.
            record = _failure_record(source_key, previous, exc)
        record["last_attempt_at"] = _now_utc().isoformat()
        record["polled_at"] = _now_utc().isoformat()
        try:
            _merge_into_cache(source_key, record)
        except Exception:
            LOG.debug("usage-guard cache update for %s failed", source_key, exc_info=True)
        finally:
            with _poll_lock:
                _poll_inflight.discard(source_key)

    try:
        # Run inside a copy of the caller's context: Hermes scopes per-turn
        # secrets in ContextVars, and a bare thread starts with an empty context,
        # so under a multiplexed gateway the fetcher's get_secret() would raise
        # UnscopedSecretError and every read would fail.
        context = contextvars.copy_context()
        thread = threading.Thread(
            target=context.run, args=(_run,), name=f"usage-guard-poll-{source_key}", daemon=True
        )
        thread.start()
        if sync_timeout_s > 0.0:
            # Bounded wait so the caller can decide on the refreshed snapshot
            # instead of denying on stale data.
            thread.join(timeout=sync_timeout_s)
        return True
    except Exception:
        with _poll_lock:
            _poll_inflight.discard(source_key)
        return False


# ── config ───────────────────────────────────────────────────────────────────

def _clean_string_list(value: Any) -> Optional[list[str]]:
    if not isinstance(value, list):
        return None
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or item != item.strip():
            return None
        cleaned.append(item)
    return cleaned


def _clean_sources(value: Any) -> Optional[dict[str, str]]:
    if not isinstance(value, dict):
        return None
    sources: dict[str, str] = {}
    for key, mapped in value.items():
        if (
            not isinstance(key, str) or not key
            or not isinstance(mapped, str) or not mapped
        ):
            return None
        sources[key] = mapped
    return sources


def _clean_scales(value: Any) -> Optional[dict[str, str]]:
    """Validate ``source_scales``: data-source key -> 'percent' | 'fraction'."""
    if not isinstance(value, dict):
        return None
    scales: dict[str, str] = {}
    for key, scale in value.items():
        if not isinstance(key, str) or not key:
            return None
        if scale not in ("percent", "fraction"):
            return None
        scales[key] = scale
    return scales


def _clean_intervals(value: Any) -> Optional[dict[str, float]]:
    """Validate ``source_min_intervals``: data-source key -> seconds (>= 0)."""
    if not isinstance(value, dict):
        return None
    intervals: dict[str, float] = {}
    for key, seconds in value.items():
        if not isinstance(key, str) or not key:
            return None
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            return None
        if not math.isfinite(seconds) or seconds < 0:
            return None
        intervals[key] = float(seconds)
    return intervals


def _source_interval(source_key: str, settings: dict[str, Any]) -> float:
    """The hard floor between two reads of this source, in seconds.

    Providers differ by orders of magnitude, so the declared per-source value
    wins and an undeclared source falls back to the global floor.
    """
    declared = settings.get("source_min_intervals") or {}
    if source_key in declared:
        return float(declared[source_key])
    return float(settings["min_fetch_interval_s"])


def _clean_paths(raw: Any) -> Optional[list[str]]:
    """A list of file paths, or None when the setting is malformed.

    Paths are not checked here: a file that is missing, unreadable or foreign is
    a runtime condition, ignored with a debug line, not a broken policy.
    """
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if not isinstance(raw, (list, tuple)):
        return None
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return None
        if item.strip():
            out.append(item.strip())
    return out


def _threshold(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 0 <= value <= 100 else None


def _max_age(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    age = float(value)
    return age if math.isfinite(age) and age >= 0 else None


def _clean_levels(value: Any) -> Optional[list[float]]:
    """A list of usage levels in (0, 100], sorted and de-duplicated; None if malformed."""
    if not isinstance(value, (list, tuple)):
        return None
    levels: list[float] = []
    for item in value:
        level = _threshold(item)
        if level is None or level <= 0:
            return None
        levels.append(level)
    return sorted(set(levels))


def _read_settings(get_config: Callable[[str, Any], Any]) -> tuple[dict[str, Any], bool]:
    """Read and validate settings. Returns (settings, config_ok).

    A malformed setting falls back to its default (and flags config_ok=False,
    which the middleware treats as a deny) rather than silently weakening the
    guard.
    """
    settings = dict(DEFAULTS)
    config_ok = True
    try:
        raw_keys = get_config("provider_keys", DEFAULT_PROVIDER_KEYS)
        keys = _clean_string_list(raw_keys)
        if keys is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "provider_keys", raw_keys)
        else:
            settings["provider_keys"] = keys

        raw_sources = get_config("provider_sources", DEFAULT_PROVIDER_SOURCES)
        sources = _clean_sources(raw_sources)
        if sources is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "provider_sources", raw_sources)
        else:
            settings["provider_sources"] = sources

        raw_scales = get_config("source_scales", DEFAULT_SOURCE_SCALES)
        scales = _clean_scales(raw_scales)
        if scales is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "source_scales", raw_scales)
        else:
            settings["source_scales"] = scales

        threshold = _threshold(get_config("threshold_percent", DEFAULTS["threshold_percent"]))
        if threshold is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid; guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "threshold_percent")
        else:
            settings["threshold_percent"] = threshold

        max_age = _max_age(get_config("max_cache_age_s", DEFAULTS["max_cache_age_s"]))
        if max_age is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid; guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "max_cache_age_s")
        else:
            settings["max_cache_age_s"] = max_age

        poll_wait = _max_age(get_config("poll_wait_timeout_s", DEFAULTS["poll_wait_timeout_s"]))
        if poll_wait is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid; guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "poll_wait_timeout_s")
        else:
            settings["poll_wait_timeout_s"] = poll_wait

        stale_grace = _max_age(get_config("stale_grace_s", DEFAULTS["stale_grace_s"]))
        if stale_grace is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid; guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "stale_grace_s")
        else:
            settings["stale_grace_s"] = stale_grace

        min_interval = _max_age(get_config("min_fetch_interval_s", DEFAULTS["min_fetch_interval_s"]))
        if min_interval is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid; guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "min_fetch_interval_s")
        else:
            settings["min_fetch_interval_s"] = min_interval

        raw_intervals = get_config("source_min_intervals", DEFAULT_SOURCE_MIN_INTERVALS)
        intervals = _clean_intervals(raw_intervals)
        if intervals is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "source_min_intervals", raw_intervals)
        else:
            settings["source_min_intervals"] = intervals

        refusal_mode = get_config("refusal_mode", DEFAULTS["refusal_mode"])
        if isinstance(refusal_mode, str):
            refusal_mode = refusal_mode.strip().lower()
        if refusal_mode not in REFUSAL_MODES:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "refusal_mode", refusal_mode)
        else:
            settings["refusal_mode"] = refusal_mode

        fail_open = get_config("fail_open", DEFAULTS["fail_open"])
        if not isinstance(fail_open, bool):
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "fail_open", fail_open)
        else:
            settings["fail_open"] = fail_open

        raw_borrow = get_config("hydrate_from_paths", DEFAULTS["hydrate_from_paths"])
        borrow = _clean_paths(raw_borrow)
        if borrow is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "hydrate_from_paths", raw_borrow)
        else:
            settings["hydrate_from_paths"] = borrow

        raw_warn = get_config("warn_percents", DEFAULTS["warn_percents"])
        warn = _clean_levels(raw_warn)
        if warn is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "warn_percents", raw_warn)
        else:
            settings["warn_percents"] = warn

        near = _threshold(get_config("near_wall_percent", DEFAULTS["near_wall_percent"]))
        if near is None:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid; guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "near_wall_percent")
        else:
            settings["near_wall_percent"] = near

        cap = get_config("max_tokens_near_wall", DEFAULTS["max_tokens_near_wall"])
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
            config_ok = False
            LOG.warning("usage-guard: setting %s is invalid (%r); guarded requests are refused until it is fixed in plugins.entries.usage-guard.settings", "max_tokens_near_wall", cap)
        else:
            settings["max_tokens_near_wall"] = cap


    except Exception:
        config_ok = False
        LOG.warning("usage-guard: settings could not be read; guarded requests are refused until plugins.entries.usage-guard.settings is fixed")
    return settings, config_ok


# ── decision ────────────────────────────────────────────────────────────────

class _Decision:
    __slots__ = ("allow", "notice", "reason", "exhausted")

    def __init__(self, allow: bool, notice: str = "", reason: str = "", exhausted: bool = False) -> None:
        self.allow = allow
        self.notice = notice
        self.reason = reason
        # True only when a reading shows a window at or over the threshold: the
        # one refusal the cache alone can vouch for (no read, no clock).
        self.exhausted = exhausted


_undeclared_source_lock = threading.Lock()
_undeclared_sources_warned: set[str] = set()


# Every ``unavailable_reason`` this plugin writes itself. A reason outside this
# set came from the core's own fetcher, which reports it deliberately — the
# account has no subscription usage surface (an Anthropic API-key account, whose
# limits the OAuth usage endpoint does not publish). See ``_decide_provider``.
_OWN_UNAVAILABLE_REASONS = frozenset({
    "fetch-error", "no-data", "no-usable-windows",
    "malformed-snapshot", "malformed-raw-usage", "malformed-raw-window",
    "malformed-raw-reset", "malformed-limits", "malformed-limit",
    "malformed-limit-reset", "malformed-codex-limit", "malformed-codex-limit-flag",
    "malformed-codex-window", "malformed-codex-reset",
    "malformed-codex-additional-limits",
})


def _warn_undeclared_source_once(source_key: str, record: Any) -> None:
    """Flag an unclassified source whose values look like fractions (0-1).

    ``used_percent`` is a percentage per the host contract, so 1.0 means 1% used;
    a source that actually reports fractions would read a full window as 1% and
    never block. Only sources absent from ``source_scales`` are flagged, and only
    when every window value is <= 1 — a genuine idle account is indistinguishable,
    so this is a warning, not a denial.
    """
    windows = record.get("windows") if isinstance(record, dict) else None
    if not isinstance(windows, list) or not windows:
        return
    values: list[float] = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if isinstance(used, (int, float)) and not isinstance(used, bool) and math.isfinite(used):
            values.append(float(used))
    if not values or any(value > 1.0 for value in values):
        return
    with _undeclared_source_lock:
        if source_key in _undeclared_sources_warned:
            return
        _undeclared_sources_warned.add(source_key)
    LOG.warning(
        "usage-guard: source %s is not declared in source_scales and reports only values <= 1, so "
        "they are read as percentages (1.0 = 1%% used). If this source reports fractions, "
        "declare it in source_scales as 'fraction'.",
        source_key,
    )


_no_usage_surface_warned: set[str] = set()


def _warn_no_usage_surface_once(source_key: str, reason: str) -> None:
    """Name a source the core reports as having no account-usage surface, once.

    The guard gates subscription usage; a provider whose account has none (an
    Anthropic API-key account) is passed through rather than refused, so the user
    is told why it is not being guarded instead of being blocked.
    """
    if source_key in _no_usage_surface_warned:
        return
    _no_usage_surface_warned.add(source_key)
    LOG.warning(
        "usage-guard: source %s reports no account usage to guard (%s), so requests for its "
        "providers are not gated. Remove the provider from provider_keys to silence this message.",
        source_key, reason,
    )


_gating_lock = threading.Lock()
_gating_logged = False
_ungated_logged: set[str] = set()


def _log_gating_once(settings: dict[str, Any]) -> None:
    """Name what the guard gates, once per process.

    An installed-but-unconfigured guard is otherwise indistinguishable in the
    logs from one that is gating and finding nothing to block: the provider list
    it runs on is invisible, so a provider missing from it looks like a working
    guard that never fires.
    """
    global _gating_logged
    with _gating_lock:
        if _gating_logged:
            return
        _gating_logged = True
    LOG.info(
        "usage-guard active: gating providers %s (usage sources: %s); threshold %.0f%% used, fail_open=%s",
        list(settings["provider_keys"]), dict(settings["provider_sources"]),
        settings["threshold_percent"], settings["fail_open"],
    )


def _log_ungated_once(provider: str) -> None:
    """Say once per provider that a dispatch passed through because it is not gated."""
    with _gating_lock:
        if provider in _ungated_logged:
            return
        _ungated_logged.add(provider)
    LOG.info(
        "usage-guard: provider %r is not gated (not listed in provider_keys), so its requests "
        "pass through unchanged", provider,
    )


def _scaled_record(record: Optional[dict[str, Any]], scale: str) -> Optional[dict[str, Any]]:
    """Copy a record with every window normalized to the guard's percentage scale.

    ``percent`` (the host contract) passes through untouched; ``fraction`` scales
    0-1 values by 100. Non-numeric values are left for the window validator to
    reject, so a malformed source can never be silently compared.
    """
    if not isinstance(record, dict) or scale != "fraction":
        return record
    windows = record.get("windows")
    if not isinstance(windows, list):
        return record
    scaled: list[Any] = []
    for window in windows:
        if isinstance(window, dict):
            used = window.get("used_percent")
            if isinstance(used, (int, float)) and not isinstance(used, bool) and math.isfinite(used):
                window = {**window, "used_percent": float(used) * 100.0}
        scaled.append(window)
    return {**record, "windows": scaled}


def _borrowed_windows_ok(windows: Any) -> bool:
    """Every window must satisfy the guard's percentage contract.

    A borrowed file is foreign data, so an out-of-range value is rejected rather
    than compared: a file written on a 0-1 scale must not read as an exhausted
    window, nor as a free one.
    """
    if not isinstance(windows, list) or not windows:
        return False
    for window in windows:
        if not isinstance(window, dict):
            return False
        used = window.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            return False
        if not 0.0 <= float(used) <= 100.0:
            return False
    return True


_borrowed_warned: set[str] = set()


def _warn_borrowed_once(source_key: str, path: str) -> None:
    """Name the file a decision borrowed from, once per source and file."""
    key = f"{source_key}\x00{path}"
    if key in _borrowed_warned:
        return
    _borrowed_warned.add(key)
    LOG.info(
        "usage-guard: using the snapshot in %s for %s instead of reading the endpoint",
        path, source_key,
    )


def _borrow_snapshot(
    source_key: str, settings: dict[str, Any], max_age_s: float, now: datetime
) -> Optional[tuple[dict[str, Any], str]]:
    """A recent record for this source from a file the user named, or None.

    The usage endpoints are budgeted per account, not per plugin, so a machine
    with two readers overruns the budget and whoever read last holds the fresher
    numbers. This reads a file the user points at — any file carrying the
    documented shape — instead of spending a request of our own. It is off by
    default (``hydrate_from_paths`` is empty), consulted only when our own record
    is not fresh, never written into our cache, and the exhaustion interlock
    applies to whatever it returns.
    """
    for raw_path in settings.get("hydrate_from_paths") or ():
        path = os.path.expanduser(str(raw_path))
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            LOG.debug("usage-guard: could not read the snapshot at %s", path, exc_info=True)
            continue
        providers = data.get("providers") if isinstance(data, dict) else None
        record = providers.get(source_key) if isinstance(providers, dict) else None
        if not isinstance(record, dict) or not _borrowed_windows_ok(record.get("windows")):
            continue
        candidate = dict(record)
        if not candidate.get("fetched_at"):
            candidate["fetched_at"] = data.get("fetched_at")   # a file-level stamp
        if not _fresh(candidate, max_age_s, now):
            continue
        return candidate, path
    return None


def _reading_evidence(source_key: str) -> str:
    """The cached reading a refusal was based on, for the log: age, read error, windows."""
    try:
        record = _read_cache().get("providers", {}).get(source_key)
        if not isinstance(record, dict):
            return " [no cached reading]"
        age = _evidence_age_s(record, _now_utc())
        windows = ", ".join(
            f"{w.get('label')}={w.get('used_percent')}%@{w.get('reset_at')}"
            for w in record.get("windows") or [] if isinstance(w, dict))
        return (f" [reading_age_s={None if age is None else round(age)} "
                f"read_error={record.get('unavailable_reason') or None} windows={windows or None}]")
    except Exception:  # evidence is best-effort; never let logging change a decision
        return " [reading unavailable]"


def _decide_provider(
    provider: str, source_key: str, settings: dict[str, Any], config_ok: bool,
    now: Optional[datetime] = None, spawn_poll: bool = True,
) -> _Decision:
    now = now or _now_utc()
    record = _read_cache().get("providers", {}).get(source_key)
    if not isinstance(record, dict):
        record = None

    # A snapshot cannot be called stale before the guard is permitted to replace
    # it: the freshness window is never shorter than this source's own read floor.
    # With a 60s window and a 180s floor, every dispatch landing in between found
    # the record stale, asked for a refresh, was refused by the floor, and then
    # denied for "no fresh snapshot" — while a good snapshot sat on disk. The
    # exhaustion interlock is unaffected: it applies to whatever record is read.
    fresh_window = max(float(settings["max_cache_age_s"]), _source_interval(source_key, settings))

    # A rate limit or a transport error is not evidence about allowance, so it
    # never refuses a request on its own. While a refresh is failing, the last
    # good snapshot stays usable for up to ``stale_grace_s`` and the exhaustion
    # interlock applies to it unchanged; the backoff only suppresses new reads.
    backoff_until = _parse_ts((record or {}).get("backoff_until")) if isinstance(record, dict) else None
    backing_off = backoff_until is not None and backoff_until > now
    evidence_age = _evidence_age_s(record, now)
    last_read_failed = bool((record or {}).get("unavailable_reason"))
    stale_usable = (
        evidence_age is not None
        and evidence_age <= settings["stale_grace_s"]
        and (backing_off or last_read_failed)
    )

    if not backing_off and not _fresh(record, fresh_window, now):
        # Before spending a request, take a recent reading someone else already
        # made if the user pointed us at one. Whoever read last has the fresher
        # numbers, and the endpoint's budget is shared by account.
        borrowed = _borrow_snapshot(source_key, settings, fresh_window, now)
        if borrowed is not None:
            record, borrowed_path = borrowed
            _warn_borrowed_once(source_key, borrowed_path)
        elif spawn_poll:
            # Refresh bounded-synchronously so the decision uses fresh data
            # instead of denying the first request after the cache ages out.
            # Concurrent callers — same process or another — share this one
            # read: the claim below is atomic and the others wait for it.
            _spawn_poll_for_source(
                source_key,
                sync_timeout_s=settings["poll_wait_timeout_s"],
                min_interval_s=_source_interval(source_key, settings),
            )
            refreshed = _read_cache().get("providers", {}).get(source_key)
            if isinstance(refreshed, dict):
                record = refreshed
        # Re-evaluate on the record the refresh produced: a read that failed
        # marks the record and keeps its windows, and those windows are what
        # decides — so a refresh that could not land never refuses on its own.
        backoff_until = _parse_ts(record.get("backoff_until")) if isinstance(record, dict) else None
        backing_off = backoff_until is not None and backoff_until > now
        evidence_age = _evidence_age_s(record, now)
        last_read_failed = bool((record or {}).get("unavailable_reason"))
        stale_usable = (
            evidence_age is not None
            and evidence_age <= settings["stale_grace_s"]
            and (backing_off or last_read_failed)
        )

    if not _fresh(record, fresh_window, _now_utc()) and not stale_usable:
        reason = (
            record.get("unavailable_reason")
            if isinstance(record, dict) and record.get("unavailable_reason")
            else "no fresh snapshot"
        )
        if settings["fail_open"] and config_ok:
            return _Decision(True, reason=reason)
        return _Decision(
            False,
            _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason(reason)),
            reason=reason,
        )

    if stale_usable and not _fresh(record, fresh_window, _now_utc()):
        _warn_stale_evidence_once(source_key, evidence_age or 0.0)

    # A source the core reports as having no usage surface (a reason this plugin
    # did not write, and no windows) has no subscription usage to guard: an
    # Anthropic API-key account publishes no limits on the OAuth usage endpoint.
    # Refusing there would block a healthy account the guard has no business
    # gating, so the provider passes and the source is named once. This plugin's
    # own failure and malformed-snapshot reasons keep the policy below.
    record_reason = str((record or {}).get("unavailable_reason") or "")
    if (record_reason and not (record or {}).get("windows")
            and record_reason not in _OWN_UNAVAILABLE_REASONS):
        _warn_no_usage_surface_once(source_key, record_reason)
        return _Decision(True, reason=f"no account usage surface ({record_reason})")

    # The latest read failed and left no windows to evaluate: there is nothing
    # to decide on, so the unavailable policy applies (fail_open honored).
    if isinstance(record, dict) and record.get("unavailable_reason") and not record.get("windows"):
        reason = str(record.get("unavailable_reason"))
        if settings["fail_open"] and config_ok:
            return _Decision(True, reason=reason)
        return _Decision(
            False,
            _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason(reason)),
            reason=reason,
        )

    # Normalize to the guard's percentage scale before validating: the host
    # contract is a percentage, a declared fractional source is scaled ×100, and
    # an out-of-range result denies below instead of being compared.
    source_scale = settings["source_scales"].get(source_key, "percent")
    if source_key not in settings["source_scales"]:
        _warn_undeclared_source_once(source_key, record)
    record = _scaled_record(record, source_scale)

    windows = record.get("windows")
    if not isinstance(windows, list) or not windows:
        # Reached only with no usable evidence at all: the staleness policy
        # above accepts a within-grace snapshot whose latest refresh failed
        # (``ok`` false, windows carried forward), so a populated window list is
        # the actual requirement.
        return _Decision(False, _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason("invalid allowance evidence")), "invalid allowance evidence")
    for window in windows:
        if not isinstance(window, dict):
            return _Decision(False, _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason("invalid window")), "invalid window")
        used = window.get("used_percent")
        reset = window.get("reset_at")
        if (isinstance(used, bool) or not isinstance(used, (int, float))
                or not math.isfinite(used) or used < 0 or used > 100
                or (reset is not None and _parse_ts(reset) is None)):
            return _Decision(False, _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason("invalid window")), "invalid window")

    if source_key == "openai-codex" and record.get("codex_rate_blocked") is True:
        return _Decision(False, _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason("Codex server limit")), "Codex server limit")

    # A past reset is not proof that a low reading cleared, and a low reading is
    # not proof of a real reset either. What is knowable is the percentage: at or
    # over the limit the window stays guarded until a fresh snapshot reports a
    # future reset; under it, the request passes. Refusing on the clock alone
    # locked out every agent whose endpoint stopped answering — the guard could
    # not distinguish "the window replenished" from "nobody told us anything".
    for window in record.get("windows") or []:
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        if float(used) < settings["threshold_percent"]:
            continue
        reset = _parse_ts(window.get("reset_at"))
        if reset is not None and reset <= now:
            return _Decision(False, _NOTICE_UNAVAILABLE.format(provider=provider, reason=_describe_reason("unconfirmed reset")), "unconfirmed reset")

    hits = _exhausted_windows(record, settings["threshold_percent"], now)
    if not hits:
        if any(_discounted(record, w) for w in record.get("windows") or []):
            return _Decision(True, reason=_UNCONFIRMED_FULL_REASON)
        return _Decision(True)
    windows_txt = "; ".join(
        f"{w.get('label')}: {float(w.get('used_percent') or 0):.0f}% used, "
        f"resets {_fmt_reset(w)}"
        for w in hits
    )
    plan = record.get("plan")
    who = f"{provider} ({plan})" if plan else provider
    return _Decision(
        False,
        _NOTICE_REFUSED.format(
            provider=who,
            why=_why_refused(hits),
            threshold=settings["threshold_percent"],
        ),
        reason=windows_txt,
        exhausted=True,
    )


def _why_refused(hits: list[dict[str, Any]]) -> str:
    """One sentence naming the windows at or over the limit, with their reset."""
    labels = [str(w.get("label") or "usage") for w in hits]
    pcts = [f"{float(w.get('used_percent') or 0):.0f}%" for w in hits]
    resets = sorted({_fmt_reset(w) for w in hits})
    if len(hits) == 1:
        return f"Your {labels[0]} window is at {pcts[0]} used (resets {resets[0]})"
    names = ", ".join(labels[:-1]) + " and " + labels[-1]
    amounts = ", ".join(pcts[:-1]) + " and " + pcts[-1]
    return f"Your {names} windows are at {amounts} used (resets {', '.join(resets)})"


def _claim_fetch_slot(source_key: str, min_interval_s: float) -> bool:
    """Atomically claim the right to read this source's usage.

    The claim is read and written under the cache's advisory file lock, so N
    concurrent guarded ingresses — several threads in one process, or the desktop
    backend and the gateway sharing HERMES_HOME — collapse into one request to
    the usage endpoint per interval instead of N. The claim is stamped before the
    fetch starts, so a second caller can tell a read is in flight (see
    ``_await_inflight``). Returns True when the caller may fetch.
    """
    if min_interval_s <= 0.0:
        return True
    full = _cache_path()
    now = _now_utc()
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with _cache_thread_lock, _locked(full):
        try:
            with open(full, "r", encoding="utf-8") as fh:
                disk = json.load(fh)
            if not isinstance(disk, dict):
                disk = {}
        except FileNotFoundError:
            disk = {}
        except Exception:
            LOG.debug("usage-guard cache read during claim failed", exc_info=True)
            disk = {}
        providers = disk.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        record = providers.get(source_key)
        last_attempt = _parse_ts(record.get("last_attempt_at")) if isinstance(record, dict) else None
        if last_attempt is not None:
            try:
                if (now - last_attempt).total_seconds() < min_interval_s:
                    return False
            except OverflowError:
                pass
        providers[source_key] = {**(record if isinstance(record, dict) else {}),
                                 "last_attempt_at": now.isoformat()}
        disk["providers"] = providers
        disk["schema"] = 1
        tmp = f"{full}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(disk, fh, sort_keys=True)
        os.replace(tmp, full)
    return True


def _await_inflight(source_key: str, timeout_s: float) -> None:
    """Wait (bounded) for an in-flight read of this source to record its result.

    ``last_attempt_at`` is stamped when a read starts and ``polled_at`` when one
    finishes, so ``last_attempt_at > polled_at`` means a read is running — in
    another thread or another process. Waiting for it lets a concurrent caller
    decide on that result instead of refusing on the stale record. When the floor
    (not an in-flight read) is what refused the claim, this returns at once.
    """
    if timeout_s <= 0.0:
        return
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        record = _read_cache().get("providers", {}).get(source_key)
        if not isinstance(record, dict):
            return
        attempt = _parse_ts(record.get("last_attempt_at"))
        polled = _parse_ts(record.get("polled_at"))
        if attempt is None or polled is None or attempt <= polled:
            return
        time.sleep(0.1)


def _spawn_poll_for_source(
    source_key: str, sync_timeout_s: float = 0.0, min_interval_s: float = 0.0
) -> None:
    """Best-effort: start one bounded fetch of the source's usage.

    ``min_interval_s`` > 0 is a hard floor between network reads of this source.
    The slot is claimed atomically under the cache's file lock, so N concurrent
    guarded ingresses — in this process or across the desktop backend and the
    gateway sharing HERMES_HOME — collapse into a single request to the usage
    endpoint. Callers that lose the claim wait (bounded) for the winner's result
    rather than deciding on a stale record.

    The core import happens inside the worker thread — if the core module is
    absent the poll records ``fetch-error`` and the guard keeps its on-disk
    policy instead of crashing the request.

    The Anthropic source is read directly (see ``_anthropic_snapshot``): the
    host fetcher inflates any sub-1% window ×100. Every other source uses the
    host fetcher.

    With ``sync_timeout_s`` > 0 the caller waits (bounded) for the fetch so a
    fail-closed decision can be made against fresh data rather than stale
    data. The wait is capped well below a turn budget; on timeout the stale
    snapshot policy still applies.
    """

    def _fetch() -> Any:
        # Every source, including anthropic, goes through Hermes's own usage
        # route: the core fetcher resolves the provider's stored sign-in and
        # attaches it itself, so the plugin never holds a credential.
        from agent.account_usage import fetch_account_usage as core_fetch

        return core_fetch(source_key)

    if not _claim_fetch_slot(source_key, min_interval_s):
        # A read of this source is already in flight (this process or another
        # sharing HERMES_HOME), or the interval floor is still in force. Wait
        # only while one is genuinely running, so the decision can use its
        # result instead of refusing on the stale record.
        _await_inflight(source_key, sync_timeout_s)
        return

    _spawn_poll(source_key, _fetch, sync_timeout_s=sync_timeout_s)


# ── MoA (virtual provider) slots ────────────────────────────────────────────

# The slots a MoA turn fans out to when the preset names none. These mirror the
# defaults Hermes applies to an unconfigured preset; the host-contract test
# asserts they still match the core's own constants.
_MOA_DEFAULT_REFERENCE_MODELS: tuple[dict[str, str], ...] = (
    {"provider": "openai-codex", "model": "gpt-6.1-sol"},
    {"provider": "openrouter", "model": "deepseek/deepseek-v4-pro"},
)
_MOA_DEFAULT_AGGREGATOR: dict[str, str] = {
    "provider": "openrouter", "model": "anthropic/claude-opus-4.8"}


def _moa_clean_slot(slot: Any, *, include_enabled: bool = False) -> Optional[dict[str, Any]]:
    """A provider slot in the host's shape, or None when it is not one."""
    if not isinstance(slot, dict):
        return None
    provider = str(slot.get("provider") or "").strip()
    if not provider:
        return None
    clean: dict[str, Any] = {"provider": provider, "model": str(slot.get("model") or "").strip()}
    if include_enabled:
        clean["enabled"] = slot.get("enabled", True) is not False
    return clean


def _moa_normalize_preset(raw: Any) -> dict[str, Any]:
    """One preset in the shape ``_moa_slot_providers`` reads."""
    if not isinstance(raw, dict):
        raw = {}
    slots = [slot for slot in (_moa_clean_slot(item, include_enabled=True)
                               for item in (raw.get("reference_models") or [])) if slot]
    aggregator = _moa_clean_slot(raw.get("aggregator"))
    return {
        "enabled": raw.get("enabled", True) is not False,
        "reference_models": slots or [dict(slot, enabled=True) for slot in _MOA_DEFAULT_REFERENCE_MODELS],
        "aggregator": aggregator or dict(_MOA_DEFAULT_AGGREGATOR),
    }


def _normalize_moa_config(moa_raw: Any) -> dict[str, Any]:
    """Validate a raw ``moa`` config into ``{presets, default_preset}``.

    Implemented from the host's documented semantics rather than importing the
    core's own normalizer, so the guard reaches Hermes only through surfaces a
    plugin is allowed to use.
    """
    if not isinstance(moa_raw, dict):
        moa_raw = {}
    presets_raw = moa_raw.get("presets")
    presets: dict[str, dict[str, Any]] = {}
    if isinstance(presets_raw, dict):
        for name, preset in presets_raw.items():
            clean_name = str(name or "").strip()
            if clean_name:
                presets[clean_name] = _moa_normalize_preset(preset)
    if not presets:
        presets["default"] = _moa_normalize_preset(moa_raw)
    default_name = str(moa_raw.get("default_preset") or "").strip()
    if not default_name or default_name not in presets:
        default_name = next(iter(presets))
    return {"default_preset": default_name, "presets": presets}


def _moa_slot_providers(moa_raw: Any, model: Any) -> Optional[tuple[str, list[str]]]:
    """``(preset_name, slot_providers)`` for the MoA preset a turn runs, or None.

    ``slot_providers`` are the enabled reference-slot providers followed by the
    aggregator provider, in preset order. None means the preset could not be
    resolved (no core resolver, malformed config, unknown preset).
    """
    try:
        cfg = _normalize_moa_config(moa_raw)
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None
    presets = cfg.get("presets")
    if not isinstance(presets, dict) or not presets:
        return None
    name = str(model or "").strip()
    if name not in presets:
        name = str(cfg.get("default_preset") or "").strip()
    preset = presets.get(name)
    if not isinstance(preset, dict):
        return None
    providers: list[str] = []
    if preset.get("enabled", True):
        for slot in preset.get("reference_models") or []:
            if not isinstance(slot, dict) or not slot.get("enabled", True):
                continue
            provider = str(slot.get("provider") or "").strip()
            if provider:
                providers.append(provider)
    aggregator = preset.get("aggregator")
    if isinstance(aggregator, dict):
        provider = str(aggregator.get("provider") or "").strip()
        if provider:
            providers.append(provider)
    return name, providers


def _moa_preset_slots(model: Any) -> Optional[tuple[str, list[str]]]:
    """Resolve the running MoA preset's slot providers from the live config."""
    try:
        from hermes_cli.config import load_config

        moa_raw = (load_config() or {}).get("moa")
    except Exception:
        return None
    return _moa_slot_providers(moa_raw, model)


def _gate_moa(kwargs: dict[str, Any], settings: dict[str, Any], config_ok: bool,
              downstream: Callable[[Any], Any], request: Any) -> Any:
    """Gate one MoA turn: deny when any guarded preset slot's provider is exhausted.

    Stock Hermes cannot gate the advisor fan-out itself (it runs in request
    assembly, before this middleware, as an observer-only auxiliary call); the
    denial stops the aggregator dispatch and every later iteration.
    """
    resolved = _moa_preset_slots(kwargs.get("model"))
    if resolved is None:
        if settings["fail_open"] and config_ok:
            LOG.warning("usage-guard: could not resolve the MoA preset %r; allowing it because fail_open is true",
                        kwargs.get("model"))
            return downstream(request)
        LOG.warning("usage-guard: could not resolve the MoA preset %r; refusing it because its providers cannot be checked", kwargs.get("model"))
        return _blocked_response(
            kwargs.get("api_mode"), kwargs.get("model"),
            _NOTICE_MOA,
        )
    preset_name, slot_providers = resolved
    for slot_provider in slot_providers:
        if not _guarded(slot_provider, settings):
            continue
        source_key = settings["provider_sources"].get(slot_provider, slot_provider)
        decision = _decide_provider(slot_provider, source_key, settings, config_ok)
        if not decision.allow:
            LOG.warning("usage-guard refused MoA preset=%s provider=%s model=%s: %s",
                        preset_name, slot_provider, kwargs.get("model"), decision.reason)
            return _blocked_response(kwargs.get("api_mode"), kwargs.get("model"),
                                     _refusal_text(settings, config_ok, decision.notice))
    return downstream(request)


# ── providers that enforce the limit themselves ──────────────────────────────
#
# provider id -> (plugin id whose settings hold the policy, setting name, the
# values that refuse before a billed request). The Claude subscription plugin's
# ``extra_usage`` ``ask``/``stop`` (with ``extra_usage_reserve_percent`` for a
# margin) refuses on every path its provider serves, auxiliary calls included,
# and falls back to the next pooled login or ``fallback_providers``; while it is
# set, gating the same provider again only adds a second usage read. Under
# ``allow``/``notify`` (its default) nothing refuses, so the guard keeps gating
# and says how to hand over.
_NATIVE_GUARDS: dict[str, tuple[str, str, frozenset]] = {
    "claude-subscription-directsdk-experimental": (
        "claude-subscription-directsdk-experimental", "extra_usage", frozenset({"ask", "stop"})),
    "claude-subscription-directsdk": (
        "claude-subscription-directsdk", "extra_usage", frozenset({"ask", "stop"})),
}
_NATIVE_CONFIG_TTL_S = 15.0
_native_lock = threading.Lock()
_native_config_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_native_logged: set[tuple[str, str]] = set()


def _host_config() -> dict[str, Any]:
    """The active profile's config.yaml (read-only), cached briefly per profile.

    Requests run on the hot path; a 15 s cache keeps the read off it while a
    changed setting still takes effect within seconds.
    """
    try:
        from hermes_cli.config import load_config_readonly
    except Exception:
        return {}
    key = os.path.dirname(os.path.dirname(os.path.dirname(_cache_path())))
    now = time.monotonic()
    with _native_lock:
        hit = _native_config_cache.get(key)
        if hit and now - hit[0] < _NATIVE_CONFIG_TTL_S:
            return hit[1]
    try:
        config = load_config_readonly() or {}
    except Exception:
        config = {}
    config = config if isinstance(config, dict) else {}
    with _native_lock:
        _native_config_cache[key] = (now, config)
    return config


def _plugin_setting(config: dict[str, Any], plugin_id: str, name: str) -> Any:
    entry = ((config.get("plugins") or {}).get("entries") or {}).get(plugin_id) or {}
    values = entry.get("settings") if isinstance(entry.get("settings"), dict) else entry.get("config")
    return values.get(name) if isinstance(values, dict) else None


def _native_guard(provider: str) -> Optional[str]:
    """The provider plugin's own refusing policy (e.g. ``stop``), or None.

    None also when the provider has no native guard, or its policy does not
    refuse (``allow``/``notify``), so the caller keeps gating it.
    """
    spec = _NATIVE_GUARDS.get(provider)
    if spec is None:
        return None
    plugin_id, name, refusing = spec
    value = _plugin_setting(_host_config(), plugin_id, name)
    value = value.strip().lower() if isinstance(value, str) else None
    if value in refusing:
        _log_native_once(provider, f"handed over: {plugin_id} {name}={value} refuses before a billed "
                         "request on every path it serves, so usage-guard does not gate it again")
        return value
    _log_native_once(provider, (
        f"still gated: {plugin_id} has its own limit policy, but {name} is "
        f"{value or 'unset (notify)'}, which does not refuse. To hand this provider over, run "
        f"`hermes config set plugins.entries.{plugin_id}.settings.{name} stop` (optionally "
        f"`... extra_usage_reserve_percent 97` for a margin before the limit)"))
    return None


def _log_native_once(provider: str, text: str) -> None:
    with _native_lock:
        if (provider, text) in _native_logged:
            return
        _native_logged.add((provider, text))
    LOG.info("usage-guard: provider %s %s", provider, text)


def _guarded(provider: str, settings: dict[str, Any]) -> bool:
    """Whether the guard decides for this provider: listed, and not handed over."""
    return provider in settings["provider_keys"] and _native_guard(provider) is None


# ── response shaping (per documented Hermes adapter shapes) ──────────────────

def _refusal_text(settings: dict[str, Any], config_ok: bool, notice: str) -> str:
    """The text of a refusal. ``refusal_mode: empty`` sends nothing, so Hermes
    runs its empty-response recovery (retry, then the profile's fallback
    provider). Configuration errors always keep the loud notice."""
    if config_ok and settings.get("refusal_mode") == "empty":
        return ""
    return notice


def _blocked_response(api_mode: Any, model: Any, text: str) -> Any:
    model = model if isinstance(model, str) else ""
    if api_mode == "codex_responses":
        return SimpleNamespace(
            usage_guard_blocked=True, id="usage-guard-block", object="response",
            created_at=int(time.time()), model=model, status="completed",
            output=[{"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": text}]}],
            output_text=text,
        )
    if api_mode == "anthropic_messages":
        return SimpleNamespace(
            usage_guard_blocked=True, id="msg_usage_guard", model=model, role="assistant",
            content=[SimpleNamespace(type="text", text=text)],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=0, output_tokens=0),
        )
    if api_mode != "chat_completions":
        LOG.error("usage-guard: unrecognised api_mode; the refusal uses a generic shape, so the provider may reject it")
    return SimpleNamespace(
        usage_guard_blocked=True, id="usage-guard-block", object="chat.completion",
        created=int(time.time()), model=model,
        choices=[SimpleNamespace(
            index=0, finish_reason="stop",
            message=SimpleNamespace(role="assistant", content=text, tool_calls=None),
        )],
        usage=SimpleNamespace(
            prompt_tokens=0, completion_tokens=0, total_tokens=0,
            prompt_tokens_details=None, completion_tokens_details=None,
        ),
    )


# ── middleware ───────────────────────────────────────────────────────────────

def gate_llm_execution(config_reader: Callable[[str, Any], Any], **kwargs: Any) -> Any:
    """Middleware body. All exceptions are contained: an unexpected error in
    this function would otherwise fail OPEN at the Hermes dispatcher (its
    middleware exception path runs the downstream call), so every branch here
    either calls next_call exactly once or returns a synthetic response."""
    next_call = kwargs.get("next_call")
    dispatched = False

    def downstream(request):
        nonlocal dispatched
        dispatched = True
        return next_call(request)
    request = kwargs.get("request")
    if not callable(next_call):
        return _blocked_response(kwargs.get("api_mode"), kwargs.get("model"),
                                 _NOTICE_MALFORMED)
    provider = kwargs.get("provider")
    provider = provider if isinstance(provider, str) and provider else ""
    if not provider:
        return downstream(request)
    try:
        settings, config_ok = _read_settings(config_reader)
        # A malformed/unreadable configuration denies (fail-closed): the user
        # installed this plugin to prevent provider calls, so a broken policy
        # must never quietly disable the guard.
        if not config_ok:
            LOG.warning("usage-guard: settings are invalid; refusing the request (see the setting warning above)")
            return _blocked_response(
                kwargs.get("api_mode"), kwargs.get("model"),
                _NOTICE_CONFIG,
            )
        if provider == "moa":
            _log_gating_once(settings)
            return _gate_moa(kwargs, settings, config_ok, downstream, request)
        if provider not in settings["provider_keys"]:
            _log_gating_once(settings)
            _log_ungated_once(provider)
            return downstream(request)
        _log_gating_once(settings)
        if _native_guard(provider) is not None:
            return downstream(request)
        source_key = settings["provider_sources"].get(provider, provider)
        decision = _decide_provider(provider, source_key, settings, config_ok)
        if decision.allow:
            return downstream(request)
        LOG.warning("usage-guard refused provider=%s model=%s: %s%s",
                    provider, kwargs.get("model"), decision.reason, _reading_evidence(source_key))
        return _blocked_response(kwargs.get("api_mode"), kwargs.get("model"),
                                 _refusal_text(settings, config_ok, decision.notice))
    except Exception:
        if dispatched:
            # Preserve provider errors/interruption and normal retry semantics.
            # A call already dispatched must never be described as unsent.
            raise
        # Never raise into the fail-open dispatcher: deny with a notice.
        LOG.exception("usage-guard: unexpected internal error; refusing the request as a precaution")
        try:
            return _blocked_response(
                kwargs.get("api_mode"), kwargs.get("model"),
                _NOTICE_INTERNAL,
            )
        except Exception:  # pragma: no cover - last-resort belt
            LOG.exception("usage-guard: could not build the refusal response")
            raise


# ── delegation: refuse a spawn up front (pre_tool_call) ─────────────────────

_NOTICE_DELEGATION = (
    "usage-guard did not start these subagents: {why} — at or over your limit of "
    "{threshold:.0f}% used on `{provider}`, which they would use. Every request they made "
    "would be refused, so nothing was started and nothing was sent. Wait for the reset, "
    "or set `delegation.provider` to a provider that is not at its limit."
)
# delegate_task actions that start model requests (``spawn`` is the default).
_DELEGATION_STARTS = frozenset({"", "spawn", "continue"})


def _delegation_providers(session_id: Any) -> list[str]:
    """Providers a ``delegate_task`` call can run its children on: the pinned
    ``delegation.provider`` if any, else the parent's (children inherit it)."""
    pinned = ((_host_config().get("delegation") or {}).get("provider"))
    if isinstance(pinned, str) and pinned.strip():
        return [pinned.strip()]
    with _near_wall_lock:
        parent = _session_provider.get(session_id) if isinstance(session_id, str) else None
    return [parent] if parent else []


def gate_delegation(config_reader: Callable[[str, Any], Any], **kwargs: Any) -> Any:
    """``pre_tool_call`` hook: block a ``delegate_task`` spawn/continue whose children
    would run on a provider the cache shows at or over its limit.

    Cache only and exhaustion only: a stale or missing reading never blocks here,
    because each child request still goes through the ``llm_execution`` gate,
    which reads usage and applies the full policy. This hook only saves starting
    children that would all be refused. Never raises.
    """
    try:
        if kwargs.get("tool_name") != "delegate_task":
            return None
        args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
        action = args.get("action")
        action = action.strip().lower() if isinstance(action, str) else ""
        if action not in _DELEGATION_STARTS:
            return None
        settings, config_ok = _read_settings(config_reader)
        if not config_ok:
            return None  # the llm_execution gate refuses with the settings notice
        for provider in _delegation_providers(kwargs.get("session_id")):
            if not _guarded(provider, settings):
                continue
            source_key = settings["provider_sources"].get(provider, provider)
            decision = _decide_provider(provider, source_key, settings, config_ok, spawn_poll=False)
            if decision.allow or not decision.exhausted:
                continue
            record = _scaled_record(_read_cache().get("providers", {}).get(source_key),
                                    settings["source_scales"].get(source_key, "percent"))
            hits = _exhausted_windows(record or {}, settings["threshold_percent"], _now_utc())
            LOG.warning("usage-guard refused delegate_task (%s) provider=%s: %s",
                        action or "spawn", provider, decision.reason)
            return {"action": "block", "message": _NOTICE_DELEGATION.format(
                why=_why_refused(hits) if hits else decision.reason,
                threshold=settings["threshold_percent"], provider=provider)}
        return None
    except Exception:
        LOG.warning("usage-guard: could not check delegate_task; its subagents are still gated per request",
                    exc_info=True)
        return None


# ── auxiliary calls ──────────────────────────────────────────────────────────

AUXILIARY_EXECUTION = "auxiliary_execution"
_aux_lock = threading.Lock()
# (provider, aux_task) -> calls that reached a provider at its limit (watch mode).
_aux_leaks: dict[tuple[str, str], int] = {}
_aux_mode = {"value": "watch"}  # "gate" once register() finds the middleware kind


def host_supports_auxiliary_execution() -> bool:
    """True on a Hermes that defines the ``auxiliary_execution`` middleware kind."""
    try:
        from hermes_cli.middleware import VALID_MIDDLEWARE
    except Exception:
        return False
    return AUXILIARY_EXECUTION in VALID_MIDDLEWARE


def gate_auxiliary_execution(config_reader: Callable[[str, Any], Any], **kwargs: Any) -> Any:
    """``auxiliary_execution`` middleware: the main-loop decision, applied to one
    auxiliary provider attempt. A refusal is marked ``auxiliary_refused`` so the
    host raises instead of handing the text to the caller as a summary, title or
    vision answer. ``refusal_mode`` does not apply: an auxiliary refusal is never
    a reply the user reads."""
    out = gate_llm_execution(config_reader, **{**kwargs, "api_mode": "chat_completions"})
    if getattr(out, "usage_guard_blocked", False) is True:
        out.auxiliary_refused = True
        if not out.choices[0].message.content:
            out.choices[0].message.content = "usage-guard refused this auxiliary call"
        LOG.warning("usage-guard refused auxiliary call task=%s provider=%s model=%s",
                    kwargs.get("aux_task"), kwargs.get("provider"), kwargs.get("model"))
    return out


def watch_auxiliary_call(config_reader: Callable[[str, Any], Any], **kwargs: Any) -> None:
    """``pre_auxiliary_call`` observer for a Hermes without ``auxiliary_execution``:
    it cannot stop the call, so it records every auxiliary call that reaches a
    guarded provider the cache shows at its limit (log line, ``/usage-guard``)."""
    try:
        if _aux_mode["value"] == "gate":
            return None
        provider = kwargs.get("provider")
        if not isinstance(provider, str) or not provider:
            return None
        settings, config_ok = _read_settings(config_reader)
        if not config_ok or not _guarded(provider, settings):
            return None
        source_key = settings["provider_sources"].get(provider, provider)
        decision = _decide_provider(provider, source_key, settings, config_ok, spawn_poll=False)
        if decision.allow or not decision.exhausted:
            return None
        task = str(kwargs.get("aux_task") or "auxiliary")
        with _aux_lock:
            first = (provider, task) not in _aux_leaks
            _aux_leaks[(provider, task)] = _aux_leaks.get((provider, task), 0) + 1
        (LOG.warning if first else LOG.info)(
            "usage-guard could not stop an auxiliary call (task=%s provider=%s) at the limit (%s): "
            "this Hermes has no auxiliary_execution middleware. Point auxiliary.%s at a provider "
            "outside provider_keys to keep it off the subscription.", task, provider, decision.reason, task)
    except Exception:
        LOG.debug("usage-guard: auxiliary watch failed", exc_info=True)
    return None


# ── near the wall: request shaping and early notice (cache-only) ───────────

_SESSION_PROVIDER_MAX = 256
_near_wall_lock = threading.Lock()
_session_provider: "dict[str, str]" = {}
_warned_level: "dict[tuple[str, str], float]" = {}

# Output-budget keys per request shape. Only an existing key is ever lowered;
# a key the request does not carry is never added.
_OUTPUT_BUDGET_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def _peak_percent(provider: str, settings: dict[str, Any]) -> Optional[tuple[float, dict[str, Any]]]:
    """Highest used_percent of the provider's cached snapshot and that window.

    Cache only: a stale or missing snapshot returns None, so neither the cap nor
    the notice ever acts on evidence the guard could not vouch for.
    """
    source_key = settings["provider_sources"].get(provider, provider)
    record = _read_cache().get("providers", {}).get(source_key)
    if not isinstance(record, dict):
        return None
    now = _now_utc()
    age = _evidence_age_s(record, now)
    if age is None or age > max(settings["stale_grace_s"], settings["max_cache_age_s"]):
        return None
    record = _scaled_record(record, settings["source_scales"].get(source_key, "percent"))
    best: Optional[tuple[float, dict[str, Any]]] = None
    for window in (record or {}).get("windows") or []:
        if _discounted(record, window):
            continue
        used = window.get("used_percent") if isinstance(window, dict) else None
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
            continue
        if best is None or float(used) > best[0]:
            best = (float(used), window)
    return best


def _remember_session_provider(session_id: Any, provider: str) -> None:
    if not isinstance(session_id, str) or not session_id:
        return
    with _near_wall_lock:
        _session_provider.pop(session_id, None)
        _session_provider[session_id] = provider
        while len(_session_provider) > _SESSION_PROVIDER_MAX:
            _session_provider.pop(next(iter(_session_provider)))


def shape_llm_request(config_reader: Callable[[str, Any], Any], **kwargs: Any) -> Any:
    """``llm_request`` middleware: remember the session's provider and, when the
    opt-in cap is on and a window is near the wall, lower the output budget.

    Never raises and never blocks (a request-shaping failure must not become a
    refusal; the ``llm_execution`` gate stays the only enforcer).
    """
    try:
        provider = kwargs.get("provider")
        provider = provider if isinstance(provider, str) else ""
        _remember_session_provider(kwargs.get("session_id"), provider)
        request = kwargs.get("request")
        if not provider or not isinstance(request, dict):
            return None
        settings, config_ok = _read_settings(config_reader)
        cap = settings["max_tokens_near_wall"]
        if not config_ok or cap <= 0 or not _guarded(provider, settings):
            return None
        peak = _peak_percent(provider, settings)
        if peak is None or not settings["near_wall_percent"] <= peak[0] < settings["threshold_percent"]:
            return None
        shaped = dict(request)
        changed = False
        for key in _OUTPUT_BUDGET_KEYS:
            current = shaped.get(key)
            if isinstance(current, int) and not isinstance(current, bool) and current > cap:
                shaped[key] = cap
                changed = True
        if not changed:
            return None
        return {"request": shaped, "source": "usage-guard",
                "reason": f"output capped at {cap} tokens near the usage wall ({peak[0]:.0f}% used)"}
    except Exception:
        LOG.warning("usage-guard: could not apply the near-wall output cap; sending the request unchanged", exc_info=True)
        return None


def near_wall_notice(config_reader: Callable[[str, Any], Any], **kwargs: Any) -> Any:
    """``pre_llm_call`` hook: one short note per usage level crossed.

    ``pre_llm_call`` does not carry the provider, so it is taken from the
    session's last ``llm_request``; the first turn of a session has none and
    stays silent. Returns ``{"context": text}`` or None; never raises.
    """
    try:
        session_id = kwargs.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return None
        settings, config_ok = _read_settings(config_reader)
        levels = settings["warn_percents"]
        if not config_ok or not levels:
            return None
        with _near_wall_lock:
            provider = _session_provider.get(session_id)
        if not provider or not _guarded(provider, settings):
            return None
        peak = _peak_percent(provider, settings)
        key = (session_id, provider)
        if peak is None or peak[0] < levels[0]:
            with _near_wall_lock:
                _warned_level.pop(key, None)
            return None
        crossed = max(level for level in levels if level <= peak[0])
        with _near_wall_lock:
            if _warned_level.get(key, 0.0) >= crossed:
                return None
            _warned_level[key] = crossed
            while len(_warned_level) > _SESSION_PROVIDER_MAX:
                _warned_level.pop(next(iter(_warned_level)))
        return {"context": (
            f"Usage guard notice: a subscription window for provider {provider} is "
            f"{peak[0]:.0f}% used (resets {_fmt_reset(peak[1])}). Requests are refused at "
            f"{settings['threshold_percent']:.0f}%. Prefer finishing or checkpointing the "
            "current work over starting long new tasks."
        )}
    except Exception:
        LOG.warning("usage-guard: could not build the near-wall warning; the request continues without it", exc_info=True)
        return None


# ── status view (/usage-guard, Desktop chip) ────────────────────────────────

# Worst first: the overall state is the most severe provider state.
# "idle" (never asked about) ranks last and only shows when every provider is idle.
_STATE_RANK = {"blocked": 0, "unverified": 1, "near": 2, "stale": 3, "passthrough": 4, "ok": 5, "idle": 6,
               "native": 7}


def _status_windows(record: Any, settings: dict[str, Any], source_key: str) -> list[dict[str, Any]]:
    record = _scaled_record(record if isinstance(record, dict) else None,
                            settings["source_scales"].get(source_key, "percent"))
    windows: list[dict[str, Any]] = []
    for window in (record or {}).get("windows") or []:
        used = window.get("used_percent") if isinstance(window, dict) else None
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
            continue
        windows.append({"label": str(window.get("label") or "window"), "used_percent": float(used),
                        "reset_at": window.get("reset_at"), "resets": _fmt_reset(window),
                        "ambiguous": _discounted(record, window)})
    return windows


def _provider_status(provider: str, settings: dict[str, Any], config_ok: bool, now: datetime) -> dict[str, Any]:
    source_key = settings["provider_sources"].get(provider, provider)
    native = _native_guard(provider)
    if native is not None:
        return {"provider": provider, "source": source_key, "state": "native", "reason": native,
                "notice": "", "peak_percent": None, "windows": [], "evidence_age_s": None}
    record = _read_cache().get("providers", {}).get(source_key)
    windows = _status_windows(record, settings, source_key)
    peak = max((w["used_percent"] for w in windows if not w["ambiguous"]), default=None)
    if not config_ok:
        decision = _Decision(False, _NOTICE_CONFIG, "invalid settings")
    elif record is None:
        # No record at all: no request has gone to this provider yet. The first
        # one triggers a read and is decided on it, so "blocked" would be wrong.
        return {"provider": provider, "source": source_key, "state": "idle", "reason": "",
                "notice": "", "peak_percent": None, "windows": [], "evidence_age_s": None}
    else:
        # spawn_poll=False: the view only reports, it never spends a read.
        decision = _decide_provider(provider, source_key, settings, config_ok, now=now, spawn_poll=False)
    over = peak is not None and peak >= settings["threshold_percent"]
    if not decision.allow and decision.reason == "no fresh snapshot" and windows and not over:
        # The last reading is old but under the limit. The guard reads again
        # before the next request is sent; the view itself never spends a read,
        # so it reports "stale", not a refusal that would not happen.
        state = "stale"
    elif not decision.allow:
        state = "blocked"
    elif decision.reason.startswith("no account usage surface"):
        state = "passthrough"
    elif decision.reason:
        state = "unverified"
    elif peak is not None and peak >= settings["near_wall_percent"]:
        state = "near"
    else:
        state = "ok"
    age = _evidence_age_s(record if isinstance(record, dict) else None, now)
    return {"provider": provider, "source": source_key, "state": state, "reason": decision.reason,
            "notice": decision.notice, "peak_percent": peak, "windows": windows,
            "evidence_age_s": None if age is None else round(age, 1)}


def guard_status(config_reader: Callable[[str, Any], Any]) -> dict[str, Any]:
    """What the guard would decide for each guarded provider, from the cache only."""
    settings, config_ok = _read_settings(config_reader)
    now = _now_utc()
    providers = [_provider_status(p, settings, config_ok, now) for p in settings["provider_keys"]]
    overall = min((p["state"] for p in providers), key=_STATE_RANK.__getitem__, default="ok")
    with _aux_lock:
        leaks = [{"provider": p, "aux_task": t, "count": n} for (p, t), n in sorted(_aux_leaks.items())]
    return {"state": overall, "config_ok": config_ok, "threshold_percent": settings["threshold_percent"],
            "near_wall_percent": settings["near_wall_percent"], "fail_open": settings["fail_open"],
            "providers": providers, "auxiliary": _aux_mode["value"], "auxiliary_leaks": leaks,
            "checked_at": now.isoformat()}


_STATE_TEXT = {
    "ok": "ok", "near": "near the limit", "blocked": "BLOCKED",
    "unverified": "allowed without a reading (fail_open)", "passthrough": "not guarded (no usage surface)",
    "idle": "not used yet (its first request is checked before it is sent)",
    "stale": "reading is old; refreshed before the next request",
    "native": "handed over to the provider's own limit policy",
}


def format_status(status: dict[str, Any]) -> str:
    lines = [f"usage-guard: refuses at {status['threshold_percent']:.0f}% used"
             + (", fail_open is ON" if status.get("fail_open") else "")]
    for p in status["providers"]:
        lines.append(f"\n{p['provider']}: {_STATE_TEXT.get(p['state'], p['state'])}")
        over = p["state"] == "blocked"
        for w in p["windows"]:
            mark = " ← at or over the limit" if over and w["used_percent"] >= status["threshold_percent"] else ""
            if w.get("ambiguous"):
                mark = " ← may really be 1% (Hermes reports 1% as 100%), so not treated as full"
            lines.append(f"- {w['label']}: {w['used_percent']:.0f}% used, resets {w['resets']}{mark}")
        if not p["windows"] and p["state"] != "idle":
            lines.append("- no usage reading")
        # A refusal on the windows is already shown by the marks above; any other
        # reason (no reading, invalid settings, fail_open) is spelled out.
        if p["state"] in ("blocked", "unverified") and p["reason"] and not any(
                over and w["used_percent"] >= status["threshold_percent"] for w in p["windows"]):
            lines.append(f"- reason: {_describe_reason(p['reason'])}")
        if p["state"] == "native":
            lines.append(f"- extra_usage is {p['reason']}: that plugin refuses before a billed request")
    lines.append("\nChecked: chat turns, subagents, cron, background reviews, kanban workers, MoA turns, "
                 "and delegate_task before it starts subagents.")
    if status.get("auxiliary") == "gate":
        lines.append("Auxiliary calls (compression, titles, vision, MoA advisors, cache keep-alives): refused "
                     "at the limit too.")
    else:
        lines.append("Auxiliary calls (compression, titles, vision, MoA advisors, cache keep-alives): watched "
                     "only. This Hermes cannot let a plugin stop them (no auxiliary_execution middleware).")
        for leak in status.get("auxiliary_leaks") or []:
            lines.append(f"- {leak['count']} {leak['aux_task']} call(s) reached {leak['provider']} at the limit")
    return "\n".join(lines)


def register(ctx) -> None:
    def middleware(**kwargs: Any) -> Any:
        return gate_llm_execution(ctx.get_config, **kwargs)

    def request_shaper(**kwargs: Any) -> Any:
        return shape_llm_request(ctx.get_config, **kwargs)

    def pre_llm_call(**kwargs: Any) -> Any:
        return near_wall_notice(ctx.get_config, **kwargs)

    def pre_tool_call(**kwargs: Any) -> Any:
        return gate_delegation(ctx.get_config, **kwargs)

    def auxiliary_middleware(**kwargs: Any) -> Any:
        return gate_auxiliary_execution(ctx.get_config, **kwargs)

    def pre_auxiliary_call(**kwargs: Any) -> Any:
        return watch_auxiliary_call(ctx.get_config, **kwargs)

    ctx.register_middleware("llm_execution", middleware)
    ctx.register_middleware("llm_request", request_shaper)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)
    # Auxiliary calls: refused where the host lets a plugin do that, otherwise
    # watched and reported. Feature-detected, so one release serves both; the
    # watcher stands down by itself while the middleware gates.
    ctx.register_hook("pre_auxiliary_call", pre_auxiliary_call)
    if host_supports_auxiliary_execution():
        _aux_mode["value"] = "gate"
        ctx.register_middleware(AUXILIARY_EXECUTION, auxiliary_middleware)
    else:
        _aux_mode["value"] = "watch"

    def status_command(raw_args: str = "") -> str:
        # Cache-only: answering never spends a read of the usage endpoint.
        return format_status(guard_status(ctx.get_config))

    # Feature-detected so a host without slash-command support still loads the
    # guard itself; the guard never depends on the view.
    register_command = getattr(ctx, "register_command", None)
    if callable(register_command):
        register_command(
            "usage-guard", status_command,
            description="Show what usage-guard would decide right now, per guarded provider",
        )
