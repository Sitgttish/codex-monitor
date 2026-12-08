"""File-backed index of Gemini dispatches (Codex + Claude via agy + Official Claude CLI).

Reading the index never creates files. Legacy Codex records and paths remain
100% backward compatible; Claude (agy) records live in `claude_agy/` and
official Claude Code CLI records live in `claude_cli/` so older live processes
cannot misread or cross-approve proposals across engines.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .claude_agy import (
    CLAUDE_EFFORTS,
    GEMINI_ALL_EFFORTS,
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_CODEX,
    PROVIDER_GEMINI_AGY,
    PROVIDERS,
    agy_available,
    claude_models_catalog,
    gemini_models_catalog,
    is_agy_provider,
    is_claude_model_slug,
    is_gemini_model_slug,
    normalize_provider,
    provider_family,
    validate_claude_options,
    validate_claude_prompt,
    validate_gemini_options,
)
from .claude_cli import (
    CLAUDE_CLI_EFFORTS,
    CLAUDE_CLI_MAX_PROMPT_BYTES,
    claude_cli_available,
    claude_cli_models_catalog,
    validate_claude_cli_options,
)
from .events import (
    OUTPUT_LIMIT,
    REPLY_LIMIT,
    THREAD,
    clip,
    objects,
    parse_claude_cli_events,
    parse_claude_events,
    parse_events,
    parse_iso_timestamp,
    read_preview_with_flag,
    wire_size,
)
from .quota import AgyQuota, ClaudeCliQuota, GeminiAgyQuota, Quota
from .routing import is_audit_tier, normalize_authors, resolve_audit_policy

EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
SANDBOXES = ("read-only", "workspace-write")
SLUG = re.compile(r"[A-Za-z0-9._:-]+")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
PREFERENCES = {"auto_follow": True, "theme_override": "system"}
TERMINAL = {"completed", "rejected", "failed", "cancelled"}
ROUND_FIELDS = """dispatch_id provider status created_at approved_at started_at finished_at model resolved_model effort sandbox fast_mode work_dir
    objective human_summary source_conversation context_summary context_files prompt prompt_line_count
    task_tier routing_reason authored_by requires_independent_review pool_delta_incl_main_chat quota_delta thread_id resume_session_id gemini_model steps
    command_count web_search_count file_change_count tool_count usage final_reply final_reply_truncated output_file events_file exit_code reject_reason
    error_message failure_reason warnings pid duration_seconds""".split()
CARD_FIELDS = """dispatch_id provider resume_session_id project_name work_dir objective human_summary source_conversation
    context_summary context_files prompt prompt_line_count model resolved_model effort sandbox fast_mode task_tier routing_reason
    authored_by requires_independent_review gemini_model created_at status""".split()
DETAIL_FIELDS = """session_key provider thread_id project_name work_dir title human_summary source_conversation
    status model resolved_model effort sandbox fast_mode""".split()
PAYLOAD_LIMIT = 465_000
ANNOTATION_LIMIT = 1024 * 1024
SHELL_WRAPPER = re.compile(r"""^/bin/(?:z|ba)?sh\s+-[a-z]*c\s+(['"])([\s\S]*)\1$""")


def iso(timestamp=None):
    return (
        datetime.now(timezone.utc) if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc)
    ).isoformat(timespec="microseconds")


def seconds(stamp):
    parsed = parse_iso_timestamp(stamp)
    return parsed if parsed is not None else 0


def normalize_dir(value):
    if not value or not isinstance(value, str):
        return ""
    try:
        return str(Path(value).expanduser().resolve())
    except OSError:
        return str(Path(value).expanduser())


def validate_options(model, effort, sandbox, fast_mode=False, provider=PROVIDER_CODEX):
    prov = normalize_provider(provider)
    if prov == PROVIDER_CLAUDE_AGY:
        validate_claude_options(model, effort, sandbox, fast_mode)
        return
    if prov == PROVIDER_GEMINI_AGY:
        validate_gemini_options(model, effort, sandbox, fast_mode)
        return
    if prov == PROVIDER_CLAUDE_CLI:
        validate_claude_cli_options(model, effort, sandbox, fast_mode)
        return
    if not isinstance(model, str) or not SLUG.fullmatch(model) or model.startswith("-") or len(model) > 160:
        raise ValueError("Invalid model slug")
    if is_claude_model_slug(model):
        raise ValueError(
            f"Claude model {model!r} requires provider='claude_agy' or 'claude_cli' (cannot launch via Codex)"
        )
    if is_gemini_model_slug(model):
        raise ValueError(
            f"Gemini model {model!r} requires provider='gemini_agy' (cannot launch via Codex)"
        )
    if effort not in EFFORTS:
        raise ValueError(f"Unsupported effort: {effort}")
    if sandbox not in SANDBOXES:
        raise ValueError(f"Unsupported sandbox: {sandbox}")
    if type(fast_mode) is not bool:
        raise ValueError("Invalid fast_mode flag")


def atomic_write(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def locked(directory, mutex):
    with mutex:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ValueError("Refusing symbolic link for state directory")
        fd = os.open(directory / ".state.lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def pick(data, fields):
    return {key: data.get(key) for key in fields}


def text_budget(value, limit):
    """Bound the escaped JSON representation, including control characters."""
    if len(value) <= limit and wire_size(value) <= limit:
        return value
    lo, hi = 0, min(len(value), limit)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if wire_size(value[:mid]) + 6 <= limit:
            lo = mid
        else:
            hi = mid - 1
    return value[:lo] + "…"


def grouped(rows):
    """Connect dispatch IDs, observed thread IDs and approved resume edges per provider."""
    parent = {}

    def root(key):
        while key in parent:
            key = parent[key]
        return key

    for r in rows:
        prov = r.get("provider") or PROVIDER_CODEX
        key = root(("dispatch", r["dispatch_id"]))
        for name in ("resume_session_id", "thread_id"):
            tid = r.get(name)
            if tid:
                other = root(("thread", prov, tid))
                if key != other:
                    parent[key] = other
                    key = other
    groups = defaultdict(list)
    for r in rows:
        groups[root(("dispatch", r["dispatch_id"]))].append(r)
    return groups.values()


def cached(cache, path, reader):
    st = path.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    if path not in cache or cache[path][0] != stamp:
        cache[path] = (stamp, reader(path))
    return cache[path][1]


def read_annotations(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > ANNOTATION_LIMIT:
            return {}
        data = json.loads(f.read(ANNOTATION_LIMIT + 1))
    return data if isinstance(data, dict) else {}


def latest_activity(row):
    if row["status"] == "pending_approval":
        return "等待你审批"
    for step in reversed(row["steps"]):
        if step["kind"] == "command" and step.get("command", "").strip():
            command = step["command"].strip()
            wrapper = SHELL_WRAPPER.fullmatch(command)
            return clip("$ " + " ".join((wrapper[2] if wrapper else command).split()), 256)
        if step["kind"] == "tool" and step.get("summary", "").strip():
            return clip(step["summary"].strip(), 256)
        if step["kind"] == "commentary" and step.get("text", "").strip():
            return clip(" ".join(step["text"].split()), 256)
    return None


def normalize_thread_usage(rounds):
    """Convert cumulative `codex exec resume --json` usage into per-round deltas (Codex only)."""
    prev_by_thread = {}
    for r in rounds:
        if (r.get("provider") or PROVIDER_CODEX) != PROVIDER_CODEX:
            continue
        u = r.get("usage")
        if not isinstance(u, dict):
            continue
        tid = r.get("thread_id")
        ri = int(u.get("input_tokens") or 0)
        rc = max(0, min(int(u.get("cached_input_tokens") or 0), ri))
        ro = int(u.get("output_tokens") or 0)
        rr = int(u.get("reasoning_output_tokens") or 0)
        if ri <= 0 and ro <= 0:
            continue
        cur = (ri, rc, ro, rr)
        prev = prev_by_thread.get(tid) if tid else None
        if (
            prev is not None
            and ri >= prev[0]
            and rc >= prev[1]
            and ro >= prev[2]
            and rr >= prev[3]
            and (ri > prev[0] or ro > prev[2])
        ):
            di = ri - prev[0]
            dc = max(0, min(rc - prev[1], di))
            do = ro - prev[2]
            dr = rr - prev[3]
            r["usage"] = {
                "input_tokens": di,
                "cached_input_tokens": dc,
                "output_tokens": do,
                "reasoning_output_tokens": dr,
                "cache_hit_rate": 100 * dc / max(1, di),
            }
        if tid:
            prev_by_thread[tid] = cur


def normalize_claude_thread_usage(rounds):
    """Convert cumulative `agy --resume` raw counters into per-round deltas before normalization."""
    prev_by_thread = {}
    for r in rounds:
        if not is_agy_provider(r.get("provider") or PROVIDER_CODEX):
            continue
        u = r.get("usage")
        if not isinstance(u, dict):
            continue
        tid = r.get("thread_id")
        raw_in = int(u.get("raw_input_tokens") or 0)
        raw_cache = int(u.get("raw_cache_read_tokens") or 0)
        raw_out = int(u.get("raw_output_tokens") or 0)
        raw_think = int(u.get("raw_thinking_tokens") or 0)
        turns = u.get("num_turns") if type(u.get("num_turns")) is int else None
        cur = (raw_in, raw_cache, raw_out, raw_think, turns)
        is_resume = bool(r.get("resume_session_id"))

        if not is_resume:
            if tid:
                prev_by_thread[tid] = cur
            continue

        prev = prev_by_thread.get(tid) if tid else None
        if prev is None:
            # Missing predecessor baseline on resume: cannot attribute per-round delta safely.
            r["usage"] = None
            if tid:
                prev_by_thread[tid] = cur
            continue

        p_in, p_cache, p_out, p_think, p_turns = prev
        turns_gap = (
            turns is not None
            and p_turns is not None
            and turns != p_turns + 1
            and not (turns == p_turns and (raw_in, raw_cache, raw_out, raw_think) == (p_in, p_cache, p_out, p_think))
        )
        monotonic = raw_in >= p_in and raw_cache >= p_cache and raw_out >= p_out and raw_think >= p_think
        if not monotonic or turns_gap:
            r["usage"] = None
            if tid:
                prev_by_thread[tid] = cur
            continue

        di = raw_in - p_in
        dc = raw_cache - p_cache
        do = raw_out - p_out
        dt = raw_think - p_think
        total_in = di + dc
        r["usage"] = {
            "input_tokens": total_in,
            "cached_input_tokens": dc,
            "uncached_input_tokens": di,
            "output_tokens": do,
            "reasoning_output_tokens": dt,
            "cache_hit_rate": (100 * dc / total_in) if total_in > 0 else 0.0,
            "raw_input_tokens": raw_in,
            "raw_cache_read_tokens": raw_cache,
            "raw_output_tokens": raw_out,
            "raw_thinking_tokens": raw_think,
            "num_turns": turns,
        }
        if tid:
            prev_by_thread[tid] = cur


def aggregate_usage(rounds):
    inp = cached_in = out = reasoning = counted = 0
    for r in rounds:
        u = r.get("usage")
        if not isinstance(u, dict):
            continue
        ri = int(u.get("input_tokens") or 0)
        rc = int(u.get("cached_input_tokens") or 0)
        ro = int(u.get("output_tokens") or 0)
        rr = int(u.get("reasoning_output_tokens") or 0)
        if ri <= 0 and ro <= 0:
            continue
        inp += ri
        cached_in += max(0, min(rc, ri))
        out += ro
        reasoning += rr
        counted += 1
    if counted == 0:
        return None
    return dict(
        input_tokens=inp,
        cached_input_tokens=cached_in,
        uncached_input_tokens=max(0, inp - cached_in),
        output_tokens=out,
        reasoning_output_tokens=reasoning,
        total_tokens=inp + out,
        cache_hit_rate=round(cached_in / inp * 100, 1) if inp > 0 else 0.0,
        round_count=counted,
    )


def build_usage_summary(records, quota, now, provider=PROVIDER_CODEX):
    all_rounds = [r for r in records.values() if (r.get("provider") or PROVIDER_CODEX) == provider]
    all_time = aggregate_usage(all_rounds)
    win = None
    if isinstance(quota, dict):
        if provider in (PROVIDER_CLAUDE_AGY, PROVIDER_CLAUDE_CLI, PROVIDER_GEMINI_AGY):
            # Prefer weekly window when available for Claude/Gemini pool estimation, else 5h.
            for candidate in (quota.get("secondary"), quota.get("primary")):
                if isinstance(candidate, dict) and candidate.get("resets_at") and not candidate.get("reset_expired"):
                    win = candidate
                    break
            win = win or quota.get("primary") or quota.get("secondary")
        else:
            win = quota.get("primary") or quota.get("secondary")

    window_rounds = all_rounds
    has_bounded_window = (
        isinstance(win, dict)
        and bool(win.get("resets_at"))
        and bool(win.get("window_minutes"))
        and win.get("reset_state") != "not_started"
    )
    if has_bounded_window:
        resets_at = win["resets_at"]
        start_ts = resets_at - win["window_minutes"] * 60
        window_rounds = [
            r for r in all_rounds
            if start_ts <= (seconds(r.get("finished_at") or r.get("updated_at") or r.get("created_at")) or 0) <= resets_at
        ]
    current_window = aggregate_usage(window_rounds)
    estimate = None
    quota_fresh = isinstance(quota, dict) and quota.get("available") and not quota.get("stale")
    if (
        quota_fresh
        and isinstance(win, dict)
        and not win.get("reset_expired")
        and win.get("reset_state") != "not_started"
        and (provider == PROVIDER_CODEX or has_bounded_window)
        and current_window
        and current_window["total_tokens"] > 0
    ):
        used_pct = float(win.get("used_percent") or 0.0)
        rem_pct = float(win.get("remaining_percent") or 0.0)
        if used_pct >= 0.5:
            ratio = rem_pct / used_pct
            caveat = (
                "按本周期官方 Claude CLI 派单均值粗估（与 Claude.ai 网页/终端共享同一订阅限额，仅供参考）"
                if provider == PROVIDER_CLAUDE_CLI
                else (
                    "按本周期 Gemini 派单均值粗估（Google Gemini 池与主对话 Neon 共享同一限额，仅供参考）"
                    if provider == PROVIDER_GEMINI_AGY
                    else (
                        "按本周期 Claude 派单均值粗估（Google 订阅的 Claude/GPT 池同时受其他会话与模型档位影响，仅供参考）"
                        if provider == PROVIDER_CLAUDE_AGY
                        else "按本周期 Gemini 派单均值粗估（实际受模型档位、缓存命中率及个人 Codex 用量影响，仅供参考）"
                    )
                )
            )
            estimate = dict(
                basis_window_label=win.get("label") or "当前周期",
                basis_used_percent=round(used_pct, 1),
                basis_remaining_percent=round(rem_pct, 1),
                estimated_remaining_total_tokens=round(current_window["total_tokens"] * ratio),
                estimated_remaining_uncached_tokens=round(current_window["uncached_input_tokens"] * ratio),
                estimated_remaining_output_tokens=round(current_window["output_tokens"] * ratio),
                estimated_remaining_runs=max(0, round(current_window["round_count"] * ratio)),
                caveat=caveat,
            )
    return dict(all_time=all_time, current_window=current_window, estimate=estimate)


def message_key(text):
    return hashlib.blake2s(clip(text, OUTPUT_LIMIT).encode("utf-8", "replace"), digest_size=16).digest()


def rollout_turns(path):
    """Retain only turn metadata and user text from an already matched rollout."""
    turns = []
    base, context = {}, {}
    for event in objects(path):
        data = event.get("payload")
        if not isinstance(data, dict):
            continue
        kind = event.get("type")
        if kind == "session_meta":
            ident = data.get("id") or data.get("session_id")
            if ident and not path.name.endswith(f"-{ident}.jsonl"):
                return []
            base = {"work_dir": clip(data.get("cwd"), 4096)}
        elif kind == "turn_context":
            policy = data.get("sandbox_policy") or data.get("sandbox")
            context = dict(
                work_dir=clip(data.get("cwd") or base.get("work_dir"), 4096),
                model=clip(data.get("model"), 160),
                effort=clip(data.get("effort"), 32),
                sandbox=clip(policy.get("type") if isinstance(policy, dict) else policy, 80),
            )
        elif kind == "response_item" and data.get("role") == "assistant" and turns:
            # Compare fingerprints with agent messages already in the bridge.
            # Never use rollout assistant text as monitor output.
            for block in data.get("content") or []:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    turns[-1]["messages"].add(message_key(block["text"]))
        elif kind == "response_item" and data.get("role") == "user":
            parts = []
            for block in data.get("content") or []:
                if not isinstance(block, dict) or not isinstance(block.get("text"), str):
                    continue
                value = block["text"].strip()
                if value.startswith("<environment_context>"):
                    value = value.partition("</environment_context>")[2].strip()
                if value and not value.startswith(("# AGENTS.md instructions", "<image ", "</image>")):
                    parts.append(value)
            if parts:
                prompt = "\n".join(parts)
                turns.append(
                    dict(
                        **(context or base),
                        origin_work_dir=base.get("work_dir") or "",
                        prompt=clip(prompt, 64_000),
                        prompt_line_count=len(prompt.splitlines()),
                        time=seconds(event.get("timestamp")),
                        messages=set(),
                    )
                )
    return turns


class Store:
    def __init__(self, log_dir=None, sessions_dir=None, data_dir=None):
        codex = Path.home() / ".codex"
        self.log_dir = (
            Path(log_dir or os.getenv("CODEX_MONITOR_LOG_DIR") or codex / "gemini-bridge-logs")
            .expanduser()
            .resolve()
        )
        sessions_path = (
            Path(sessions_dir or os.getenv("CODEX_MONITOR_SESSIONS_DIR") or codex / "sessions")
            .expanduser()
            .absolute()
        )
        self.sessions_dir = sessions_path.resolve()
        self.data_dir = Path(data_dir or self.log_dir / ".monitor-data").expanduser().absolute()
        self.quota = Quota(sessions_path, self.data_dir)
        self.claude_quota = AgyQuota(self.data_dir)
        self.gemini_quota = GeminiAgyQuota(self.data_dir, sibling=self.claude_quota)
        self.claude_quota.sibling = self.gemini_quota
        self.claude_cli_quota = ClaudeCliQuota(self.data_dir)
        self.dispatches = self.log_dir / "dispatches"
        self.claude_dir = self.log_dir / "claude_agy"
        self.claude_dispatches = self.claude_dir / "dispatches"
        self.gemini_dir = self.log_dir / "gemini_agy"
        self.gemini_dispatches = self.gemini_dir / "dispatches"
        self.claude_cli_dir = self.log_dir / "claude_cli"
        self.claude_cli_dispatches = self.claude_cli_dir / "dispatches"
        self.lock = threading.Lock()
        self.index_lock = threading.RLock()
        self.event_cache, self.rollout_cache, self.model_cache = {}, {}, {}
        self.record_cache, self.event_headers, self.annotation_cache = {}, {}, {}
        self.rollout_paths = {}
        self._index = None
        self._fingerprint_cache = None

    def transaction(self):
        return locked(self.dispatches, self.lock)

    def _ensure_safe_dir(self, path, *, create=False):
        if path.is_symlink() or (path.parent != path and path.parent.is_symlink()):
            raise ValueError(f"Refusing symbolic link for directory: {path}")
        if create:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.is_symlink():
                raise ValueError(f"Refusing symbolic link for directory: {path}")

    def dispatch_dir_for(self, provider=PROVIDER_CODEX):
        prov = normalize_provider(provider)
        if prov == PROVIDER_CLAUDE_AGY:
            return self.claude_dispatches
        if prov == PROVIDER_GEMINI_AGY:
            return self.gemini_dispatches
        if prov == PROVIDER_CLAUDE_CLI:
            return self.claude_cli_dispatches
        return self.dispatches

    def prompt_path(self, dispatch_id, provider=PROVIDER_CODEX):
        if not ID.fullmatch(dispatch_id):
            raise ValueError("Invalid dispatch ID")
        ddir = self.dispatch_dir_for(provider)
        if ddir.is_symlink() or ddir.parent.is_symlink():
            raise ValueError("Invalid dispatch directory")
        return ddir / (dispatch_id + ".prompt.md")

    def record_path(self, dispatch_id, provider=None):
        if not ID.fullmatch(dispatch_id):
            raise ValueError("Invalid dispatch ID or directory")
        if (
            self.dispatches.is_symlink()
            or self.claude_dir.is_symlink()
            or self.claude_dispatches.is_symlink()
            or self.gemini_dir.is_symlink()
            or self.gemini_dispatches.is_symlink()
            or self.claude_cli_dir.is_symlink()
            or self.claude_cli_dispatches.is_symlink()
        ):
            raise ValueError("Invalid dispatch ID or directory")
        paths = {
            PROVIDER_CODEX: self.dispatches / (dispatch_id + ".json"),
            PROVIDER_CLAUDE_AGY: self.claude_dispatches / (dispatch_id + ".json"),
            PROVIDER_GEMINI_AGY: self.gemini_dispatches / (dispatch_id + ".json"),
            PROVIDER_CLAUDE_CLI: self.claude_cli_dispatches / (dispatch_id + ".json"),
        }
        if provider is not None:
            return paths[normalize_provider(provider)]
        present = [p for p in paths.values() if p.exists() or p.is_symlink()]
        if len(present) > 1:
            raise ValueError(f"Duplicate dispatch ID across providers: {dispatch_id}")
        if present:
            return present[0]
        return paths[PROVIDER_CODEX]

    def _read_record_file(self, path, expected_provider):
        if path.is_symlink() or not path.is_file():
            raise KeyError(f"Dispatch not found: {path.stem}")
        with path.open(encoding="utf-8") as f:
            record = json.load(f)
        if not isinstance(record, dict) or record.get("dispatch_id") != path.stem:
            raise ValueError("Invalid dispatch record")
        if "provider" in record:
            raw_prov = record["provider"]
            if raw_prov is None or raw_prov != expected_provider:
                raise ValueError(f"Inconsistent dispatch provider {raw_prov!r} in {expected_provider} namespace")
        else:
            if expected_provider != PROVIDER_CODEX:
                raise ValueError("Missing provider field in non-Codex namespace")
            record["provider"] = PROVIDER_CODEX
        return record

    def record(self, dispatch_id):
        path = self.record_path(dispatch_id)
        if path.parent == self.claude_dispatches:
            expected = PROVIDER_CLAUDE_AGY
        elif path.parent == self.gemini_dispatches:
            expected = PROVIDER_GEMINI_AGY
        elif path.parent == self.claude_cli_dispatches:
            expected = PROVIDER_CLAUDE_CLI
        else:
            expected = PROVIDER_CODEX
        return self._read_record_file(path, expected)

    def tracked(self):
        with self.index_lock:
            records = []
            seen_ids = set()
            namespaces = (
                (self.dispatches, PROVIDER_CODEX),
                (self.claude_dispatches, PROVIDER_CLAUDE_AGY),
                (self.gemini_dispatches, PROVIDER_GEMINI_AGY),
                (self.claude_cli_dispatches, PROVIDER_CLAUDE_CLI),
            )
            for ddir, expected_prov in namespaces:
                if ddir.is_symlink() or ddir.parent.is_symlink() or not ddir.is_dir():
                    continue
                for p in ddir.glob("*.json"):
                    if p.is_symlink() or not p.is_file():
                        continue
                    try:
                        rec = cached(
                            self.record_cache,
                            p,
                            lambda path, prov=expected_prov: self._read_record_file(path, prov),
                        )
                        did = rec.get("dispatch_id")
                        if did in seen_ids:
                            continue
                        if rec.get("status") in TERMINAL | {"pending_approval", "running"} and rec.get("created_at"):
                            seen_ids.add(did)
                            records.append(rec)
                    except (KeyError, OSError, ValueError):
                        continue
            return records

    def write_record(self, record):
        prov = normalize_provider(record.get("provider"), default=PROVIDER_CODEX)
        record["provider"] = prov
        ddir = self.dispatch_dir_for(prov)
        self._ensure_safe_dir(ddir, create=True)
        for other_prov in PROVIDERS:
            if other_prov == prov:
                continue
            other_path = self.record_path(record["dispatch_id"], provider=other_prov)
            if other_path.exists() or other_path.is_symlink():
                raise ValueError(f"Duplicate dispatch ID across providers: {record['dispatch_id']}")
        record["updated_at"] = iso()
        atomic_write(self.record_path(record["dispatch_id"], provider=prov), json.dumps(record, ensure_ascii=False))

    def verified_thread_work_dirs(self, thread_id, idx=None, exclude_dispatch_id=None, provider=PROVIDER_CODEX):
        prov = normalize_provider(provider)
        idx = idx if idx is not None else self.index()
        key = idx["aliases"].get(("thread", prov, thread_id))
        if not key and prov == PROVIDER_CODEX:
            key = idx["aliases"].get(thread_id)
        if not key or key not in idx["sessions"]:
            return []
        _, rounds = idx["sessions"][key]
        dirs = []
        for r in rounds:
            if (r.get("provider") or PROVIDER_CODEX) != prov:
                continue
            if r.get("dispatch_id") == exclude_dispatch_id:
                continue
            if r.get("status") in ("pending_approval", "rejected", "running"):
                continue
            if r.get("resume_session_id"):
                continue
            if r.get("thread_id") != thread_id:
                continue
            if prov in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY, PROVIDER_CLAUDE_CLI):
                raw_dir = r.get("origin_work_dir")
                if not isinstance(raw_dir, str) or not raw_dir.strip():
                    continue
            else:
                raw_dir = (
                    r.get("origin_work_dir")
                    if r.get("source") == "bridge_historical" and r.get("origin_work_dir")
                    else r.get("work_dir")
                )
            if not isinstance(raw_dir, str) or not raw_dir.strip():
                continue
            p = Path(raw_dir).expanduser()
            if not p.is_absolute():
                continue
            norm = normalize_dir(str(p))
            if norm and norm not in dirs:
                dirs.append(norm)
        return dirs

    def thread_work_dir(self, thread_id, idx=None, exclude_dispatch_id=None, provider=PROVIDER_CODEX):
        dirs = self.verified_thread_work_dirs(thread_id, idx, exclude_dispatch_id=exclude_dispatch_id, provider=provider)
        return dirs[0] if len(dirs) == 1 else None

    def active_conversation_conflict(self, provider, thread_id, exclude_dispatch_id=None):
        prov = normalize_provider(provider)
        if not thread_id:
            return None
        # Check indexed records (which include live parsed init conversation_id) as well as raw tracked records.
        idx_records = self.index().get("records", {})
        for r in (*idx_records.values(), *self.tracked()):
            if r.get("dispatch_id") == exclude_dispatch_id:
                continue
            if (r.get("provider") or PROVIDER_CODEX) != prov:
                continue
            if r.get("status") != "running":
                continue
            if r.get("thread_id") == thread_id or r.get("resume_session_id") == thread_id:
                return r["dispatch_id"]
        return None

    def active_gemini_dispatches(self, exclude_dispatch_id=None):
        """Return currently running `gemini_agy` dispatch records (used to cap concurrency at 1)."""
        return [
            r
            for r in self.tracked()
            if r.get("provider") == PROVIDER_GEMINI_AGY
            and r.get("status") == "running"
            and r.get("dispatch_id") != exclude_dispatch_id
        ]

    def propose(
        self,
        objective,
        prompt,
        work_dir,
        model,
        effort,
        sandbox,
        context_summary,
        context_files,
        resume_session_id,
        gemini_model,
        human_summary="",
        source_conversation=None,
        fast_mode=False,
        provider=PROVIDER_CODEX,
        task_tier=None,
        routing_reason="",
        authored_by=None,
        requires_independent_review=None,
    ):
        prov = normalize_provider(provider)
        resolved_model = None
        if prov == PROVIDER_CLAUDE_AGY:
            model, effort, resolved_model = validate_claude_options(model, effort, sandbox, fast_mode)
            validate_claude_prompt(prompt)
        elif prov == PROVIDER_GEMINI_AGY:
            model, effort, resolved_model = validate_gemini_options(model, effort, sandbox, fast_mode)
            validate_claude_prompt(prompt)
        elif prov == PROVIDER_CLAUDE_CLI:
            model, resolved_model, effort, sandbox = validate_claude_cli_options(model, effort, sandbox, fast_mode)
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("Prompt cannot be empty")
            if len(prompt.encode("utf-8")) > CLAUDE_CLI_MAX_PROMPT_BYTES:
                raise ValueError("Prompt exceeds 500 KiB limit for claude_cli")
        else:
            validate_options(model, effort, sandbox, fast_mode, provider=prov)
            if not prompt.strip():
                raise ValueError("Prompt cannot be empty")
        if not work_dir.strip() or not Path(work_dir).expanduser().is_dir():
            raise ValueError("work_dir must be an existing directory")
        work_dir = str(Path(work_dir).expanduser().resolve())
        if resume_session_id is not None:
            idx = self.index()
            provider_threads = idx["threads_by_provider"].get(prov, set())
            if not THREAD.fullmatch(resume_session_id) or resume_session_id not in provider_threads:
                if prov == PROVIDER_CLAUDE_AGY:
                    raise ValueError(
                        "Can only resume a Claude conversation observed in monitor-owned Claude dispatches"
                    )
                if prov == PROVIDER_GEMINI_AGY:
                    raise ValueError(
                        "Can only resume a Gemini conversation observed in monitor-owned Gemini dispatches"
                    )
                if prov == PROVIDER_CLAUDE_CLI:
                    raise ValueError(
                        "Can only resume a Claude CLI session observed in monitor-owned Claude CLI dispatches"
                    )
                raise ValueError("Can only resume a thread observed in Gemini bridge logs")
            orig_dirs = self.verified_thread_work_dirs(resume_session_id, idx, provider=prov)
            if not orig_dirs:
                raise ValueError(
                    f"Cannot safely resume thread {resume_session_id}: its original work_dir could not be verified. "
                    "Start a new thread (omit resume_session_id)."
                )
            if len(orig_dirs) > 1:
                raise ValueError(
                    f"Cannot safely resume thread {resume_session_id}: conflicting historical work_dirs "
                    f"({', '.join(orig_dirs)}). Start a new thread (omit resume_session_id)."
                )
            if orig_dirs[0] != work_dir:
                if prov in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY, PROVIDER_CLAUDE_CLI):
                    raise ValueError(
                        f"Cannot resume conversation {resume_session_id} in a different work_dir ({work_dir}); "
                        f"original conversation work_dir is {orig_dirs[0]}. Please start a new thread "
                        "(omit resume_session_id) or use the original work_dir."
                    )
                raise ValueError(
                    f"Cannot resume thread {resume_session_id} in a different work_dir ({work_dir}); "
                    f"original thread work_dir is {orig_dirs[0]}. Because 'codex exec resume' keeps the "
                    "original workspace sandbox, start a new thread (omit resume_session_id) "
                    "or use the original work_dir."
                )
        _, resolved_authors, resolved_req_indep, _ = resolve_audit_policy(task_tier, authored_by)
        authors = list(resolved_authors)
        req_indep = (
            bool(requires_independent_review)
            if requires_independent_review is not None
            else resolved_req_indep
        )
        if req_indep and authors and provider_family(prov) in authors:
            raise ValueError(
                f"跨家族防自审拦截：该审查派单原作者包含 {', '.join(authors)}，"
                f"不能派给同家族引擎 {prov}（{provider_family(prov)}）。"
            )
        dispatch_id = uuid.uuid4().hex
        rec = dict(
            dispatch_id=dispatch_id,
            provider=prov,
            prompt=prompt,
            objective=objective,
            human_summary=human_summary,
            source_conversation=source_conversation,
            work_dir=work_dir,
            model=model,
            resolved_model=resolved_model,
            effort=effort,
            sandbox=sandbox,
            fast_mode=bool(fast_mode) if prov == PROVIDER_CODEX else False,
            task_tier=task_tier,
            routing_reason=clip(routing_reason, 512) if routing_reason else "",
            authored_by=authors,
            requires_independent_review=req_indep,
            context_summary=context_summary,
            context_files=context_files or [],
            resume_session_id=resume_session_id,
            gemini_model=gemini_model,
            status="pending_approval",
            created_at=iso(),
            thread_id=None,
        )
        with self.transaction():
            ddir = self.dispatch_dir_for(prov)
            self._ensure_safe_dir(ddir, create=True)
            path = self.prompt_path(dispatch_id, provider=prov)
            atomic_write(path, prompt)
            try:
                self.write_record(rec)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return rec

    def preferences(self):
        path = self.data_dir / "preferences.json"
        if path.is_symlink():
            raise ValueError("Invalid preferences path")
        try:
            with path.open(encoding="utf-8") as f:
                raw = json.load(f)
        except (FileNotFoundError, ValueError):
            raw = {}
        prefs = PREFERENCES.copy()
        if isinstance(raw, dict):
            if type(raw.get("auto_follow")) is bool:
                prefs["auto_follow"] = raw["auto_follow"]
            if raw.get("theme_override") in ("system", "light", "dark"):
                prefs["theme_override"] = raw["theme_override"]
        return prefs

    def save_preferences(self, auto_follow, theme_override):
        if theme_override is not None and theme_override not in ("system", "light", "dark"):
            raise ValueError("Invalid theme_override")
        with locked(self.data_dir, self.lock):
            prefs = self.preferences()
            if auto_follow is not None:
                prefs["auto_follow"] = auto_follow
            if theme_override is not None:
                prefs["theme_override"] = theme_override
            atomic_write(self.data_dir / "preferences.json", json.dumps(prefs))
            return prefs

    def inventory(self):
        paths = list(self.log_dir.glob("*.events.jsonl")) + list(self.log_dir.glob("*.md"))
        paths.extend(self.annotation_paths())
        if not self.dispatches.is_symlink():
            paths.extend(self.dispatches.glob("*.json"))
        if not self.claude_dir.is_symlink() and self.claude_dir.is_dir():
            paths.extend(self.claude_dir.glob("*.events.jsonl"))
            paths.extend(self.claude_dir.glob("*.md"))
            if not self.claude_dispatches.is_symlink() and self.claude_dispatches.is_dir():
                paths.extend(self.claude_dispatches.glob("*.json"))
        if not self.gemini_dir.is_symlink() and self.gemini_dir.is_dir():
            paths.extend(self.gemini_dir.glob("*.events.jsonl"))
            paths.extend(self.gemini_dir.glob("*.md"))
            if not self.gemini_dispatches.is_symlink() and self.gemini_dispatches.is_dir():
                paths.extend(self.gemini_dispatches.glob("*.json"))
        if not self.claude_cli_dir.is_symlink() and self.claude_cli_dir.is_dir():
            paths.extend(self.claude_cli_dir.glob("*.events.jsonl"))
            paths.extend(self.claude_cli_dir.glob("*.md"))
            if not self.claude_cli_dispatches.is_symlink() and self.claude_cli_dispatches.is_dir():
                paths.extend(self.claude_cli_dispatches.glob("*.json"))
        files = {}
        for path in sorted(set(paths)):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                st = path.stat()
            except FileNotFoundError:
                continue
            files[path] = (st.st_mtime_ns, st.st_size)
        digest = hashlib.blake2b(digest_size=16)
        for path, stamp in files.items():
            digest.update(repr((str(path), *stamp)).encode())
        return digest.hexdigest(), files

    def annotation_paths(self):
        return tuple(
            directory / "summaries.json"
            for directory in dict.fromkeys((self.log_dir, self.data_dir))
            if not directory.is_symlink()
        )

    def annotate(self, rows, inventory):
        maps = []
        for path in self.annotation_paths():
            if path in inventory:
                try:
                    maps.append(cached(self.annotation_cache, path, read_annotations))
                    continue
                except (OSError, ValueError, RecursionError):
                    pass
            self.annotation_cache.pop(path, None)
        for row in rows:
            if row["human_summary"]:
                continue
            prov = row.get("provider") or PROVIDER_CODEX
            name = Path(row["events_file"]).name if row["events_file"] else ""
            tid = row["thread_id"]
            keys = (
                row["dispatch_id"],
                name,
                name.removesuffix(".jsonl"),
                f"{prov}:{tid}" if tid else None,
                tid if prov == PROVIDER_CODEX else None,
            )
            for annotations in maps:
                for key in keys:
                    entry = annotations.get(key) if key else None
                    if isinstance(entry, dict):
                        for field, limit in (("title", 200), ("human_summary", 2048), ("source_conversation", 256)):
                            if not row.get(field):
                                value = clip(entry.get(field), limit).strip()
                                if value:
                                    row[field] = value

    def artifact(self, rec, field, suffix):
        value = rec.get(field)
        if not isinstance(value, str):
            return None
        prov = rec.get("provider") or PROVIDER_CODEX
        p = Path(value)
        if prov == PROVIDER_CLAUDE_AGY:
            if not p.is_absolute():
                p = self.claude_dir / p
            if (
                p.parent != self.claude_dir
                or not p.name.startswith("claude-reply-")
                or not p.name.endswith(suffix)
                or p.is_symlink()
                or self.claude_dir.is_symlink()
            ):
                return None
            did = rec.get("dispatch_id")
            if isinstance(did, str) and did and f"-{did[:12]}{suffix}" not in p.name:
                return None
            return p
        if prov == PROVIDER_GEMINI_AGY:
            if not p.is_absolute():
                p = self.gemini_dir / p
            if (
                p.parent != self.gemini_dir
                or not p.name.startswith("gemini-reply-")
                or not p.name.endswith(suffix)
                or p.is_symlink()
                or self.gemini_dir.is_symlink()
            ):
                return None
            did = rec.get("dispatch_id")
            if isinstance(did, str) and did and f"-{did[:12]}{suffix}" not in p.name:
                return None
            return p
        if prov == PROVIDER_CLAUDE_CLI:
            if not p.is_absolute():
                p = self.claude_cli_dir / p
            if (
                p.parent != self.claude_cli_dir
                or not p.name.startswith("claude-cli-reply-")
                or not p.name.endswith(suffix)
                or p.is_symlink()
                or self.claude_cli_dir.is_symlink()
            ):
                return None
            did = rec.get("dispatch_id")
            if isinstance(did, str) and did and f"-{did[:12]}{suffix}" not in p.name:
                return None
            return p
        if not p.is_absolute():
            p = self.log_dir / p
        if (
            p.parent != self.log_dir
            or not p.name.startswith("codex-reply-")
            or not p.name.endswith(suffix)
            or p.is_symlink()
        ):
            return None
        return p

    def events(self, path, provider=PROVIDER_CODEX):
        prov = normalize_provider(provider)
        if is_agy_provider(prov):
            parser = parse_claude_events
        elif prov == PROVIDER_CLAUDE_CLI:
            parser = parse_claude_cli_events
        else:
            parser = parse_events
        if path and path.is_file() and not path.is_symlink():
            key = (prov, path)
            st = path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if key not in self.event_cache or self.event_cache[key][0] != stamp:
                self.event_cache[key] = (stamp, parser(path))
            return self.event_cache[key][1]
        return parser(None)

    def matched_turns(self, thread):
        if not thread or not THREAD.fullmatch(thread):
            return []

        def candidates():
            if thread in self.rollout_paths:
                yield self.rollout_paths[thread]
            if thread[14] == "7":
                try:
                    started = datetime.fromtimestamp(int(thread[:8] + thread[9:13], 16) / 1000)
                    for delta in (0, 1, -1):
                        stamp = started + timedelta(seconds=delta)
                        yield (
                            self.sessions_dir
                            / stamp.strftime("%Y/%m/%d")
                            / f"rollout-{stamp:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl"
                        )
                except (OSError, ValueError, OverflowError):
                    pass
            yield from self.sessions_dir.rglob(f"rollout-*-{thread}.jsonl")

        for p in candidates():
            if p.resolve() == p and p.is_file():
                self.rollout_paths[thread] = p
                return cached(self.rollout_cache, p, rollout_turns)
        return []

    def models(self):
        path = Path.home() / ".codex/models_cache.json"

        def read(p):
            with p.open(encoding="utf-8") as f:
                raw = json.load(f)
            result = []
            for m in sorted(raw.get("models", []), key=lambda m: m.get("priority", 999)):
                if (
                    m.get("visibility", "list") != "list"
                    or not SLUG.fullmatch(m.get("slug", ""))
                    or len(m["slug"]) > 160
                ):
                    continue
                efforts = [
                    e["effort"]
                    for e in m.get("supported_reasoning_levels", [])
                    if isinstance(e, dict) and e.get("effort") in EFFORTS
                ]
                result.append(
                    dict(
                        slug=m["slug"],
                        display_name=clip(m.get("display_name") or m["slug"], 160),
                        description=clip(m.get("description"), 512),
                        efforts=efforts or list(EFFORTS),
                        default_effort=m.get("default_reasoning_level"),
                        provider=PROVIDER_CODEX,
                    )
                )
            return result[:50]

        try:
            return cached(self.model_cache, path, read)
        except (OSError, ValueError, TypeError, AttributeError):
            return []

    def models_by_provider(self):
        return {
            PROVIDER_CODEX: self.models(),
            PROVIDER_CLAUDE_AGY: claude_models_catalog(),
            PROVIDER_GEMINI_AGY: gemini_models_catalog(),
            PROVIDER_CLAUDE_CLI: claude_cli_models_catalog(),
        }

    def providers_info(self):
        agy_ready = agy_available()
        claude_cli_ready = claude_cli_available()
        return [
            dict(
                id=PROVIDER_CODEX,
                label="OpenAI Codex",
                subscription_label="ChatGPT Pro",
                available=True,
                supports_fast_mode=True,
                efforts=list(EFFORTS),
            ),
            dict(
                id=PROVIDER_CLAUDE_AGY,
                label="Claude (Antigravity)",
                subscription_label="Google 订阅",
                available=agy_ready,
                unavailable_reason=None if agy_ready else "未检测到本机 agy CLI",
                supports_fast_mode=False,
                efforts=list(CLAUDE_EFFORTS),
            ),
            dict(
                id=PROVIDER_GEMINI_AGY,
                label="Gemini (Antigravity)",
                subscription_label="Google 订阅",
                available=agy_ready,
                unavailable_reason=None if agy_ready else "未检测到本机 agy CLI",
                supports_fast_mode=False,
                efforts=list(GEMINI_ALL_EFFORTS),
            ),
            dict(
                id=PROVIDER_CLAUDE_CLI,
                label="Claude Code (官方 CLI)",
                subscription_label="Claude 订阅",
                available=claude_cli_ready,
                unavailable_reason=None if claude_cli_ready else "未检测到本机 claude CLI",
                supports_fast_mode=False,
                efforts=list(CLAUDE_CLI_EFFORTS),
            ),
        ]

    def _round(self, rec, event_path, out, parsed, updated):
        prov = rec.get("provider") or PROVIDER_CODEX
        row = dict(rec, provider=prov)
        prompt = rec.get("prompt", "")
        preview = text_budget(prompt, 100_000)
        files, file_budget = [], 16_000
        paths = rec.get("context_files") or []
        for path in paths:
            if not isinstance(path, str):
                continue
            cost = wire_size(path) + 2
            if cost > file_budget:
                break
            files.append(path)
            file_budget -= cost
        context = clip(rec.get("context_summary"), 2048)
        if len(files) < len(paths):
            context += f"（另有 {len(paths) - len(files)} 个上下文文件）"
        row.update(
            prompt=preview,
            objective=clip(rec.get("objective"), 2048),
            human_summary=clip(rec.get("human_summary"), 2048).strip(),
            source_conversation=clip(rec.get("source_conversation"), 256).strip() or None,
            context_summary=context,
            context_files=files,
            gemini_model=clip(rec.get("gemini_model"), 160),
            fast_mode=bool(rec.get("fast_mode", False)) if prov == PROVIDER_CODEX else False,
            resolved_model=rec.get("resolved_model"),
            task_tier=rec.get("task_tier"),
            routing_reason=clip(rec.get("routing_reason"), 512).strip(),
        )
        if preview != prompt and rec["source"] == "bridge_interactive":
            row["prompt_file"] = str(self.prompt_path(rec["dispatch_id"], provider=prov))
        row.update(
            {
                k: parsed.get(k, 0 if k.endswith("_count") else None)
                for k in ("steps", "usage", "command_count", "web_search_count", "file_change_count", "tool_count")
            }
        )
        out_reply, out_trunc = read_preview_with_flag(out, REPLY_LIMIT)
        if out_reply:
            final_reply, final_trunc = out_reply, out_trunc
        elif prov in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY, PROVIDER_CLAUDE_CLI):
            if rec.get("status") == "completed":
                final_reply = parsed["last_message"] or ""
                final_trunc = bool(parsed.get("last_message_truncated"))
            else:
                final_reply, final_trunc = "", False
        else:
            final_reply = parsed["last_message"] or ""
            final_trunc = bool(parsed.get("last_message_truncated"))
        raw_lines = rec.get("prompt_line_count")
        safe_lines = raw_lines if type(raw_lines) is int and raw_lines >= 0 else len(prompt.splitlines())
        merged_warnings = list(dict.fromkeys([*(rec.get("warnings") or []), *(parsed.get("warnings") or [])]))[:12]

        # Populate verified origin_work_dir for fresh Claude/Gemini rounds when init.cwd matches approved work_dir.
        if prov in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY, PROVIDER_CLAUDE_CLI) and not rec.get("resume_session_id") and not row.get("origin_work_dir"):
            init_cwd = parsed.get("init_cwd")
            if init_cwd and normalize_dir(init_cwd) == normalize_dir(rec.get("work_dir")):
                row["origin_work_dir"] = normalize_dir(rec.get("work_dir"))

        effective_failure_reason = rec.get("failure_reason") or parsed.get("failure_reason")
        if effective_failure_reason in ("resume_thread_mismatch", "thread_identity_mismatch"):
            resolved_tid = rec.get("thread_id")
        else:
            resolved_tid = parsed["thread_id"] or rec.get("thread_id")

        row.update(
            thread_id=resolved_tid,
            project_name=Path(rec.get("work_dir") or "").name or rec.get("work_dir") or "Gemini",
            error_message=rec.get("error_message") or parsed["error_message"],
            failure_reason=effective_failure_reason,
            warnings=merged_warnings,
            events_file=str(event_path) if event_path else None,
            output_file=str(out) if out else None,
            final_reply=final_reply,
            final_reply_truncated=final_trunc,
            prompt_line_count=safe_lines,
            updated_at=max(rec.get("updated_at") or rec["created_at"], updated),
        )
        if row.get("started_at") and row.get("finished_at"):
            row["duration_seconds"] = max(0, seconds(row["finished_at"]) - seconds(row["started_at"]))
        return row

    def _rows(self, files):
        rows, claimed = [], set()
        for record in self.tracked():
            prov = record.get("provider") or PROVIDER_CODEX
            p = self.record_path(record["dispatch_id"], provider=prov)
            if p not in files:
                continue
            rec = dict(record, source="bridge_interactive")
            ep = self.artifact(rec, "events_file", ".events.jsonl")
            out = self.artifact(rec, "output_file", ".md")
            claimed.add(ep)
            newest = max(files.get(ep, (0, 0))[0], files.get(out, (0, 0))[0], files[p][0])
            rows.append(self._round(rec, ep, out, self.events(ep, provider=prov), iso(newest / 1e9)))

        # Historical Codex scanner (Codex-only; never scan unclaimed Claude artifacts or personal Agy logs).
        history = defaultdict(list)
        for ep, (mtime, size) in files.items():
            if (
                ep in claimed
                or ep.parent != self.log_dir
                or not size
                or not ep.match("codex-reply-*.events.jsonl")
            ):
                continue
            parsed = self.events(ep, provider=PROVIDER_CODEX)
            stem = ep.name.removesuffix(".events.jsonl")
            updated = iso(mtime / 1e9)
            try:
                started = iso(datetime.strptime(stem[12:27], "%Y%m%d-%H%M%S").timestamp())
            except ValueError:
                started = updated
            out = self.artifact({"provider": PROVIDER_CODEX, "output_file": stem + ".md"}, "output_file", ".md")
            out = out if out in files else None
            state = parsed["outcome"] or ("completed" if out and files[out][1] else "running")
            rec = dict(
                dispatch_id=stem,
                provider=PROVIDER_CODEX,
                created_at=started,
                approved_at=started,
                started_at=started,
                finished_at=updated if state in TERMINAL else None,
                status=state,
                objective=stem,
                work_dir="",
                model="",
                effort="",
                sandbox="",
                prompt="",
                gemini_model="Gemini",
                context_files=[],
                context_summary="",
                source="bridge_script",
            )
            history[parsed["thread_id"]].append((rec, ep, out, parsed, updated))
        for thread, entries in history.items():
            turns = self.matched_turns(thread)
            remaining = dict(enumerate(turns))
            for n, (rec, ep, out, parsed, updated) in enumerate(
                sorted(entries, key=lambda e: e[0]["created_at"])
            ):
                notes = {
                    message_key(s["text"]) for s in parsed["steps"] if s["kind"] == "commentary" and s["text"]
                }
                if parsed["last_message"]:
                    notes.add(message_key(parsed["last_message"]))
                scored = [
                    (len(t["messages"] & notes), i)
                    for i, t in remaining.items()
                    if t["messages"] & notes
                ]
                match = None
                if scored:
                    best_score = max(score for score, _ in scored)
                    top = [i for score, i in scored if score == best_score]
                    if len(top) == 1:
                        match = top[0]
                if match is not None:
                    turn = remaining.pop(match)
                    rec.update({k: v for k, v in turn.items() if k not in ("messages", "time")})
                    rec.update(objective=clip(rec["prompt"].splitlines()[0], 240), source="bridge_historical")
                rows.append(self._round(rec, ep, out, parsed, updated))
        return sorted(rows, key=lambda r: (r["created_at"], r["dispatch_id"]))

    def index(self):
        with self.index_lock:
            fingerprint, inventory = self.inventory()
            if self._index and self._index["fingerprint"] == fingerprint:
                return self._index
            rows = self._rows(inventory)
            self.annotate(rows, inventory)
            sessions, aliases, threads, records = {}, {}, set(), {}
            threads_by_provider = {
                PROVIDER_CODEX: set(),
                PROVIDER_CLAUDE_AGY: set(),
                PROVIDER_GEMINI_AGY: set(),
                PROVIDER_CLAUDE_CLI: set(),
            }
            for rounds in grouped(rows):
                normalize_thread_usage(rounds)
                normalize_claude_thread_usage(rounds)
                first, last = rounds[0], rounds[-1]
                prov = last.get("provider") or first.get("provider") or PROVIDER_CODEX
                key = "session/" + first["dispatch_id"]
                aliases[key] = key
                thread = next((r["thread_id"] for r in reversed(rounds) if r["thread_id"]), None)
                pending = [r for r in rounds if r["status"] == "pending_approval"]
                activity = pending[-1] if pending else next(
                    (r for r in reversed(rounds) if r["status"] == "running"), last
                )
                annotated_title = next((r["title"] for r in reversed(rounds) if r.get("title")), "")
                described = next(
                    (r for r in reversed(rounds) if r["human_summary"] or r["source_conversation"]), last
                )
                for i, r in enumerate(rounds, 1):
                    r_prov = r.get("provider") or PROVIDER_CODEX
                    r.update(round_number=i, session_key=key)
                    records[r["dispatch_id"]] = r
                    aliases[r["dispatch_id"]] = key
                    if r["thread_id"]:
                        aliases[("thread", r_prov, r["thread_id"])] = key
                        threads_by_provider.setdefault(r_prov, set()).add(r["thread_id"])
                        if r_prov == PROVIDER_CODEX:
                            aliases[r["thread_id"]] = key
                            threads.add(r["thread_id"])
                        elif r["thread_id"] not in aliases:
                            aliases[r["thread_id"]] = key
                summary = dict(
                    pick(
                        last,
                        ("work_dir", "project_name", "model", "resolved_model", "effort", "sandbox", "fast_mode", "source"),
                    ),
                    provider=prov,
                    session_key=key,
                    thread_id=thread,
                    title=annotated_title or clip(first["objective"], 200),
                    human_summary=described["human_summary"],
                    source_conversation=described["source_conversation"],
                    latest_activity=latest_activity(activity),
                    elapsed_seconds=activity.get("duration_seconds"),
                    command_count=activity["command_count"],
                    web_search_count=activity["web_search_count"],
                    file_change_count=activity["file_change_count"],
                    tool_count=activity.get("tool_count", 0),
                    latest_dispatch_id=activity["dispatch_id"],
                    latest_pid=activity.get("pid"),
                    usage=aggregate_usage(rounds),
                    round_count=len(rounds),
                    has_pending_approval=bool(pending),
                    pending_dispatch_id=pending[-1]["dispatch_id"] if pending else None,
                    status=activity["status"],
                    created_at=first["created_at"],
                    updated_at=max(r["updated_at"] for r in rounds),
                )
                sessions[key] = (summary, rounds)
            latest = max((stat_val[0] for stat_val in inventory.values()), default=0)
            self._index = dict(
                fingerprint=fingerprint,
                updated_at=iso(latest / 1e9),
                sessions=sessions,
                aliases=aliases,
                threads=threads,
                threads_by_provider=threads_by_provider,
                records=records,
                total_sessions=len(sessions),
                pending_count=sum(r["status"] == "pending_approval" for r in rows),
                running_count=sum(r["status"] == "running" for r in rows),
            )
            valid_paths = inventory.keys()
            for cache_key in list(self.event_cache.keys()):
                if cache_key[1] not in valid_paths:
                    del self.event_cache[cache_key]
            return self._index

    def _event_header(self, path, provider=PROVIDER_CODEX):
        head_limit = 32768 if provider in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY, PROVIDER_CLAUDE_CLI) else 4096
        tail_limit = 32768 if provider in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY, PROVIDER_CLAUDE_CLI) else 8192
        with path.open("rb") as f:
            first = f.readline(head_limit)
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - tail_limit))
            tail = f.read()
        thread = None
        try:
            row = json.loads(first)
            if isinstance(row, dict):
                if is_agy_provider(provider) and row.get("event") == "init":
                    cand = row.get("conversation_id")
                elif provider == PROVIDER_CLAUDE_CLI and row.get("type") == "system" and row.get("subtype") == "init":
                    cand = row.get("session_id")
                elif row.get("type") == "thread.started":
                    cand = row.get("thread_id")
                else:
                    cand = None
                if isinstance(cand, str) and THREAD.fullmatch(cand):
                    thread = cand
        except (ValueError, TypeError):
            thread = None
        outcome = None
        lines = tail.splitlines()
        if size > tail_limit:
            lines = lines[1:]
        for line in reversed(lines):
            try:
                end = json.loads(line)
            except ValueError:
                continue
            if isinstance(end, dict):
                if is_agy_provider(provider) and end.get("event") == "result":
                    res = end.get("result")
                    if isinstance(res, dict):
                        st = str(res.get("status") or "").upper()
                        resp = res.get("response")
                        outcome = "completed" if st == "SUCCESS" and isinstance(resp, str) and resp.strip() else "failed"
                        break
                elif provider == PROVIDER_CLAUDE_CLI and end.get("type") == "result":
                    is_err = bool(end.get("is_error"))
                    subtype = str(end.get("subtype") or "")
                    resp = end.get("result")
                    outcome = (
                        "completed"
                        if (not is_err and (not subtype or subtype == "success") and isinstance(resp, str) and resp.strip())
                        else "failed"
                    )
                    break
                elif provider == PROVIDER_CODEX:
                    outcome = {"turn.completed": "completed", "turn.failed": "failed", "error": "failed"}.get(
                        end.get("type")
                    )
                    break
        return thread, outcome

    def fingerprint(self):
        with self.index_lock:
            stamp, files = self.inventory()
            fields = ("fingerprint", "updated_at", "total_sessions", "pending_count", "running_count")
            if self._index and self._index["fingerprint"] == stamp:
                return pick(self._index, fields)
            if self._fingerprint_cache and self._fingerprint_cache["fingerprint"] == stamp:
                return self._fingerprint_cache.copy()
            rows, claimed = [], set()
            for rec in self.tracked():
                prov = rec.get("provider") or PROVIDER_CODEX
                path = self.artifact(rec, "events_file", ".events.jsonl")
                claimed.add(path)
                thread = rec.get("thread_id")
                if path in files and not thread:
                    thread, _ = cached(
                        self.event_headers,
                        path,
                        lambda p, pr=prov: self._event_header(p, provider=pr),
                    )
                rows.append(dict(rec, provider=prov, thread_id=thread))
            for path, (_, size) in files.items():
                if (
                    path in claimed
                    or not size
                    or path.parent != self.log_dir
                    or not path.match("codex-reply-*.events.jsonl")
                ):
                    continue
                thread, outcome = cached(
                    self.event_headers,
                    path,
                    lambda p: self._event_header(p, provider=PROVIDER_CODEX),
                )
                ident = path.name.removesuffix(".events.jsonl")
                finished = files.get(path.with_name(ident + ".md"), (0, 0))[1] > 0
                rows.append(
                    dict(
                        dispatch_id=ident,
                        provider=PROVIDER_CODEX,
                        thread_id=thread,
                        status=outcome or ("completed" if finished else "running"),
                    )
                )
            self._fingerprint_cache = dict(
                fingerprint=stamp,
                updated_at=iso(max((v[0] for v in files.values()), default=0) / 1e9),
                total_sessions=len(grouped(rows)),
                pending_count=sum(r["status"] == "pending_approval" for r in rows),
                running_count=sum(r["status"] == "running" for r in rows),
            )
            return self._fingerprint_cache.copy()

    def list_state(self, selected=None):
        idx = self.index()
        state = pick(idx, ("fingerprint", "updated_at", "total_sessions", "pending_count", "running_count"))
        pending, groups = [], {}
        budget = PAYLOAD_LIMIT - 44_000
        now = time.time()

        # Precompute per-project usage totals from ALL indexed records before list-budget pruning.
        project_all_rounds = defaultdict(list)
        for r in idx["records"].values():
            project_all_rounds[r.get("work_dir") or ""].append(r)

        ordered = sorted(
            idx["sessions"].values(),
            key=lambda s: (s[0]["session_key"] == selected, s[0]["has_pending_approval"], s[0]["updated_at"]),
            reverse=True,
        )
        for summary, rounds in ordered:
            if summary["status"] == "running":
                started = seconds(idx["records"][summary["latest_dispatch_id"]].get("started_at"))
                if started:
                    summary = dict(summary, elapsed_seconds=max(0, now - started))
            size = wire_size(summary) + wire_size([summary["work_dir"], summary["project_name"]]) + 240
            if size > budget:
                continue
            budget -= size
            group = groups.setdefault(
                summary["work_dir"],
                dict(
                    pick(summary, ("work_dir", "project_name")),
                    session_count=0,
                    pending_count=0,
                    running_count=0,
                    sessions=[],
                ),
            )
            group["sessions"].append(summary)
            group["session_count"] += 1
            group["running_count"] += sum(r["status"] == "running" for r in rounds)
            for r in reversed(rounds):
                if r["status"] == "pending_approval":
                    group["pending_count"] += 1
                    card = pick(r, CARD_FIELDS)
                    card.update(
                        session_key=summary["session_key"],
                        prompt=clip(r["prompt"], 320),
                        objective=clip(r["objective"], 320),
                        context_summary=clip(r["context_summary"], 256),
                        context_files=[clip(f, 256) for f in r["context_files"][:4]],
                    )
                    size = wire_size(card) + 4
                    if size <= budget:
                        pending.append(card)
                        budget -= size
        project_list = []
        for wd, g in groups.items():
            all_proj_rounds = project_all_rounds.get(wd, [])
            codex_proj_rounds = [r for r in all_proj_rounds if (r.get("provider") or PROVIDER_CODEX) == PROVIDER_CODEX]
            claude_proj_rounds = [r for r in all_proj_rounds if r.get("provider") == PROVIDER_CLAUDE_AGY]
            gemini_proj_rounds = [r for r in all_proj_rounds if r.get("provider") == PROVIDER_GEMINI_AGY]
            claude_cli_proj_rounds = [r for r in all_proj_rounds if r.get("provider") == PROVIDER_CLAUDE_CLI]
            g["usage"] = aggregate_usage(codex_proj_rounds)
            g["usage_by_provider"] = {
                PROVIDER_CODEX: aggregate_usage(codex_proj_rounds),
                PROVIDER_CLAUDE_AGY: aggregate_usage(claude_proj_rounds),
                PROVIDER_GEMINI_AGY: aggregate_usage(gemini_proj_rounds),
                PROVIDER_CLAUDE_CLI: aggregate_usage(claude_cli_proj_rounds),
            }
            project_list.append(g)

        codex_quota = self.quota.read_cached_or_rollout()
        claude_quota = self.claude_quota.read_cached()
        gemini_quota = self.gemini_quota.read_cached()
        claude_cli_quota = self.claude_cli_quota.read_cached()
        quota_by_provider = {
            PROVIDER_CODEX: codex_quota,
            PROVIDER_CLAUDE_AGY: claude_quota,
            PROVIDER_GEMINI_AGY: gemini_quota,
            PROVIDER_CLAUDE_CLI: claude_cli_quota,
        }
        codex_summary = build_usage_summary(idx["records"], codex_quota, now, provider=PROVIDER_CODEX)
        claude_summary = build_usage_summary(idx["records"], claude_quota, now, provider=PROVIDER_CLAUDE_AGY)
        gemini_summary = build_usage_summary(idx["records"], gemini_quota, now, provider=PROVIDER_GEMINI_AGY)
        claude_cli_summary = build_usage_summary(idx["records"], claude_cli_quota, now, provider=PROVIDER_CLAUDE_CLI)
        return dict(
            state,
            projects=project_list,
            pending_dispatches=pending,
            available_models=self.models(),
            available_models_by_provider=self.models_by_provider(),
            providers=self.providers_info(),
            quota=codex_quota,
            quota_by_provider=quota_by_provider,
            usage_summary=codex_summary,
            usage_summary_by_provider={
                PROVIDER_CODEX: codex_summary,
                PROVIDER_CLAUDE_AGY: claude_summary,
                PROVIDER_GEMINI_AGY: gemini_summary,
                PROVIDER_CLAUDE_CLI: claude_cli_summary,
            },
        )

    def detail(self, key, provider=None):
        idx = self.index()
        alias_key = None
        if provider is not None:
            prov = normalize_provider(provider)
            if ("thread", prov, key) in idx["aliases"]:
                alias_key = ("thread", prov, key)
        if alias_key is None and key in idx["aliases"]:
            alias_key = key
        if alias_key is None:
            raise KeyError("Session not found")
        summary, rounds = idx["sessions"][idx["aliases"][alias_key]]
        focus = next((r for r in rounds if r["dispatch_id"] == key), None)
        focus = focus or next((r for r in reversed(rounds) if r["status"] == "pending_approval"), rounds[-1])
        budget = PAYLOAD_LIMIT - wire_size(summary) - 512
        included = []
        for r in [focus, *(v for v in reversed(rounds) if v is not focus)]:
            view = pick(r, ROUND_FIELDS)
            view.update(round_number=r["round_number"], steps=[])
            if r.get("prompt_file"):
                view["prompt_file"] = r["prompt_file"]
            base = wire_size(view) + 160
            if base > budget:
                clipped_reply = clip(view["final_reply"], 512)
                if clipped_reply != view["final_reply"]:
                    view["final_reply_truncated"] = True
                view["final_reply"] = clipped_reply
                if r["status"] != "pending_approval":
                    view["prompt"] = clip(view["prompt"], 512)
                    if r["source"] == "bridge_interactive" and r["prompt"] != view["prompt"]:
                        view["prompt_file"] = str(self.prompt_path(r["dispatch_id"], provider=r.get("provider")))
                base = wire_size(view) + 160
                if base > budget:
                    continue
            budget -= base
            included.append((view, r))
        # Reserve round metadata before allocating any command output.
        for n, (view, r) in enumerate(included):
            step_budget = budget // (len(included) - n)
            steps = []
            for step in reversed(r["steps"]):
                size = wire_size(step) + 4
                if size > step_budget:
                    break
                steps.append(step)
                step_budget -= size
                budget -= size
            if len(steps) < len(r["steps"]):
                steps.append(
                    dict(id="excerpt", kind="commentary", text="较早的步骤已省略，完整记录见 events.jsonl。")
                )
            view["steps"] = steps[::-1]
        return dict(
            pick(summary, DETAIL_FIELDS),
            rounds=sorted((v for v, _ in included), key=lambda v: v["round_number"]),
        )
