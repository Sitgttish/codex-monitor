"""Read quota metadata for OpenAI Codex, Google Antigravity CLI (Claude), and Official Claude Code CLI."""

from __future__ import annotations

import heapq
import json
import math
import os
import re
import selectors
import signal
import stat
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .claude_agy import (
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_GEMINI_AGY,
    agy_available,
    agy_executable,
    build_child_env,
)
from .claude_cli import build_claude_cli_env, claude_cli_available, claude_cli_executable
from .events import parse_iso_timestamp

TAIL_BYTES = 256 * 1024
ROLLOUT_COUNT = 5
DISCOVERY_INTERVAL = 2
RPC_TIMEOUT = 8
AGY_QUOTA_TIMEOUT = 15
AGY_OUTPUT_LIMIT = 256 * 1024
AGY_FAILURE_COOLDOWN = 10.0
RPC_LINE_LIMIT = 1024 * 1024
CACHE_BYTES = 16 * 1024
SLUG = re.compile(r"[a-zA-Z0-9_.-]{1,80}")
BALANCE = re.compile(r"[0-9]{1,30}(?:\.[0-9]{1,12})?")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
AGY_TEXT_ROW_RE = re.compile(
    r"^(Claude and GPT models|Gemini Models)\s+(Weekly Limit Remaining|Five Hour Limit Remaining)\s+(\d{1,3}(?:\.\d+)?)%\s*(.*)$"
)
AGY_RESET_DURATION_RE = re.compile(
    r"resets?\s+in\s+(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?",
    re.IGNORECASE,
)
AGY_RATE_LIMIT_RE = re.compile(
    r"RESOURCE_EXHAUSTED|Third-party quota reached|code\s*429",
    re.IGNORECASE,
)
AGY_MAX_RESET_SECONDS = 7 * 86400
TZ_OFFSETS = {
    "UTC": 0,
    "GMT": 0,
    "EST": -5 * 3600,
    "EDT": -4 * 3600,
    "CST": -6 * 3600,
    "CDT": -5 * 3600,
    "MST": -7 * 3600,
    "MDT": -6 * 3600,
    "PST": -8 * 3600,
    "PDT": -7 * 3600,
}

# Codex serializes the envelope and the payload discriminator before event data.
TOKEN_COUNT_HEADER = re.compile(
    rb'^\s*\{\s*(?:"timestamp"\s*:\s*"[^"\\]{1,40}"\s*,\s*)?'
    rb'(?:"ordinal"\s*:\s*[0-9]+\s*,\s*)?'
    rb'"type"\s*:\s*"event_msg"\s*,\s*'
    rb'(?:"timestamp"\s*:\s*"[^"\\]{1,40}"\s*,\s*)?'
    rb'"payload"\s*:\s*\{\s*"type"\s*:\s*"token_count"\s*[,}]'
)


def _field(raw, snake, camel):
    return raw.get(snake, raw.get(camel))


def _slug(value):
    return value if isinstance(value, str) and SLUG.fullmatch(value) else None


def _timestamp(value):
    return parse_iso_timestamp(value, require_tz=True, max_len=40)


def _label(minutes):
    if minutes == 10080:
        return "周限额（7天）"
    if minutes == 300:
        return "5小时限额"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}天限额"
    if minutes % 60 == 0:
        return f"{minutes // 60}小时限额"
    return f"{minutes}分钟限额"


def _window(raw, now):
    if not isinstance(raw, dict):
        return None
    minutes = _field(raw, "window_minutes", "windowDurationMins")
    used = _field(raw, "used_percent", "usedPercent")
    resets = _field(raw, "resets_at", "resetsAt")
    if type(minutes) is not int or not 0 < minutes <= 2**53 - 1:
        return None
    if type(used) not in (int, float) or not -1e9 <= used <= 1e9:
        return None
    resets = resets if type(resets) is int and 0 <= resets <= 2**53 - 1 else None
    expired = resets is not None and now >= resets
    used = 0.0 if expired else float(used)
    return dict(
        label=_label(minutes),
        window_minutes=minutes,
        used_percent=used,
        remaining_percent=round(max(0.0, min(100.0, 100.0 - used)), 1),
        resets_at=resets,
        reset_expired=expired,
    )


def _normalize(raw, captured_at, source, now, ordinary=None):
    if not isinstance(raw, dict) or _timestamp(captured_at) is None:
        return None
    primary = _window(raw.get("primary"), now)
    secondary = _window(raw.get("secondary"), now)
    credits = raw.get("credits")
    clean_credits = None
    if isinstance(credits, dict):
        has_credits = _field(credits, "has_credits", "hasCredits")
        unlimited, balance = credits.get("unlimited"), credits.get("balance")
        if type(has_credits) is bool and type(unlimited) is bool:
            clean_credits = dict(
                has_credits=has_credits,
                unlimited=unlimited,
                balance=balance if isinstance(balance, str) and BALANCE.fullmatch(balance) else "",
            )
    if primary is None and secondary is None and clean_credits is None:
        return None
    return dict(
        available=True,
        source=source,
        plan_type=_slug(_field(raw, "plan_type", "planType")),
        limit_id=_slug(_field(raw, "limit_id", "limitId")),
        primary=primary,
        secondary=secondary,
        credits=clean_credits,
        ordinary_usage_allowed=ordinary if type(ordinary) is bool else None,
        captured_at=captured_at,
    )


