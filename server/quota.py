"""Read only quota metadata from rollout tails or the Codex account RPC."""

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
from datetime import datetime, timezone

TAIL_BYTES = 256 * 1024
ROLLOUT_COUNT = 5
DISCOVERY_INTERVAL = 2
RPC_TIMEOUT = 8
RPC_LINE_LIMIT = 1024 * 1024
CACHE_BYTES = 16 * 1024
SLUG = re.compile(r"[a-zA-Z0-9_.-]{1,80}")
BALANCE = re.compile(r"[0-9]{1,30}(?:\.[0-9]{1,12})?")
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
    if isinstance(value, str) and len(value) <= 40:
        try:
            text = value[:-1] + "+00:00" if value.endswith("Z") else value
            stamp = datetime.fromisoformat(text)
            if stamp.tzinfo is not None:
                return stamp.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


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
