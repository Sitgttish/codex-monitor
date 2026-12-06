"""Read quota metadata for OpenAI Codex and Google Antigravity CLI (Claude)."""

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

from .claude_agy import PROVIDER_CLAUDE_AGY, agy_available, agy_executable, build_child_env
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


def parse_agy_usage_json(raw_text, captured_at, now):
    """Parse `agy usage --json` output strictly for `Claude and GPT models`."""
    try:
        payload = json.loads(raw_text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None

    matched = [g for g in groups if isinstance(g, dict) and g.get("name") == "Claude and GPT models"]
    if len(matched) != 1:
        return None
    buckets = matched[0].get("buckets")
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
        if wtype == "5h" or bid == "3p-5h":
            if win_5h is not None:
                return None
            win_5h = _agy_window(300, float(frac) * 100.0, resets_at, reset_state, now)
        elif wtype == "weekly" or bid == "3p-weekly":
            if win_7d is not None:
                return None
            win_7d = _agy_window(10080, float(frac) * 100.0, resets_at, reset_state, now)

    if win_5h is None and win_7d is None:
        return None
    stale = bool((win_5h and win_5h.get("reset_expired")) or (win_7d and win_7d.get("reset_expired")))
    return dict(
        available=True,
        provider=PROVIDER_CLAUDE_AGY,
        source="live_cli",
        plan_type="google_subscription",
        limit_id="claude_and_gpt",
        primary=win_5h or win_7d,
        secondary=win_7d if win_5h else None,
        credits=None,
        captured_at=captured_at,
        stale=stale,
    )


def parse_agy_usage_text(raw_text, captured_at, now):
    """Fallback bounded text parser for `agy usage` stripping ANSI and CR spinners."""
    if not isinstance(raw_text, str):
        return None
    cleaned = ANSI_RE.sub("", raw_text)
    win_5h = win_7d = None
    for raw_line in cleaned.splitlines():
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        m = AGY_TEXT_ROW_RE.match(line)
        if not m:
            continue
        group_name, window_name, pct_str, reset_raw = m.groups()
        if group_name != "Claude and GPT models":
            continue
        try:
            pct = float(pct_str)
        except ValueError:
            return None
        if not math.isfinite(pct) or not (0.0 <= pct <= 100.0):
            return None
        resets_at, reset_state = _parse_agy_reset_time(reset_raw)
        if window_name == "Five Hour Limit Remaining":
            if win_5h is not None:
                return None
            win_5h = _agy_window(300, pct, resets_at, reset_state, now)
        elif window_name == "Weekly Limit Remaining":
            if win_7d is not None:
                return None
            win_7d = _agy_window(10080, pct, resets_at, reset_state, now)
    if win_5h is None and win_7d is None:
        return None
    stale = bool((win_5h and win_5h.get("reset_expired")) or (win_7d and win_7d.get("reset_expired")))
    return dict(
        available=True,
        provider=PROVIDER_CLAUDE_AGY,
        source="live_cli",
        plan_type="google_subscription",
        limit_id="claude_and_gpt",
        primary=win_5h or win_7d,
        secondary=win_7d if win_5h else None,
        credits=None,
        captured_at=captured_at,
        stale=stale,
    )


def _normalize_agy_cached(raw, now):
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
        return _agy_window(mins, float(rem), resets, reset_state, now)

    primary = norm_win(raw.get("primary"))
    secondary = norm_win(raw.get("secondary"))
    if primary is None and secondary is None:
        return None
    age = max(0.0, now - captured_ts)
    expired = bool((primary and primary.get("reset_expired")) or (secondary and secondary.get("reset_expired")))
    source = "cached_cli" if age > 60 else (raw.get("source") or "cached_cli")
    return dict(
        available=True,
        provider=PROVIDER_CLAUDE_AGY,
        source=source,
        plan_type=raw.get("plan_type") or "google_subscription",
        limit_id=raw.get("limit_id") or "claude_and_gpt",
        primary=primary,
        secondary=secondary,
        credits=None,
        captured_at=captured,
        stale=bool(expired or age > 300),
    )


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
    """Cached and live quota reader for the Google subscription Claude pool (`agy usage`)."""

    def __init__(self, data_dir, timeout=AGY_QUOTA_TIMEOUT):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "claude_agy_quota_cache.json"
        self.timeout = timeout
        self._mutex = threading.Lock()
        self._write_mutex = threading.Lock()
        self._refresh_cond = threading.Condition()
        self._refreshing = False
        self._last_refresh_result = None
        self._last_failure_at = -math.inf
        self._last_failure_msg = None
        self._cache_stamp = None
        self._cache = None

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

    def read_cached(self):
        """Read-only cache lookup. Never spawns an `agy` subprocess."""
        now = time.time()
        with self._mutex:
            raw = self._read_cache_raw()
        norm = _normalize_agy_cached(raw, now) if raw else None
        if norm is not None:
            return norm
        err = (
            "未检测到本机 agy CLI（Claude 通道可选，不影响 Codex）"
            if not agy_available()
            else "尚未校准 Google 订阅 Claude 额度，点击「刷新额度」即可免 Token 获取"
        )
        return dict(
            available=False,
            provider=PROVIDER_CLAUDE_AGY,
            source="unavailable",
            plan_type="google_subscription",
            limit_id="claude_and_gpt",
            primary=None,
            secondary=None,
            credits=None,
            captured_at=None,
            stale=False,
            error=err,
        )

    def _query_live_once(self):
        from .store import atomic_write, locked

        try:
            agy_bin = agy_executable()
        except FileNotFoundError:
            return dict(self.read_cached(), error="Antigravity CLI (agy) executable unavailable")

        cwd = self.data_dir if self.data_dir.is_dir() and not self.data_dir.is_symlink() else Path("/tmp")
        env = build_child_env(agy_bin=agy_bin)
        snapshot = None
        error = None
        now = time.time()
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="microseconds")

        try:
            rc, out, err = _run_bounded_agy_usage(agy_bin, ["usage", "--json"], cwd, env, self.timeout)
            if rc == 0 and out.strip():
                snapshot = parse_agy_usage_json(out, stamp, now)
            if snapshot is None:
                # Fallback to plain `agy usage` if this build does not support `--json`.
                if rc != 0 and ("unknown flag" in err.lower() or "flag provided" in err.lower()):
                    rc2, out2, err2 = _run_bounded_agy_usage(agy_bin, ["usage"], cwd, env, self.timeout)
                    if rc2 == 0 and out2.strip():
                        snapshot = parse_agy_usage_text(out2, stamp, now)
                    else:
                        err = err2 or err
                elif rc == 0 and out.strip():
                    snapshot = parse_agy_usage_text(out, stamp, now)
            if snapshot is None:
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
                    error = "Agy usage returned no parseable Claude quota"
        except _RpcFailure as exc:
            error = str(exc)
        except OSError:
            error = "Unable to run Antigravity CLI (agy usage)"

        if snapshot is not None:
            try:
                with locked(self.data_dir, self._write_mutex), self._mutex:
                    previous = self._read_cache_raw()
                    prev_ts = _timestamp(previous.get("captured_at")) if isinstance(previous, dict) else None
                    if prev_ts is None or prev_ts <= now:
                        atomic_write(self.path, json.dumps(snapshot, ensure_ascii=False))
                        self._cache = snapshot
                        self._cache_stamp = None
            except (OSError, ValueError):
                return dict(snapshot, error="Claude quota calibrated, but local cache could not be saved")
            return snapshot

        return dict(self.read_cached(), error=error or "Unable to fetch Claude quota")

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
            res = dict(self.read_cached(), error="Unexpected error while refreshing Claude quota")
        finally:
            if res is None:
                res = dict(self.read_cached(), error="Claude quota refresh aborted unexpectedly")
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