@contextmanager
def _open_regular(path, root):
    """Open a regular file without following links inside the configured root."""
    relative = path.relative_to(root)
    with ExitStack() as stack:
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, flags)
        stack.callback(os.close, parent)
        for part in relative.parts[:-1]:
            parent = os.open(part, flags, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise OSError("Quota file must be a regular file")
            yield f


def _file_stamp(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise OSError("Quota file must be a regular file")
    return st.st_mtime_ns, st.st_size


def _rollouts(directory, depth=0):
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if depth < 3:
                        digits = 4 if depth == 0 else 2
                        if len(entry.name) == digits and entry.name.isascii() and entry.name.isdigit():
                            if entry.is_dir(follow_symlinks=False):
                                yield from _rollouts(directory / entry.name, depth + 1)
                    elif entry.name.startswith("rollout-") and entry.name.endswith(".jsonl"):
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode):
                            yield st.st_mtime_ns, directory / entry.name
                except OSError:
                    continue
    except OSError:
        return


def _read_rollout(path, root):
    with _open_regular(path, root) as f:
        end = f.seek(0, os.SEEK_END)
        start = max(0, end - TAIL_BYTES)
        f.seek(start)
        lines = f.read(TAIL_BYTES).split(b"\n")
    if start:
        lines = lines[1:]  # Ignore a possibly incomplete line at the tail boundary.
    newest, newest_time = None, -math.inf
    for line in reversed(lines):
        # Leave ordinary messages as opaque bytes, without decoding their JSON.
        if not TOKEN_COUNT_HEADER.match(line):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        captured = event.get("timestamp")
        stamp = _timestamp(captured)
        if stamp is not None and stamp > newest_time:
            snapshot = _normalize(payload.get("rate_limits"), captured, "rollout_snapshot", 0)
            if snapshot:
                newest, newest_time = snapshot, stamp
    return newest


class _RpcFailure(Exception):
    pass


def _rate_limits(executable, timeout):
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(
        [executable, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        start_new_session=True,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            buffer = bytearray()

            def send(method, ident=None, **params):
                request = dict(jsonrpc="2.0", method=method)
                if ident is not None:
                    request.update(id=ident, params=params)
                child.stdin.write(json.dumps(request).encode() + b"\n")

            def receive(ident):
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _RpcFailure("Codex quota request timed out")
                    end = buffer.find(b"\n")
                    if end < 0:
                        if not selector.select(remaining):
                            raise _RpcFailure("Codex quota request timed out")
                        chunk = os.read(child.stdout.fileno(), 65536)
                        if not chunk:
                            raise _RpcFailure("Codex app-server closed the connection")
                        buffer.extend(chunk)
                        if len(buffer) > RPC_LINE_LIMIT:
                            raise _RpcFailure("Codex app-server response exceeded its size limit")
                        continue
                    line = buffer[:end]
                    del buffer[:end + 1]
                    try:
                        message = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(message, dict) or type(message.get("id")) is not int or message["id"] != ident:
                        continue
                    if "error" in message or not isinstance(message.get("result"), dict):
                        raise _RpcFailure("Codex app-server returned an RPC error")
                    return message["result"]

            send(
                "initialize", 1,
                clientInfo=dict(name="codex-monitor", version="1.0.0"),
                capabilities=dict(experimentalApi=True),
            )
            receive(1)
            send("initialized")
            send("account/rateLimits/read", 2)
            return receive(2)
    finally:
        child.stdin.close()
        child.stdout.close()
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
        # A descendant may outlive the parent even after the parent has exited.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


class Quota:
    def __init__(self, sessions_dir, data_dir, timeout=RPC_TIMEOUT):
        self.sessions_dir = sessions_dir
        self.data_dir = data_dir
        self.path = data_dir / "quota_cache.json"
        self.timeout = timeout
        self._mutex = threading.Lock()
        self._write_mutex = threading.Lock()
        self._next_discovery = -math.inf
        self._rollout_files = []
        self._tails = {}
        self._cache_stamp = None
        self._cache = None

    def _read_cache(self):
        try:
            stamp = _file_stamp(self.path)
            if stamp == self._cache_stamp and not self.data_dir.is_symlink():
                return self._cache
            with _open_regular(self.path, self.data_dir) as f:
                stat_result = os.fstat(f.fileno())
                raw = f.read(CACHE_BYTES + 1)
            self._cache_stamp = (stat_result.st_mtime_ns, stat_result.st_size)
            self._cache = None
            if len(raw) <= CACHE_BYTES:
                data = json.loads(raw)
                if isinstance(data, dict) and data.get("available") is True:
                    self._cache = _normalize(
                        data, data.get("captured_at"), "live_rpc", 0, data.get("ordinary_usage_allowed")
                    )
        except (OSError, ValueError, RecursionError):
            self._cache = None
            self._cache_stamp = None
        return self._cache

    def _read_rollouts(self):
        if self.sessions_dir.is_symlink():
            self._rollout_files, self._tails = [], {}
            self._next_discovery = -math.inf
            return []
        clock = time.monotonic()
        if clock >= self._next_discovery:
            latest = heapq.nlargest(ROLLOUT_COUNT, _rollouts(self.sessions_dir))
            self._rollout_files = [path for _, path in latest]
            self._tails = {p: self._tails[p] for p in self._rollout_files if p in self._tails}
            self._next_discovery = clock + DISCOVERY_INTERVAL
        snapshots = []
        for path in self._rollout_files:
            try:
                stamp = _file_stamp(path)
                cached = self._tails.get(path)
                if cached is None or cached[0] != stamp:
                    cached = stamp, _read_rollout(path, self.sessions_dir)
                    self._tails[path] = cached
                if cached[1]:
                    snapshots.append(cached[1])
            except OSError:
                self._tails.pop(path, None)
        return snapshots

    def read_cached_or_rollout(self):
        now = time.time()
        with self._mutex:
            cached = self._read_cache()
            candidates = self._read_rollouts()
            if cached:
                candidates.insert(0, cached)
            if candidates:
                latest = max(candidates, key=lambda candidate: _timestamp(candidate["captured_at"]))
                source = latest["source"]
                if source == "live_rpc" and now - _timestamp(latest["captured_at"]) > 60:
                    source = "cached_rpc"
                return _normalize(latest, latest["captured_at"], source, now, latest["ordinary_usage_allowed"])
        return dict(
            available=False, source="unavailable", plan_type=None, limit_id=None,
            primary=None, secondary=None, credits=None, captured_at=None,
            error="No Codex quota snapshot available",
        )

    def refresh_live(self):
        # Reuse the dispatch CLI resolver and the private atomic state writer.
        from .runner import executable
        from .store import atomic_write, locked

        try:
            raw = _rate_limits(executable(), self.timeout)
        except FileNotFoundError:
            error = "Codex CLI executable unavailable"
        except _RpcFailure as exc:
            error = str(exc)
        except (OSError, ValueError):
            error = "Unable to communicate with Codex app-server"
        else:
            now = time.time()
            stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="microseconds")
            snapshot = _normalize(raw.get("rateLimits"), stamp, "live_rpc", now, raw.get("ordinaryUsageAllowed"))
            if snapshot is not None:
                try:
                    with locked(self.data_dir, self._write_mutex), self._mutex:
                        previous = self._read_cache()
                        if previous is None or _timestamp(previous["captured_at"]) <= now:
                            atomic_write(self.path, json.dumps(snapshot, ensure_ascii=False))
                except (OSError, ValueError):
                    return dict(snapshot, error="Codex quota calibrated, but the local cache could not be saved")
                return snapshot
            error = "Codex app-server returned no usable quota"
        return dict(self.read_cached_or_rollout(), error=error)


# ---------------------------------------------------------------------------
# Google Antigravity CLI (agy) quota reader for Claude subscription pool
# ---------------------------------------------------------------------------


def _parse_agy_reset_time(raw):
    """Parse RFC3339 or text reset time, treating epoch (<= 1970-01-02) as unset."""
    if not isinstance(raw, str):
        return None, "unknown"
    text = raw.strip()
    if not text:
        return None, "unknown"
    ts = parse_iso_timestamp(text, require_tz=True, max_len=64)
    if ts is None:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::(\d{2}))?\s+([A-Z]{2,5})$", text)
        if m:
            date_part, hm_part, sec_part, tz_abbr = m.groups()
            offset_sec = TZ_OFFSETS.get(tz_abbr)
            if offset_sec is None:
                return None, "unknown"
            sec = sec_part or "00"
            try:
                dt = datetime.strptime(f"{date_part} {hm_part}:{sec}", "%Y-%m-%d %H:%M:%S")
                ts = dt.replace(tzinfo=timezone(timedelta(seconds=offset_sec))).timestamp()
            except ValueError:
                return None, "unknown"
        else:
            return None, "unknown"
    if ts <= 86400:
        return None, "not_started"
    return int(ts), "scheduled"


def _agy_window(window_minutes, remaining_percent, resets_at, reset_state, now):
    if not math.isfinite(remaining_percent) or not (0.0 <= remaining_percent <= 100.0):
        return None
    rem = round(float(remaining_percent), 1)
    used = round(max(0.0, min(100.0, 100.0 - rem)), 1)
    expired = bool(resets_at is not None and now >= resets_at)
    # Never fabricate 100% remaining when a cached Agy window has expired; mark stale instead.
    return dict(
        label=_label(window_minutes),
        window_minutes=window_minutes,
        used_percent=used,
        remaining_percent=rem,
        resets_at=resets_at,
        reset_expired=expired,
        reset_state=reset_state,
    )


def _parse_agy_group_buckets(buckets, provider, limit_id, captured_at, now):
    if not isinstance(buckets, list):
        return None
    win_5h = win_7d = None
    for b in buckets:
        if not isinstance(b, dict):
            continue
        wtype = str(b.get("window") or "").lower()
        bid = str(b.get("id") or "").lower()
        frac = b.get("remaining_fraction")
        if type(frac) not in (int, float) or not math.isfinite(frac) or not (0.0 <= float(frac) <= 1.0):
            return None
        resets_at, reset_state = _parse_agy_reset_time(b.get("reset_time"))
        disabled = b.get("disabled") is True
        if wtype == "5h" or bid in ("3p-5h", "gemini-5h"):
            if win_5h is not None:
                return None
            win_5h = _agy_window(300, float(frac) * 100.0, resets_at, reset_state, now)
            if win_5h is not None and disabled:
                win_5h["disabled"] = True
        elif wtype == "weekly" or bid in ("3p-weekly", "gemini-weekly"):
            if win_7d is not None:
                return None
            win_7d = _agy_window(10080, float(frac) * 100.0, resets_at, reset_state, now)
            if win_7d is not None and disabled:
                win_7d["disabled"] = True

    if win_5h is None and win_7d is None:
        return None
    stale = bool((win_5h and win_5h.get("reset_expired")) or (win_7d and win_7d.get("reset_expired")))
    return dict(
        available=True,
        provider=provider,
        source="live_cli",
        plan_type="google_subscription",
        limit_id=limit_id,
        primary=win_5h or win_7d,
        secondary=win_7d if win_5h else None,
        credits=None,
        captured_at=captured_at,
        stale=stale,
    )


def parse_agy_usage_json_groups(raw_text, captured_at, now):
    """Parse `agy usage --json` into independent snapshots for both Google pools."""
    out = {PROVIDER_CLAUDE_AGY: None, PROVIDER_GEMINI_AGY: None}
    try:
        payload = json.loads(raw_text)
    except (ValueError, RecursionError):
        return out
    if not isinstance(payload, dict):
        return out
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return out

    specs = (
        ("Claude and GPT models", PROVIDER_CLAUDE_AGY, "claude_and_gpt"),
        ("Gemini Models", PROVIDER_GEMINI_AGY, "gemini"),
    )
    for group_name, prov, limit_id in specs:
        matched = [g for g in groups if isinstance(g, dict) and g.get("name") == group_name]
        if len(matched) == 1:
            out[prov] = _parse_agy_group_buckets(matched[0].get("buckets"), prov, limit_id, captured_at, now)
    return out


def parse_agy_usage_json(raw_text, captured_at, now):
    """Parse `agy usage --json` output strictly for `Claude and GPT models`."""
    return parse_agy_usage_json_groups(raw_text, captured_at, now).get(PROVIDER_CLAUDE_AGY)


def parse_gemini_usage_json(raw_text, captured_at, now):
    """Parse `agy usage --json` output strictly for `Gemini Models`."""
    return parse_agy_usage_json_groups(raw_text, captured_at, now).get(PROVIDER_GEMINI_AGY)


def parse_agy_usage_text_groups(raw_text, captured_at, now):
    """Fallback bounded text parser for `agy usage` returning both Google pools."""
    out = {PROVIDER_CLAUDE_AGY: None, PROVIDER_GEMINI_AGY: None}
    if not isinstance(raw_text, str):
        return out
    cleaned = ANSI_RE.sub("", raw_text)
    by_group = {
        "Claude and GPT models": {"5h": None, "7d": None, "invalid": False},
        "Gemini Models": {"5h": None, "7d": None, "invalid": False},
    }
    for raw_line in cleaned.splitlines():
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        m = AGY_TEXT_ROW_RE.match(line)
        if not m:
            continue
        group_name, window_name, pct_str, reset_raw = m.groups()
        bucket = by_group.get(group_name)
        if bucket is None or bucket["invalid"]:
            continue
        try:
            pct = float(pct_str)
        except ValueError:
            bucket["invalid"] = True
            continue
        if not math.isfinite(pct) or not (0.0 <= pct <= 100.0):
            bucket["invalid"] = True
            continue
        resets_at, reset_state = _parse_agy_reset_time(reset_raw)
        if window_name == "Five Hour Limit Remaining":
            if bucket["5h"] is not None:
                bucket["invalid"] = True
                continue
            bucket["5h"] = _agy_window(300, pct, resets_at, reset_state, now)
        elif window_name == "Weekly Limit Remaining":
            if bucket["7d"] is not None:
                bucket["invalid"] = True
                continue
            bucket["7d"] = _agy_window(10080, pct, resets_at, reset_state, now)

    for group_name, prov, limit_id in (
        ("Claude and GPT models", PROVIDER_CLAUDE_AGY, "claude_and_gpt"),
        ("Gemini Models", PROVIDER_GEMINI_AGY, "gemini"),
    ):
        bucket = by_group[group_name]
        if bucket["invalid"]:
            continue
        win_5h, win_7d = bucket["5h"], bucket["7d"]
        if win_5h is None and win_7d is None:
            continue
        stale = bool((win_5h and win_5h.get("reset_expired")) or (win_7d and win_7d.get("reset_expired")))
        out[prov] = dict(
            available=True,
            provider=prov,
            source="live_cli",
            plan_type="google_subscription",
            limit_id=limit_id,
            primary=win_5h or win_7d,
            secondary=win_7d if win_5h else None,
            credits=None,
            captured_at=captured_at,
            stale=stale,
        )
    return out


def parse_agy_usage_text(raw_text, captured_at, now):
    """Fallback bounded text parser for `agy usage` (Claude and GPT models)."""
    return parse_agy_usage_text_groups(raw_text, captured_at, now).get(PROVIDER_CLAUDE_AGY)


def parse_gemini_usage_text(raw_text, captured_at, now):
    """Fallback bounded text parser for `agy usage` (Gemini Models)."""
    return parse_agy_usage_text_groups(raw_text, captured_at, now).get(PROVIDER_GEMINI_AGY)


def _normalize_agy_cached(raw, now, *, provider=PROVIDER_CLAUDE_AGY, limit_id="claude_and_gpt"):
    if not isinstance(raw, dict) or raw.get("available") is not True:
        return None
    captured = raw.get("captured_at")
    captured_ts = _timestamp(captured)
    if captured_ts is None:
        return None

    def norm_win(w):
        if not isinstance(w, dict):
            return None
        mins = w.get("window_minutes")
        rem = w.get("remaining_percent")
        resets = w.get("resets_at")
        reset_state = w.get("reset_state") if isinstance(w.get("reset_state"), str) else "unknown"
        if type(mins) is not int or mins <= 0:
            return None
        if type(rem) not in (int, float):
            return None
        if resets is not None and (type(resets) is not int or resets <= 86400):
            resets = None
            reset_state = "not_started"
        out_w = _agy_window(mins, float(rem), resets, reset_state, now)
        if out_w is not None and w.get("disabled") is True:
            out_w["disabled"] = True
        return out_w

    primary = norm_win(raw.get("primary"))
    secondary = norm_win(raw.get("secondary"))
    if primary is None and secondary is None:
        return None
    age = max(0.0, now - captured_ts)
    present_wins = [w for w in (primary, secondary) if w is not None]
    expired = bool((primary and primary.get("reset_expired")) or (secondary and secondary.get("reset_expired")))
    all_expired = bool(present_wins) and all(w.get("reset_expired") for w in present_wins)
    raw_blocked_until = raw.get("blocked_until")
    blocked_until = (
        int(raw_blocked_until)
        if type(raw_blocked_until) in (int, float) and raw_blocked_until > 86400
        else None
    )
    raw_allowed = raw.get("ordinary_usage_allowed")
    if blocked_until is not None:
        allowed = False if now < blocked_until else None
    else:
        allowed = None if all_expired else (raw_allowed if isinstance(raw_allowed, bool) else None)
    source = "cached_cli" if age > 60 else (raw.get("source") or "cached_cli")
    return dict(
        available=True,
        provider=provider,
        source=source,
        plan_type=raw.get("plan_type") or "google_subscription",
        limit_id=raw.get("limit_id") or limit_id,
        primary=primary,
        secondary=secondary,
        credits=None,
        ordinary_usage_allowed=allowed,
        blocked_until=blocked_until if (blocked_until is not None and now < blocked_until) else None,
        captured_at=captured,
        stale=bool(expired or age > 300),
    )


def _parse_agy_reset_seconds(error_text):
    if not isinstance(error_text, str) or not error_text.strip():
        return None
    m = AGY_RESET_DURATION_RE.search(error_text)
    if not m:
        return None
    days, hours, mins, secs = (int(g) if g else 0 for g in m.groups())
    total = days * 86400 + hours * 3600 + mins * 60 + secs
    return min(total, AGY_MAX_RESET_SECONDS) if total > 0 else None


def _run_bounded_agy_usage(agy_bin, args, cwd, env, timeout):
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(
        [agy_bin, *args],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    )
    out_buf = bytearray()
    err_buf = bytearray()
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(child.stdout, selectors.EVENT_READ, out_buf)
            sel.register(child.stderr, selectors.EVENT_READ, err_buf)
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _RpcFailure("Agy quota request timed out")
                events = sel.select(remaining)
                if not events:
                    raise _RpcFailure("Agy quota request timed out")
                for key, _ in events:
                    chunk = os.read(key.fd, 16384)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    buf = key.data
                    if len(buf) + len(chunk) > AGY_OUTPUT_LIMIT:
                        raise _RpcFailure("Agy quota output exceeded size limit")
                    buf.extend(chunk)
        rc = child.wait(timeout=max(0.1, deadline - time.monotonic()))
        return rc, out_buf.decode("utf-8", "replace"), err_buf.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        raise _RpcFailure("Agy quota request timed out")
    finally:
        for stream in (child.stdout, child.stderr):
            try:
                stream.close()
            except OSError:
                pass
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass


class AgyQuota:
    """Cached and live quota reader for Google Antigravity CLI pools (`agy usage`).

    Supports independent snapshots & caches for `claude_agy` ("Claude and GPT models")
    and `gemini_agy` ("Gemini Models"). When linked via `sibling`, a single live
    `agy usage --json` call populates both pool caches without spawning a second CLI.
    """

    def __init__(
        self,
        data_dir,
        timeout=AGY_QUOTA_TIMEOUT,
        *,
        provider=PROVIDER_CLAUDE_AGY,
        limit_id="claude_and_gpt",
        cache_name="claude_agy_quota_cache.json",
        sibling=None,
    ):
        self.data_dir = Path(data_dir)
        self.provider = provider
        self.limit_id = limit_id
        self.path = self.data_dir / cache_name
        self.timeout = timeout
        self.sibling = sibling
        self._mutex = threading.Lock()
        self._write_mutex = threading.Lock()
        self._refresh_cond = threading.Condition()
        self._refreshing = False
        self._last_refresh_result = None
        self._last_failure_at = -math.inf
        self._last_failure_msg = None
        self._cache_stamp = None
        self._cache = None

    def _pool_label(self):
        return "Gemini" if self.provider == PROVIDER_GEMINI_AGY else "Claude"

    def _read_cache_raw(self):
        try:
            stamp = _file_stamp(self.path)
            if stamp == self._cache_stamp and not self.data_dir.is_symlink():
                return self._cache
            with _open_regular(self.path, self.data_dir) as f:
                st = os.fstat(f.fileno())
                raw = f.read(CACHE_BYTES + 1)
            self._cache_stamp = (st.st_mtime_ns, st.st_size)
            self._cache = None
            if len(raw) <= CACHE_BYTES:
                data = json.loads(raw)
                if isinstance(data, dict) and data.get("available") is True:
                    self._cache = data
        except (OSError, ValueError, RecursionError):
            self._cache = None
            self._cache_stamp = None
        return self._cache

    def _save_snapshot(self, snapshot, now):
        from .store import atomic_write, locked

        saved = dict(snapshot)
        with locked(self.data_dir, self._write_mutex), self._mutex:
            previous = self._read_cache_raw()
            prev_ts = _timestamp(previous.get("captured_at")) if isinstance(previous, dict) else None
            # N1: Preserve active 429 block until blocked_until expires so live refreshes
            # never prematurely clear a recorded rate-limit circuit breaker.
            if (
                isinstance(previous, dict)
                and previous.get("ordinary_usage_allowed") is False
                and isinstance(previous.get("blocked_until"), (int, float))
                and float(previous["blocked_until"]) > now
            ):
                saved["ordinary_usage_allowed"] = False
                saved["blocked_until"] = previous["blocked_until"]
            if prev_ts is None or prev_ts <= now:
                atomic_write(self.path, json.dumps(saved, ensure_ascii=False))
                self._cache = saved
                self._cache_stamp = None
        return saved

    def read_cached(self):
        """Read-only cache lookup. Never spawns an `agy` subprocess."""
        now = time.time()
        with self._mutex:
            raw = self._read_cache_raw()
        norm = _normalize_agy_cached(raw, now, provider=self.provider, limit_id=self.limit_id) if raw else None
        if norm is not None:
            return norm
        lbl = self._pool_label()
        err = (
            f"未检测到本机 agy CLI（{lbl} 通道可选，不影响 Codex）"
            if not agy_available()
            else f"尚未校准 Google 订阅 {lbl} 额度，点击「刷新 {lbl}」即可免 Token 获取"
        )
        return dict(
            available=False,
            provider=self.provider,
            source="unavailable",
            plan_type="google_subscription",
            limit_id=self.limit_id,
            primary=None,
            secondary=None,
            credits=None,
            captured_at=None,
            stale=False,
            error=err,
        )

    def _query_live_once(self):
        try:
            agy_bin = agy_executable()
        except FileNotFoundError:
            return dict(self.read_cached(), error="Antigravity CLI (agy) executable unavailable")

        cwd = self.data_dir if self.data_dir.is_dir() and not self.data_dir.is_symlink() else Path("/tmp")
        env = build_child_env(agy_bin=agy_bin)
        parsed_groups = {PROVIDER_CLAUDE_AGY: None, PROVIDER_GEMINI_AGY: None}
        error = None
        now = time.time()
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="microseconds")

        try:
            rc, out, err = _run_bounded_agy_usage(agy_bin, ["usage", "--json"], cwd, env, self.timeout)
            if rc == 0 and out.strip():
                parsed_groups = parse_agy_usage_json_groups(out, stamp, now)
            if parsed_groups.get(self.provider) is None:
                # Fallback to plain `agy usage` if this build does not support `--json`.
                if rc != 0 and ("unknown flag" in err.lower() or "flag provided" in err.lower()):
                    rc2, out2, err2 = _run_bounded_agy_usage(agy_bin, ["usage"], cwd, env, self.timeout)
                    if rc2 == 0 and out2.strip():
                        parsed_groups = parse_agy_usage_text_groups(out2, stamp, now)
                    else:
                        err = err2 or err
                elif rc == 0 and out.strip():
                    text_groups = parse_agy_usage_text_groups(out, stamp, now)
                    for k, v in text_groups.items():
                        if parsed_groups.get(k) is None and v is not None:
                            parsed_groups[k] = v
            if parsed_groups.get(self.provider) is None:
                lower_err = (err + "\n" + out).lower()
                if any(
                    tok in lower_err
                    for tok in (
                        "please sign in",
                        "not signed in",
                        "launch the cli without arguments to sign in",
                        "login required",
                        "unauthenticated",
                    )
                ):
                    error = "Agy CLI requires login (run `agy` in terminal to sign in)"
                elif rc != 0:
                    error = f"Agy usage exited with code {rc}"
                else:
                    error = f"Agy usage returned no parseable {self._pool_label()} quota"
        except _RpcFailure as exc:
            error = str(exc)
        except OSError:
            error = "Unable to run Antigravity CLI (agy usage)"

        # Opportunistically persist sibling pool from the same `agy usage` call.
        if self.sibling is not None:
            sib_snap = parsed_groups.get(self.sibling.provider)
            if sib_snap is not None:
                try:
                    self.sibling._save_snapshot(sib_snap, now)
                except (OSError, ValueError):
                    pass

        snapshot = parsed_groups.get(self.provider)
        if snapshot is not None:
            try:
                saved = self._save_snapshot(snapshot, now)
            except (OSError, ValueError):
                return dict(snapshot, error=f"{self._pool_label()} quota calibrated, but local cache could not be saved")
            return saved

        return dict(self.read_cached(), error=error or f"Unable to fetch {self._pool_label()} quota")

    def record_rate_limit_error(self, error_text, *, now=None):
        """Passively record a 429 / RESOURCE_EXHAUSTED error strictly for this pool."""
        from .store import atomic_write, locked

        if not isinstance(error_text, str) or not AGY_RATE_LIMIT_RE.search(error_text):
            return None
        now_ts = time.time() if now is None else float(now)
        reset_sec = _parse_agy_reset_seconds(error_text) or 1800
        resets_at = int(now_ts + reset_sec)
        win_mins = 10080 if reset_sec > 5 * 3600 else 300
        stamp = datetime.fromtimestamp(now_ts, timezone.utc).isoformat(timespec="microseconds")
        exhausted_win = _agy_window(win_mins, 0.0, resets_at, "scheduled", now_ts)

        try:
            with locked(self.data_dir, self._write_mutex), self._mutex:
                previous = self._read_cache_raw()
                primary = exhausted_win
                secondary = None
                if isinstance(previous, dict) and previous.get("available") is True:
                    old_p = previous.get("primary")
                    old_s = previous.get("secondary")
                    if win_mins == 10080:
                        primary = old_p if isinstance(old_p, dict) and old_p.get("window_minutes") == 300 else exhausted_win
                        secondary = exhausted_win if primary is not exhausted_win else None
                    else:
                        primary = exhausted_win
                        secondary = old_s if isinstance(old_s, dict) and old_s.get("window_minutes") == 10080 else None
                snapshot = dict(
                    available=True,
                    provider=self.provider,
                    source="live_event",
                    plan_type="google_subscription",
                    limit_id=self.limit_id,
                    primary=primary,
                    secondary=secondary,
                    credits=None,
                    ordinary_usage_allowed=False,
                    blocked_until=resets_at,
                    captured_at=stamp,
                    stale=False,
                )
                atomic_write(self.path, json.dumps(snapshot, ensure_ascii=False))
                self._cache = snapshot
                self._cache_stamp = None
                return _normalize_agy_cached(snapshot, now_ts, provider=self.provider, limit_id=self.limit_id) or snapshot
        except (OSError, ValueError):
            return None

    def refresh_live(self, *, force=False):
        """Live quota refresh with concurrent-call coalescing and short failure cooldown."""
        with self._refresh_cond:
            if self._refreshing:
                while self._refreshing:
                    self._refresh_cond.wait(timeout=self.timeout + 2)
                if self._last_refresh_result is not None:
                    return dict(self._last_refresh_result)
                return self.read_cached()
            if (
                not force
                and self._last_failure_msg
                and (time.monotonic() - self._last_failure_at) < AGY_FAILURE_COOLDOWN
            ):
                return dict(self.read_cached(), error=self._last_failure_msg)
            self._refreshing = True

        res = None
        try:
            res = self._query_live_once()
        except Exception:
            res = dict(self.read_cached(), error=f"Unexpected error while refreshing {self._pool_label()} quota")
        finally:
            if res is None:
                res = dict(self.read_cached(), error=f"{self._pool_label()} quota refresh aborted unexpectedly")
            with self._refresh_cond:
                self._refreshing = False
                self._last_refresh_result = res
                if res.get("error"):
                    self._last_failure_at = time.monotonic()
                    self._last_failure_msg = res.get("error")
                else:
                    self._last_failure_at = -math.inf
                    self._last_failure_msg = None
                self._refresh_cond.notify_all()
        return res


class GeminiAgyQuota(AgyQuota):
    """Independent cached and live quota reader for the Google `Gemini Models` pool."""

    def __init__(self, data_dir, timeout=AGY_QUOTA_TIMEOUT, *, sibling=None):
        super().__init__(
            data_dir,
            timeout=timeout,
            provider=PROVIDER_GEMINI_AGY,
            limit_id="gemini",
            cache_name="gemini_agy_quota_cache.json",
            sibling=sibling,
        )


# ==========================================================================
# Official Claude Code CLI (`claude -p`) Quota (0-token passive event capture)
# ==========================================================================

CLAUDE_CLI_AUTH_TIMEOUT = 8
CLAUDE_CLI_FAILURE_COOLDOWN = 10.0


def _num(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _iso_utc(ts: float | None = None) -> str:
    dt = datetime.now(timezone.utc) if ts is None else datetime.fromtimestamp(ts, timezone.utc)
    return dt.isoformat(timespec="microseconds")


def _empty_claude_cli_quota(
    error: str | None = None,
    plan_type: str | None = None,
    note: str | None = None,
) -> dict:
    return {
        "available": False,
        "provider": PROVIDER_CLAUDE_CLI,
        "source": "unavailable",
        "plan_type": plan_type or "claude_subscription",
        "limit_id": "claude_cli",
        "primary": None,
        "secondary": None,
        "credits": None,
        "ordinary_usage_allowed": None,
        "captured_at": None,
        "stale": True,
        "error": error,
        "note": note,
    }


def _claude_cli_plan_type(raw_tier: str | None) -> str:
    if not isinstance(raw_tier, str) or not raw_tier.strip():
        return "claude_subscription"
    t = raw_tier.strip().lower()
    if "max" in t:
        return "claude_max"
    if "pro" in t:
        return "claude_pro"
    if "team" in t:
        return "claude_team"
    if "enterprise" in t:
        return "claude_enterprise"
    return "claude_subscription"


def _build_claude_cli_window(raw_win: dict, label: str, window_minutes: int, now: float) -> dict | None:
    if not isinstance(raw_win, dict):
        return None
    util = _num(raw_win.get("utilization"))
    if util is None or util < 0:
        return None
    # Official Claude Code CLI emits utilization as a 0..1 fraction (e.g., 0.01 = 1%);
    # defensively interpret values > 1.0 as already in 0..100 percent scale.
    pct_val = util * 100.0 if util <= 1.0 else util
    used_pct = round(max(0.0, min(100.0, pct_val)), 1)
    rem_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 1)
    raw_reset = _num(raw_win.get("resetsAt"))
    resets_at = int(raw_reset) if raw_reset is not None and raw_reset > 86400 else None
    expired = resets_at is not None and resets_at <= now
    reset_state = "scheduled" if resets_at is not None else "unknown"
    return {
        "label": label,
        "window_minutes": window_minutes,
        "used_percent": used_pct,
        "remaining_percent": rem_pct,
        "resets_at": resets_at,
        "reset_expired": expired,
        "reset_state": reset_state,
    }


def parse_claude_cli_rate_limit(
    rate_limit_info: dict,
    captured_at: str | None = None,
    now: float | None = None,
    *,
    plan_type: str | None = None,
) -> dict | None:
    """Normalize `rate_limit_event.rate_limit_info` from `claude -p --output-format stream-json`."""
    if not isinstance(rate_limit_info, dict):
        return None
    now = time.time() if now is None else now
    stamp = captured_at if isinstance(captured_at, str) and parse_iso_timestamp(captured_at) is not None else _iso_utc(now)

    primary = None
    secondary = None
    unified = rate_limit_info.get("unifiedWindows")
    if isinstance(unified, dict):
        five_h = unified.get("five_hour")
        seven_d = unified.get("seven_day")
        if isinstance(five_h, dict):
            primary = _build_claude_cli_window(five_h, "5小时限额", 300, now)
        if isinstance(seven_d, dict):
            secondary = _build_claude_cli_window(seven_d, "周限额（7天）", 10080, now)

    if primary is None and secondary is None:
        rlt = str(rate_limit_info.get("rateLimitType") or "").lower()
        if rlt == "five_hour":
            primary = _build_claude_cli_window(rate_limit_info, "5小时限额", 300, now)
        elif rlt == "seven_day":
            secondary = _build_claude_cli_window(rate_limit_info, "周限额（7天）", 10080, now)

    if primary is None and secondary is None:
        return None

    status = str(rate_limit_info.get("status") or "").lower()
    allowed = None if not status else (status in ("allowed", "allowed_warning"))
    return {
        "available": True,
        "provider": PROVIDER_CLAUDE_CLI,
        "source": "live_event",
        "plan_type": plan_type or "claude_subscription",
        "limit_id": "claude_cli",
        "primary": primary,
        "secondary": secondary,
        "credits": None,
        "ordinary_usage_allowed": allowed,
        "captured_at": stamp,
        "stale": False,
        "error": None,
        "note": None,
    }


def _normalize_claude_cli_cached(raw: dict, now: float) -> dict | None:
    if not isinstance(raw, dict):
        return None
    plan_type = raw.get("plan_type") if isinstance(raw.get("plan_type"), str) else "claude_subscription"
    if not raw.get("available"):
        if raw.get("plan_type"):
            return _empty_claude_cli_quota(
                raw.get("error") if isinstance(raw.get("error"), str) else None,
                plan_type=plan_type,
                note=raw.get("note") if isinstance(raw.get("note"), str) else None,
            )
        return None
    stamp = raw.get("captured_at")
    ts = parse_iso_timestamp(stamp) if isinstance(stamp, str) else None
    if ts is None:
        return None

    def _norm_win(w):
        if not isinstance(w, dict):
            return None
        mins = _num(w.get("window_minutes"))
        rem = _num(w.get("remaining_percent"))
        if mins is None or rem is None or mins <= 0:
            return None
        rem = round(max(0.0, min(100.0, rem)), 1)
        used = round(max(0.0, min(100.0, 100.0 - rem)), 1)
        resets_at = _num(w.get("resets_at"))
        resets_int = int(resets_at) if resets_at is not None and resets_at > 86400 else None
        expired = resets_int is not None and resets_int <= now
        label = w.get("label") if isinstance(w.get("label"), str) and w["label"] else _label(int(mins))
        return {
            "label": label,
            "window_minutes": int(mins),
            "used_percent": used,
            "remaining_percent": rem,
            "resets_at": resets_int,
            "reset_expired": expired,
            "reset_state": "scheduled" if resets_int is not None else "unknown",
        }

    primary = _norm_win(raw.get("primary"))
    secondary = _norm_win(raw.get("secondary"))
    if primary is None and secondary is None:
        return None
    age = now - ts
    present_wins = [w for w in (primary, secondary) if w is not None]
    all_expired = bool(present_wins) and all(w["reset_expired"] for w in present_wins)
    raw_allowed = raw.get("ordinary_usage_allowed")
    allowed = None if all_expired else (raw_allowed if isinstance(raw_allowed, bool) else None)
    return {
        "available": True,
        "provider": PROVIDER_CLAUDE_CLI,
        "source": "live_event" if age < 60 else "cached_event",
        "plan_type": plan_type,
        "limit_id": "claude_cli",
        "primary": primary,
        "secondary": secondary,
        "credits": None,
        "ordinary_usage_allowed": allowed,
        "captured_at": stamp,
        "stale": age > 3600,
        "error": None,
        "note": None,
    }


def _run_claude_auth_isolated(exe: str, timeout: float) -> tuple[int, bytes]:
    """Run `claude auth status` with DEVNULL stdin and its own process group."""
    proc = subprocess.Popen(
        [exe, "auth", "status"],
        env=build_claude_cli_env(claude_bin=exe),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_bytes, _ = proc.communicate(timeout=timeout)
        return proc.returncode, stdout_bytes
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


class ClaudeCliQuota:
    """Passive zero-token quota cache for official Claude Code CLI (`claude -p`).

    Real 5h/7d utilization windows are captured automatically from `rate_limit_event`
    emitted during normal dispatches (merged per window with monotonic `captured_at`).
    `refresh_live` runs `claude auth status` (zero tokens, DEVNULL stdin) to verify
    OAuth login & subscription tier without burning quota.
    """

    def __init__(self, data_dir: Path, timeout: float = CLAUDE_CLI_AUTH_TIMEOUT):
        self.data_dir = Path(data_dir)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._refresh_cond = threading.Condition(self._lock)
        self._refreshing = False
        self._last_refresh_result: dict | None = None
        self._last_failure_at = -math.inf
        self._last_failure_msg: str | None = None

    @property
    def cache_file(self) -> Path:
        return self.data_dir / "claude_cli_quota_cache.json"

    def _read_cache_dict(self) -> dict | None:
        path = self.cache_file
        try:
            if not path.is_file() or path.is_symlink():
                return None
            if path.stat().st_size > CACHE_BYTES:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _save_cache_dict(self, snapshot: dict) -> None:
        try:
            if self.data_dir.is_symlink():
                return
            self.data_dir.mkdir(parents=True, exist_ok=True)
            path = self.cache_file
            if path.is_symlink():
                return
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            payload = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
        except OSError:
            pass

    def read_cached(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        raw = self._read_cache_dict()
        if raw is not None:
            norm = _normalize_claude_cli_cached(raw, now)
            if norm is not None:
                return norm
        if not claude_cli_available():
            return _empty_claude_cli_quota(note="未检测到本机 claude CLI（可忽略）")
        return _empty_claude_cli_quota(note="尚未同步官方 Claude 额度（执行一次派单后将自动获取，或点刷新核验登录）")

    def update_from_rate_limit_event(
        self,
        rate_limit_info: dict,
        *,
        captured_at: str | None = None,
        plan_type: str | None = None,
        now: float | None = None,
    ) -> dict | None:
        now_ts = time.time() if now is None else now
        existing = self._read_cache_dict()
        inherited_plan = plan_type or (existing.get("plan_type") if isinstance(existing, dict) else None)
        snap = parse_claude_cli_rate_limit(rate_limit_info, captured_at, now_ts, plan_type=inherited_plan)
        if snap is None:
            return None

        if isinstance(existing, dict) and existing.get("available"):
            existing_ts = parse_iso_timestamp(existing.get("captured_at"))
            incoming_ts = parse_iso_timestamp(snap.get("captured_at"))
            if existing_ts is not None and incoming_ts is not None and incoming_ts < existing_ts:
                # Never clobber newer quota data with an older/out-of-order dispatch.
                return _normalize_claude_cli_cached(existing, now_ts)
            # Merge per window: preserve any existing non-expired window missing from the new event.
            for win_key in ("primary", "secondary"):
                if snap.get(win_key) is None and isinstance(existing.get(win_key), dict):
                    old_win = existing[win_key]
                    old_reset = _num(old_win.get("resets_at"))
                    if old_reset is None or old_reset > now_ts:
                        snap[win_key] = dict(old_win)

        self._save_cache_dict(snap)
        return _normalize_claude_cli_cached(snap, now_ts) or snap

    def _check_auth_once(self) -> dict:
        cached = self.read_cached()
        exe = claude_cli_executable()
        if not exe:
            return dict(cached, error="未检测到本机 claude CLI")
        try:
            rc, stdout_bytes = _run_claude_auth_isolated(exe, self.timeout)
        except subprocess.TimeoutExpired:
            return dict(cached, error="校验 claude 登录状态超时")
        except OSError:
            return dict(cached, error="无法启动 claude auth status")

        raw_out = stdout_bytes.decode("utf-8", errors="replace")
        start = raw_out.find("{")
        auth_obj = None
        if start != -1:
            try:
                auth_obj, _ = json.JSONDecoder().raw_decode(raw_out[start:])
            except ValueError:
                auth_obj = None

        if not isinstance(auth_obj, dict):
            if rc != 0:
                return dict(cached, error="claude auth status 返回异常，请确认已完成 claude auth login")
            return cached

        if not auth_obj.get("loggedIn"):
            return _empty_claude_cli_quota(error="本机 claude CLI 尚未登录，请在终端运行 claude auth login")

        plan_type = _claude_cli_plan_type(auth_obj.get("subscriptionType") or auth_obj.get("planTier"))
        # Re-read cache after subprocess returns so we never overwrite a dispatch that finalized in the meantime.
        latest = self.read_cached()
        if latest.get("available"):
            updated = dict(latest, plan_type=plan_type, error=None, note=None)
            self._save_cache_dict(updated)
            return updated

        tier_label = "Claude Max" if plan_type == "claude_max" else "Claude Pro" if plan_type == "claude_pro" else "Claude 订阅"
        note = f"已登录 {tier_label}（免 Token 校验通过）；完成一次官方 Claude 派单后将自动同步 5 小时/周限额。"
        info_snap = _empty_claude_cli_quota(error=None, plan_type=plan_type, note=note)
        self._save_cache_dict(info_snap)
        return info_snap

    def refresh_live(self, force: bool = False) -> dict:
        with self._refresh_cond:
            if self._refreshing:
                while self._refreshing:
                    self._refresh_cond.wait(timeout=self.timeout + 2)
                if self._last_refresh_result is not None:
                    return dict(self._last_refresh_result)
                return self.read_cached()
            if (
                not force
                and self._last_failure_msg
                and (time.monotonic() - self._last_failure_at) < CLAUDE_CLI_FAILURE_COOLDOWN
            ):
                return dict(self.read_cached(), error=self._last_failure_msg)
            self._refreshing = True

        res = None
        try:
            res = self._check_auth_once()
        except Exception:
            res = dict(self.read_cached(), error="校验官方 Claude 登录状态时发生异常")
        finally:
            if res is None:
                res = dict(self.read_cached(), error="官方 Claude 校验异常中断")
            with self._refresh_cond:
                self._refreshing = False
                self._last_refresh_result = res
                if res.get("error"):
                    self._last_failure_at = time.monotonic()
                    self._last_failure_msg = res.get("error")
                else:
                    self._last_failure_at = -math.inf
                    self._last_failure_msg = None
                self._refresh_cond.notify_all()
        return res
