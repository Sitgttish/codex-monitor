"""Approval and process lifecycle for Codex and Claude (agy).

All state transitions use the same disk lock.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from .claude_agy import (
    AGY_FORBIDDEN_TOOLS,
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_CODEX,
    PROVIDER_GEMINI_AGY,
    agy_executable,
    build_child_env,
    build_launch_args,
    build_settings,
    encode_stdin_prompt,
    is_agy_provider,
    normalize_provider,
    provider_family,
    validate_claude_options,
    validate_claude_prompt,
    validate_gemini_options,
)
from .claude_cli import (
    CLAUDE_CLI_MAX_PROMPT_BYTES,
    build_claude_cli_env,
    build_claude_cli_launch_args,
    build_claude_cli_settings,
    claude_cli_executable,
    validate_claude_cli_options,
)
from .events import (
    THREAD,
    classify_claude_cli_terminal,
    classify_claude_terminal,
    parse_claude_cli_events,
    parse_claude_events,
    parse_events,
    parse_iso_timestamp,
)
from .routing import (
    GEMINI_READONLY_5H_KILL,
    NON_AUDIT_TIERS,
    _extract_remaining,
    _extract_windows,
    gemini_quota_admissible,
    is_audit_tier,
    normalize_authors,
)
from .store import atomic_write, iso, normalize_dir, validate_options

GATE_EXEC_CODE = (
    "import os,sys;"
    "fd=int(sys.argv[1]);"
    "tok=os.read(fd,1);"
    "os.close(fd);"
    "sys.exit(1) if tok!=b'G' else os.execv(sys.argv[2],sys.argv[2:])"
)

_AGY_FORBIDDEN_RAW_RE = re.compile(
    rb'"step_type"\s*:\s*"subagent"|"tool_name"\s*:\s*"('
    + b"|".join(re.escape(t.encode("ascii")) for t in sorted(AGY_FORBIDDEN_TOOLS))
    + rb')"'
)
_AGY_TAIL_CHUNK_BYTES = 262144
DEFAULT_GEMINI_POLL_SECONDS = 150.0
DEFAULT_GEMINI_MAX_SECONDS = 1800.0


def _env_float(name, default, *, minimum=0.05):
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


def _compact_quota_pcts(snap):
    if not isinstance(snap, dict) or snap.get("available") is not True:
        return None
    rem_5h, rem_7d, res_5h, res_7d = _extract_windows(snap)
    return dict(
        rem_5h=rem_5h,
        rem_7d=rem_7d,
        resets_5h=res_5h,
        resets_7d=res_7d,
        captured_at=snap.get("captured_at"),
        stale=bool(snap.get("stale")),
    )


def _same_reset_window(r_before, r_after, *, before_rem=None, tol_seconds=120.0):
    if r_before is None and r_after is None:
        return True
    # N4: When the dispatch itself starts a fresh 5h/7d window (before had no reset time at ~100%),
    # treat it as the same window so the first run's delta is preserved.
    if r_before is None and r_after is not None:
        try:
            return before_rem is not None and float(before_rem) >= 99.5
        except (TypeError, ValueError):
            return False
    if r_before is None or r_after is None:
        return False
    try:
        return abs(float(r_after) - float(r_before)) <= tol_seconds
    except (TypeError, ValueError):
        return r_before == r_after


def _compute_quota_delta(before, after):
    """Compute honest pool delta (includes concurrent main-chat usage); drop negative/reset-crossing values."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    delta = {}
    if (
        before.get("rem_5h") is not None
        and after.get("rem_5h") is not None
        and _same_reset_window(before.get("resets_5h"), after.get("resets_5h"), before_rem=before.get("rem_5h"))
    ):
        d5 = round(float(before["rem_5h"]) - float(after["rem_5h"]), 2)
        if d5 >= 0.0:
            delta["used_5h_delta"] = d5
    if (
        before.get("rem_7d") is not None
        and after.get("rem_7d") is not None
        and _same_reset_window(before.get("resets_7d"), after.get("resets_7d"), before_rem=before.get("rem_7d"))
    ):
        d7 = round(float(before["rem_7d"]) - float(after["rem_7d"]), 2)
        if d7 >= 0.0:
            delta["used_7d_delta"] = d7
    if not delta:
        return None
    delta["includes_concurrent_usage"] = True
    return delta

try:
    import psutil
except ImportError:  # The read-only waiter can also run under system Python.
    psutil = None


def executable():
    override = os.getenv("CODEX_MONITOR_CODEX_BIN")
    candidates = (
        [override]
        if override
        else [
            shutil.which("codex"),
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
            "/Applications/Codex.app/Contents/Resources/codex",
        ]
    )
    for value in candidates:
        if value and Path(value).is_file() and os.access(value, os.X_OK):
            return str(Path(value).resolve())
    raise FileNotFoundError("Codex CLI executable unavailable")


def process_birth(pid):
    if psutil:
        try:
            proc = psutil.Process(pid)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return None
            return proc.create_time()
        except psutil.NoSuchProcess:
            return None
        except psutil.AccessDenied:
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    return 0  # Alive, birth time unavailable.


def alive(record):
    pid = record.get("pid")
    if type(pid) is not int or not 1 < pid <= 2**31 - 1:
        return False
    birth = process_birth(pid)
    return birth is not None and (not birth or not record.get("pid_birth") or birth == record["pid_birth"])


def require_state(record, wanted):
    if record["status"] != wanted:
        raise ValueError(f"Dispatch is {record['status']}; expected {wanted}")


def stderr_tail(path):
    if not path or not path.is_file():
        return ""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 4096))
        return f.read(4096).decode("utf-8", "replace").strip()


def _unlinked_stdin_file(directory, payload_bytes):
    """Create a private 0600 file containing payload_bytes, unlink it, and rewind to 0."""
    fd, tmp_name = tempfile.mkstemp(prefix=".stdin-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        os.unlink(tmp_name)
        view = memoryview(payload_bytes)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.lseek(fd, 0, os.SEEK_SET)
        return os.fdopen(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        Path(tmp_name).unlink(missing_ok=True)
        raise


class Runner:
    def __init__(self, store):
        self.store = store
        self.managed = {}

    def _lease_path(self, dispatch_id, provider=None):
        return self.store.record_path(dispatch_id, provider=provider).with_suffix(".watch.lock")

    def _watcher_alive(self, dispatch_id, provider=None):
        # A different MCP server or waiter may see an exited child before its
        # watcher has committed the actual exit code. Only recover abandoned runs.
        try:
            fd = os.open(self._lease_path(dispatch_id, provider=provider), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def _prepare_codex_launch(self, rec, dispatch_id, cwd, resume):
        store = self.store
        validate_options(rec["model"], rec["effort"], rec["sandbox"], rec["fast_mode"], provider=PROVIDER_CODEX)
        codex_bin = executable()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = store.log_dir / f"codex-reply-{stamp}-{dispatch_id[:12]}"
        out, events, err = (stem.with_suffix(ext) for ext in (".md", ".events.jsonl", ".stderr.log"))
        args = [codex_bin, "exec"] + (["resume"] if resume else [])
        args += [
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--json",
            "-m",
            rec["model"],
            "-c",
            f'model_reasoning_effort="{rec["effort"]}"',
        ]
        if rec["fast_mode"]:
            args += ["-c", 'service_tier="priority"']
        if resume:
            args += ["-c", f'sandbox_mode="{rec["sandbox"]}"', "-o", str(out), resume, "-"]
        else:
            args += ["-s", rec["sandbox"], "-C", cwd, "-o", str(out), "-"]
        return dict(
            args=args,
            env=None,
            out=out,
            events=events,
            err=err,
            settings_file=None,
            stdin_payload=None,
        )

    def _prepare_claude_launch(self, rec, dispatch_id, cwd, resume):
        store = self.store
        logical_model, effort, resolved_model = validate_claude_options(
            rec["model"], rec["effort"], rec["sandbox"], rec["fast_mode"]
        )
        validate_claude_prompt(rec["prompt"])
        rec["model"] = logical_model
        rec["effort"] = effort
        rec["resolved_model"] = resolved_model
        rec["fast_mode"] = False

        # Resolve binary BEFORE transitioning pending_approval -> running.
        agy_bin = agy_executable()

        # Serialize active resumes per (provider, conversation).
        if resume:
            conflict = store.active_conversation_conflict(PROVIDER_CLAUDE_AGY, resume, exclude_dispatch_id=dispatch_id)
            if conflict:
                raise ValueError(
                    f"Another Claude dispatch ({conflict}) is currently running on conversation {resume}; "
                    "wait for it to finish before resuming."
                )

        store._ensure_safe_dir(store.claude_dir, create=True)
        store._ensure_safe_dir(store.claude_dispatches, create=True)
        tmp_dir = store.claude_dir / ".tmp"
        store._ensure_safe_dir(tmp_dir, create=True)

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = store.claude_dir / f"claude-reply-{stamp}-{dispatch_id[:12]}"
        out, events, err = (stem.with_suffix(ext) for ext in (".md", ".events.jsonl", ".stderr.log"))
        settings_path = store.claude_dispatches / f"{dispatch_id}.settings.json"
        if settings_path.is_symlink():
            raise ValueError("Refusing symbolic link for Claude settings file")
        atomic_write(
            settings_path,
            json.dumps(build_settings(rec["sandbox"], work_dir=cwd, log_dir=str(store.log_dir)), ensure_ascii=False),
            mode=0o600,
        )

        args = build_launch_args(agy_bin, resolved_model, rec["sandbox"], settings_path, resume_session_id=resume)
        env = build_child_env(tmp_dir=tmp_dir, agy_bin=agy_bin, sandbox=rec["sandbox"])
        return dict(
            args=args,
            env=env,
            out=out,
            events=events,
            err=err,
            settings_file=settings_path,
            stdin_payload=encode_stdin_prompt(rec["prompt"]),
            stdin_dir=tmp_dir,
        )

    def _prepare_gemini_launch(self, rec, dispatch_id, cwd, resume, *, pre_quota=None):
        store = self.store
        logical_model, effort, resolved_model = validate_gemini_options(
            rec["model"], rec["effort"], rec["sandbox"], rec["fast_mode"]
        )
        validate_claude_prompt(rec["prompt"])
        rec["model"] = logical_model
        rec["effort"] = effort
        rec["resolved_model"] = resolved_model
        rec["fast_mode"] = False

        # Resolve binary BEFORE transitioning pending_approval -> running.
        agy_bin = agy_executable()

        # Phase 1 concurrency cap: at most 1 running Gemini background dispatch at a time.
        for other in store.active_gemini_dispatches(exclude_dispatch_id=dispatch_id):
            if other["dispatch_id"] in self.managed or alive(other):
                raise ValueError(
                    f"已有另一个 Gemini 后台派单（{other['dispatch_id']}）正在运行；"
                    "为保护共享 Google Gemini 池与主对话 Neon，同一时间最多运行 1 个 Gemini 后台派单。"
                )

        if resume:
            conflict = store.active_conversation_conflict(PROVIDER_GEMINI_AGY, resume, exclude_dispatch_id=dispatch_id)
            if conflict:
                raise ValueError(
                    f"Another Gemini dispatch ({conflict}) is currently running on conversation {resume}; "
                    "wait for it to finish before resuming."
                )

        # Launch-time Gemini quota check using snapshot refreshed OUTSIDE store.transaction() lock.
        if os.getenv("CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK") == "1":
            warn_msg = "警告：已启用 CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK=1，本次 Gemini 派单已跳过启动与运行中额度保护。"
            rec["warnings"] = list(dict.fromkeys([*(rec.get("warnings") or []), warn_msg]))
        else:
            q_before = pre_quota if isinstance(pre_quota, dict) else store.gemini_quota.read_cached()
            cap_ts = parse_iso_timestamp(q_before.get("captured_at")) if isinstance(q_before, dict) else None
            too_old = cap_ts is None or (time.time() - cap_ts) > 60.0
            if too_old:
                raise ValueError("Gemini 额度保护熔断，已阻止启动：启动前额度快照超过 60 秒或未刷新，请重试审批。")
            admissible, guard_reason, _ = gemini_quota_admissible(
                q_before, is_write=False, require_fresh=True
            )
            if not admissible:
                raise ValueError(f"Gemini 额度保护熔断，已阻止启动：{guard_reason}")
            compact_before = _compact_quota_pcts(q_before)
            if compact_before:
                rec["quota_before"] = compact_before

        store._ensure_safe_dir(store.gemini_dir, create=True)
        store._ensure_safe_dir(store.gemini_dispatches, create=True)
        tmp_dir = store.gemini_dir / ".tmp"
        store._ensure_safe_dir(tmp_dir, create=True)

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = store.gemini_dir / f"gemini-reply-{stamp}-{dispatch_id[:12]}"
        out, events, err = (stem.with_suffix(ext) for ext in (".md", ".events.jsonl", ".stderr.log"))
        settings_path = store.gemini_dispatches / f"{dispatch_id}.settings.json"
        if settings_path.is_symlink():
            raise ValueError("Refusing symbolic link for Gemini settings file")
        atomic_write(
            settings_path,
            json.dumps(build_settings(rec["sandbox"], work_dir=cwd, log_dir=str(store.log_dir)), ensure_ascii=False),
            mode=0o600,
        )

        args = build_launch_args(agy_bin, resolved_model, rec["sandbox"], settings_path, resume_session_id=resume)
        env = build_child_env(tmp_dir=tmp_dir, agy_bin=agy_bin, sandbox=rec["sandbox"])
        return dict(
            args=args,
            env=env,
            out=out,
            events=events,
            err=err,
            settings_file=settings_path,
            stdin_payload=encode_stdin_prompt(rec["prompt"]),
            stdin_dir=tmp_dir,
        )

    def _prepare_claude_cli_launch(self, rec, dispatch_id, cwd, resume):
        store = self.store
        model_slug, resolved_model, effort, sandbox = validate_claude_cli_options(
            rec["model"], rec["effort"], rec["sandbox"], rec.get("fast_mode", False)
        )
        prompt = rec.get("prompt") or ""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt cannot be empty")
        if len(prompt.encode("utf-8")) > CLAUDE_CLI_MAX_PROMPT_BYTES:
            raise ValueError("Prompt exceeds 500 KiB limit for claude_cli")
        rec["model"] = model_slug
        rec["effort"] = effort
        rec["sandbox"] = sandbox
        rec["resolved_model"] = resolved_model
        rec["fast_mode"] = False

        if resume:
            conflict = store.active_conversation_conflict(PROVIDER_CLAUDE_CLI, resume, exclude_dispatch_id=dispatch_id)
            if conflict:
                raise ValueError(
                    f"Claude CLI session {resume} already has a running dispatch ({conflict}). "
                    "Wait for it to finish before resuming."
                )

        exe = claude_cli_executable()
        if not exe:
            raise FileNotFoundError(
                "Official Claude CLI (`claude`) not found. Install Claude Code CLI or set CODEX_MONITOR_CLAUDE_BIN."
            )

        store._ensure_safe_dir(store.claude_cli_dir, create=True)
        store._ensure_safe_dir(store.claude_cli_dispatches, create=True)
        settings_path = store.claude_cli_dispatches / f"{dispatch_id}.settings.json"
        if settings_path.is_symlink():
            raise ValueError("Refusing symbolic link for Claude CLI settings file")
        atomic_write(
            settings_path,
            json.dumps(
                build_claude_cli_settings(sandbox, work_dir=cwd, log_dir=str(store.log_dir)),
                ensure_ascii=False,
            ),
            mode=0o600,
        )

        args = build_claude_cli_launch_args(
            model=model_slug,
            effort=effort,
            sandbox=sandbox,
            settings_file=settings_path,
            resume_session_id=resume,
        )
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = store.claude_cli_dir / f"claude-cli-reply-{stamp}-{dispatch_id[:12]}"
        out, events, err = stem.with_suffix(".md"), stem.with_suffix(".events.jsonl"), stem.with_suffix(".stderr.log")
        env = build_claude_cli_env(claude_bin=exe, sandbox=sandbox)
        return {
            "args": args,
            "env": env,
            "out": out,
            "events": events,
            "err": err,
            "stdin_payload": None,
            "stdin_dir": None,
            "settings_file": settings_path,
        }

    def approve(self, dispatch_id, model=None, effort=None, sandbox=None, fast_mode=None, provider=None):
        store = self.store
        # Refresh Gemini quota OUTSIDE the global store lock so other providers are never blocked.
        pre_gemini_quota = None
        if os.getenv("CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK") != "1":
            try:
                peek = store.record(dispatch_id)
                peek_old_prov = normalize_provider(peek.get("provider"), default=PROVIDER_CODEX)
                peek_prov = normalize_provider(provider, default=peek_old_prov) if provider is not None else peek_old_prov
            except (KeyError, ValueError, OSError):
                peek_prov = normalize_provider(provider, default=PROVIDER_CODEX) if provider is not None else None
            if peek_prov == PROVIDER_GEMINI_AGY:
                pre_gemini_quota = store.gemini_quota.refresh_live(force=True)

        with store.transaction():
            rec = store.record(dispatch_id)
            require_state(rec, "pending_approval")
            old_prov = normalize_provider(rec.get("provider"), default=PROVIDER_CODEX)
            orig_tier = rec.get("task_tier")
            prov = normalize_provider(provider, default=old_prov) if provider is not None else old_prov
            switched_provider = prov != old_prov
            old_record_path = store.record_path(dispatch_id, provider=old_prov) if switched_provider else None
            old_prompt_path = store.prompt_path(dispatch_id, provider=old_prov) if switched_provider else None
            if switched_provider:
                rec["provider"] = prov
                rec["resume_session_id"] = None
                rec["resolved_model"] = None
                rec["task_tier"] = None
                rec["routing_reason"] = ""
                if prov != PROVIDER_CODEX:
                    rec["fast_mode"] = False
            for key, value in (("model", model), ("effort", effort), ("sandbox", sandbox), ("fast_mode", fast_mode)):
                if value is not None:
                    rec[key] = value
            rec["fast_mode"] = bool(rec.get("fast_mode", False)) if prov == PROVIDER_CODEX else False

            # Enforce persisted cross-family anti-self-audit at approval/launch even after provider switches
            # or on legacy records lacking `requires_independent_review` (N3: inspect orig_tier before clearing).
            raw_authors = normalize_authors(rec.get("authored_by"))
            norm_tier = orig_tier
            req_indep = rec.get("requires_independent_review")
            if req_indep is None:
                req_indep = is_audit_tier(norm_tier) or (bool(raw_authors) and norm_tier not in NON_AUDIT_TIERS)
            if req_indep:
                eff_authors = raw_authors if raw_authors else (("gemini",) if is_audit_tier(norm_tier) else ())
                target_fam = provider_family(prov)
                if eff_authors and target_fam in eff_authors:
                    raise ValueError(
                        f"跨家族防自审拦截：该审查派单原作者包含 {', '.join(eff_authors)}，"
                        f"不能交由同家族引擎 {prov}（{target_fam}）启动，请在卡片上切换至异族引擎或改由人工复核。"
                    )

            cwd = rec["work_dir"]
            if not Path(cwd).is_absolute() or not Path(cwd).is_dir() or Path(cwd).resolve() != Path(cwd):
                raise ValueError("Dispatch working directory is unavailable")

            resume = rec.get("resume_session_id")
            if resume is not None:
                idx = store.index()
                provider_threads = idx["threads_by_provider"].get(prov, set())
                if not THREAD.fullmatch(resume) or resume not in provider_threads:
                    raise ValueError(
                        "Unknown Gemini resume conversation"
                        if prov == PROVIDER_GEMINI_AGY
                        else (
                            "Unknown Claude resume conversation"
                            if prov in (PROVIDER_CLAUDE_AGY, PROVIDER_CLAUDE_CLI)
                            else "Unknown Gemini resume thread"
                        )
                    )
                orig_dirs = store.verified_thread_work_dirs(resume, idx, exclude_dispatch_id=dispatch_id, provider=prov)
                if not orig_dirs:
                    raise ValueError(
                        f"Cannot safely resume thread {resume}: its original work_dir could not be verified. "
                        "Start a new thread instead."
                    )
                if len(orig_dirs) > 1:
                    raise ValueError(
                        f"Cannot safely resume thread {resume}: conflicting historical work_dirs "
                        f"({', '.join(orig_dirs)}). Start a new thread instead."
                    )
                if orig_dirs[0] != cwd:
                    raise ValueError(
                        f"Cannot resume thread {resume} in a different work_dir ({cwd}); "
                        f"original thread work_dir is {orig_dirs[0]}. Start a new thread instead."
                    )

            launch = None
            try:
                if prov == PROVIDER_CLAUDE_AGY:
                    launch = self._prepare_claude_launch(rec, dispatch_id, cwd, resume)
                elif prov == PROVIDER_GEMINI_AGY:
                    launch = self._prepare_gemini_launch(rec, dispatch_id, cwd, resume, pre_quota=pre_gemini_quota)
                elif prov == PROVIDER_CLAUDE_CLI:
                    launch = self._prepare_claude_cli_launch(rec, dispatch_id, cwd, resume)
                else:
                    launch = self._prepare_codex_launch(rec, dispatch_id, cwd, resume)

                if switched_provider:
                    store._ensure_safe_dir(store.dispatch_dir_for(prov), create=True)
                prompt_path = store.prompt_path(dispatch_id, provider=prov)
                if prompt_path.is_symlink():
                    raise ValueError("Refusing symbolic link for prompt file")
                if not prompt_path.is_file() or prompt_path.read_text(encoding="utf-8") != rec["prompt"]:
                    atomic_write(prompt_path, rec["prompt"])
            except BaseException:
                if launch and launch.get("settings_file"):
                    sf = Path(launch["settings_file"])
                    if not sf.is_symlink():
                        sf.unlink(missing_ok=True)
                if switched_provider:
                    new_prompt = store.prompt_path(dispatch_id, provider=prov)
                    if not new_prompt.is_symlink():
                        new_prompt.unlink(missing_ok=True)
                raise

            out, events, err = launch["out"], launch["events"], launch["err"]
            now = iso()
            rec.update(
                status="running",
                approved_at=now,
                started_at=now,
                pid=None,
                output_file=str(out),
                events_file=str(events),
                stderr_file=str(err),
            )
            if launch.get("settings_file"):
                rec["settings_file"] = str(launch["settings_file"])
            if switched_provider and old_record_path is not None and not old_record_path.is_symlink():
                old_raw = old_record_path.read_text(encoding="utf-8") if old_record_path.is_file() else None
                old_record_path.unlink(missing_ok=True)
                try:
                    store.write_record(rec)
                except BaseException:
                    if old_raw is not None:
                        atomic_write(old_record_path, old_raw)
                    raise
                if old_prompt_path is not None and not old_prompt_path.is_symlink():
                    old_prompt_path.unlink(missing_ok=True)
            else:
                store.write_record(rec)
            proc = None
            lease = None
            gate_w = None
            try:
                lease_path = self._lease_path(dispatch_id, provider=prov)
                lease = os.open(lease_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                gate_r, gate_w = os.pipe()
                with ExitStack() as stack:
                    stack.callback(os.close, gate_r)

                    def create(path):
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        return stack.enter_context(os.fdopen(fd, "wb"))

                    if launch["stdin_payload"] is not None:
                        stdin_file = stack.enter_context(
                            _unlinked_stdin_file(launch["stdin_dir"], launch["stdin_payload"])
                        )
                    else:
                        pfd = os.open(prompt_path, os.O_RDONLY | os.O_NOFOLLOW)
                        stdin_file = stack.enter_context(os.fdopen(pfd, "rb"))

                    create(out)
                    stdout, stderr = create(events), create(err)
                    # Gate execv on a 1-byte token written ONLY after PID & birth time
                    # are durably persisted. Run Python in isolated mode (-I -S) so
                    # project-local startup files in cwd can never execute before the sandbox.
                    gated_args = [sys.executable, "-I", "-S", "-c", GATE_EXEC_CODE, str(gate_r), *launch["args"]]
                    proc = subprocess.Popen(
                        gated_args,
                        cwd=cwd,
                        env=launch["env"],
                        stdin=stdin_file,
                        stdout=stdout,
                        stderr=stderr,
                        pass_fds=(gate_r,),
                        start_new_session=True,
                    )
                rec.update(pid=proc.pid, pid_birth=process_birth(proc.pid))
                store.write_record(rec)
                os.write(gate_w, b"G")
                os.close(gate_w)
                gate_w = None
                self.managed[dispatch_id] = proc
                watcher = threading.Thread(
                    target=self._watch,
                    args=(dispatch_id, proc, lease, prov, events),
                    name=f"{prov}-{dispatch_id[:12]}",
                    daemon=True,
                )
                watcher.start()
            except BaseException as exc:
                if gate_w is not None:
                    try:
                        os.close(gate_w)
                    except OSError:
                        pass
                if lease is not None:
                    os.close(lease)
                if proc:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                self.managed.pop(dispatch_id, None)
                if launch.get("settings_file"):
                    sf = Path(launch["settings_file"])
                    if not sf.is_symlink():
                        sf.unlink(missing_ok=True)
                rec.update(status="failed", finished_at=iso(), error_message=str(exc))
                store.write_record(rec)
                raise
            return rec

    def _detect_agy_forbidden_tool(self, events_path, offset):
        """Incrementally tail agy events_file for forbidden orchestration/schedule tools.

        Handles lines larger than `_AGY_TAIL_CHUNK_BYTES` (256 KiB) without stalling
        by scanning raw bytes and draining through the next newline.
        """
        if not events_path or not events_path.is_file():
            return None, offset
        try:
            with events_path.open("rb") as f:
                f.seek(offset)
                while True:
                    pos = f.tell()
                    line = f.readline(_AGY_TAIL_CHUNK_BYTES)
                    if not line:
                        return None, pos
                    if not line.endswith(b"\n"):
                        if len(line) < _AGY_TAIL_CHUNK_BYTES:
                            # True EOF mid-write: wait for line completion on next tick.
                            return None, pos
                        # Oversized line (>= 256 KiB): scan chunk and drain to newline so offset never stalls.
                        m = _AGY_FORBIDDEN_RAW_RE.search(line)
                        if m:
                            matched = m.group(1).decode("ascii", "ignore") if m.group(1) else "subagent"
                            return matched, f.tell()
                        tail_overlap = line[-128:]
                        while True:
                            chunk = f.readline(_AGY_TAIL_CHUNK_BYTES)
                            if not chunk:
                                # Reached EOF before newline on oversized line; advance past scanned bytes.
                                return None, f.tell()
                            m = _AGY_FORBIDDEN_RAW_RE.search(tail_overlap + chunk)
                            if m:
                                matched = m.group(1).decode("ascii", "ignore") if m.group(1) else "subagent"
                                return matched, f.tell()
                            if chunk.endswith(b"\n"):
                                offset = f.tell()
                                break
                            tail_overlap = chunk[-128:]
                        continue
                    offset = f.tell()
                    try:
                        obj = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(obj, dict) or obj.get("event") != "step_update":
                        continue
                    su = obj.get("step_update")
                    if not isinstance(su, dict):
                        continue
                    st = su.get("step_type")
                    tname = str(su.get("tool_name") or "").strip()
                    if not tname and isinstance(su.get("tool_info"), dict):
                        tname = str(su["tool_info"].get("name") or "").strip()
                    if st == "subagent" or tname in AGY_FORBIDDEN_TOOLS:
                        return (tname or st or "forbidden_tool"), offset
        except OSError:
            return None, offset

    def _kill_process_group(self, proc):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 1.5
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _watch(self, dispatch_id, proc, lease, prov=None, events_path=None):
        guard_kill = None
        stop_poll = threading.Event()
        quota_kill_event = threading.Event()
        quota_kill_box: list[tuple[str, str]] = []
        poll_thread = None
        skip_live_poll = os.getenv("CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK") == "1"
        try:
            if is_agy_provider(prov) and events_path is not None:
                offset = 0
                started_mono = time.monotonic()
                poll_interval = _env_float("CODEX_MONITOR_GEMINI_POLL_SECONDS", DEFAULT_GEMINI_POLL_SECONDS, minimum=0.1)
                max_seconds = _env_float("CODEX_MONITOR_GEMINI_MAX_SECONDS", DEFAULT_GEMINI_MAX_SECONDS, minimum=1.0)
                if prov == PROVIDER_GEMINI_AGY and not skip_live_poll:
                    def _poll_gemini_loop():
                        consecutive_failures = 0
                        while not stop_poll.wait(poll_interval):
                            if proc.poll() is not None:
                                return
                            try:
                                snap = self.store.gemini_quota.refresh_live(force=True)
                                cached = self.store.gemini_quota.read_cached()
                            except Exception:
                                snap = {"available": False, "error": "exception"}
                                cached = {}
                            blocked = (
                                (isinstance(snap, dict) and snap.get("ordinary_usage_allowed") is False)
                                or (isinstance(cached, dict) and cached.get("ordinary_usage_allowed") is False)
                                or (
                                    isinstance(cached, dict)
                                    and type(cached.get("blocked_until")) in (int, float)
                                    and cached["blocked_until"] > time.time()
                                )
                            )
                            if blocked:
                                quota_kill_box.append((
                                    "gemini_quota_guard_kill",
                                    "运行中检测到 Gemini 池触发 429 冷却保护，已终止后台任务以保全主对话 Neon。",
                                ))
                                quota_kill_event.set()
                                return
                            refresh_bad = (
                                not isinstance(snap, dict)
                                or snap.get("available") is not True
                                or bool(snap.get("error"))
                                or snap.get("stale") is True
                            )
                            if refresh_bad:
                                consecutive_failures += 1
                                if consecutive_failures >= 2:
                                    quota_kill_box.append((
                                        "gemini_quota_poll_failed",
                                        "连续 2 次实时查询 Gemini 额度失败/过期，为保护主对话 Neon 已终止后台任务。",
                                    ))
                                    quota_kill_event.set()
                                    return
                                continue
                            consecutive_failures = 0
                            rem_5h, _ = _extract_remaining(snap)
                            if rem_5h is not None and rem_5h < GEMINI_READONLY_5H_KILL:
                                quota_kill_box.append((
                                    "gemini_quota_guard_kill",
                                    f"运行中触发 Gemini 额度急停保护（5h 剩余 {rem_5h:.1f}% < 急停线 {GEMINI_READONLY_5H_KILL:.0f}%），已终止后台任务以保全主对话 Neon。",
                                ))
                                quota_kill_event.set()
                                return

                    poll_thread = threading.Thread(
                        target=_poll_gemini_loop,
                        name=f"gem-qpoll-{dispatch_id[:12]}",
                        daemon=True,
                    )
                    poll_thread.start()

                while proc.poll() is None:
                    forbidden, offset = self._detect_agy_forbidden_tool(events_path, offset)
                    if forbidden:
                        self._kill_process_group(proc)
                        break
                    if prov == PROVIDER_GEMINI_AGY:
                        if quota_kill_event.is_set():
                            guard_kill = quota_kill_box[0] if quota_kill_box else (
                                "gemini_quota_guard_kill",
                                "运行中触发 Gemini 额度急停保护，已终止后台任务以保全主对话 Neon。",
                            )
                            self._kill_process_group(proc)
                            break
                        if (time.monotonic() - started_mono) >= max_seconds:
                            guard_kill = (
                                "gemini_wall_clock_timeout",
                                f"Gemini 后台派单已超过单次最长运行上限（{int(max_seconds)}s），已自动停止以保护共享额度池。",
                            )
                            self._kill_process_group(proc)
                            break
                    time.sleep(0.25)
            proc.wait()
            exited_at = time.time()
            stop_poll.set()
            if poll_thread is not None:
                poll_thread.join(timeout=0.3)

            # Capture after-run Gemini quota OUTSIDE the global store lock (only on normal exit).
            # N5: If an in-flight poll coalesced a snapshot captured before process exit, refresh once more.
            quota_after_snap = None
            if (
                prov == PROVIDER_GEMINI_AGY
                and proc.returncode == 0
                and guard_kill is None
                and not skip_live_poll
            ):
                try:
                    quota_after_snap = self.store.gemini_quota.refresh_live(force=True)
                    cap_ts = parse_iso_timestamp(
                        quota_after_snap.get("captured_at") if isinstance(quota_after_snap, dict) else None
                    )
                    if cap_ts is not None and cap_ts < (exited_at - 0.5):
                        quota_after_snap = self.store.gemini_quota.refresh_live(force=True)
                except Exception:
                    quota_after_snap = None

            with self.store.transaction():
                try:
                    rec = self.store.record(dispatch_id)
                except KeyError:
                    return
                if rec["status"] in ("running", "cancelled") and rec.get("pid") == proc.pid:
                    self._finalize(rec, proc.returncode, guard_kill=guard_kill, quota_after_snap=quota_after_snap)
        finally:
            stop_poll.set()
            self.managed.pop(dispatch_id, None)
            os.close(lease)

    def _finalize_claude(
        self,
        rec,
        exit_code,
        *,
        provider=PROVIDER_CLAUDE_AGY,
        guard_kill=None,
        quota_after_snap=None,
    ):
        is_gemini = provider == PROVIDER_GEMINI_AGY
        provider_label = "Gemini (agy)" if is_gemini else "Claude (agy)"
        quota_store = self.store.gemini_quota if is_gemini else self.store.claude_quota
        dispatch_dir = self.store.gemini_dispatches if is_gemini else self.store.claude_dispatches

        ep = self.store.artifact(rec, "events_file", ".events.jsonl")
        out_path = self.store.artifact(rec, "output_file", ".md")
        stderr_text = stderr_tail(self.store.artifact(rec, "stderr_file", ".stderr.log"))
        parsed = parse_claude_events(ep if ep and ep.is_file() else None, include_full_response=True)

        expected_model = rec.get("resolved_model")
        expected_tid = rec.get("resume_session_id")
        if guard_kill is not None:
            status = "failed"
            failure_reason, error_message = guard_kill
            warnings = list(parsed.get("warnings") or [])
            full_response = ""
        else:
            status, failure_reason, error_message, warnings, full_response = classify_claude_terminal(
                parsed,
                exit_code,
                expected_model=expected_model,
                expected_thread_id=expected_tid,
                stderr_text=stderr_text,
                provider_label=provider_label,
            )

        # Verify fresh-launch origin_work_dir before trusting thread provenance for future resumes.
        if not rec.get("resume_session_id") and parsed.get("init_cwd"):
            if normalize_dir(parsed["init_cwd"]) == normalize_dir(rec.get("work_dir")):
                rec["origin_work_dir"] = normalize_dir(rec["work_dir"])

        # Materialize full verbatim reply durably BEFORE committing completed status.
        # Do not persist unverified/mismatched output as final_reply on failed runs.
        if status == "completed" and out_path and full_response and not out_path.is_symlink():
            try:
                atomic_write(out_path, full_response, mode=0o600)
            except OSError as exc:
                status = "failed"
                failure_reason = "reply_write_failed"
                error_message = f"Failed to persist {provider_label} final reply: {exc}"

        if rec["status"] != "cancelled":
            rec["status"] = status
            if failure_reason:
                rec["failure_reason"] = failure_reason
            if status == "failed":
                rec["error_message"] = error_message
                combined_err = "\n".join(x for x in (error_message, stderr_text) if isinstance(x, str) and x.strip())
                quota_store.record_rate_limit_error(combined_err)
        if warnings:
            rec["warnings"] = list(dict.fromkeys([*(rec.get("warnings") or []), *warnings]))
        if (
            is_gemini
            and exit_code == 0
            and rec["status"] != "cancelled"
            and rec.get("quota_before")
            and isinstance(quota_after_snap, dict)
        ):
            compact_after = _compact_quota_pcts(quota_after_snap)
            if compact_after:
                rec["quota_after"] = compact_after
                delta = _compute_quota_delta(rec.get("quota_before"), compact_after)
                if delta:
                    rec["pool_delta_incl_main_chat"] = delta
                    rec["quota_delta"] = delta
        safe_tid = (
            rec.get("thread_id")
            if failure_reason in ("resume_thread_mismatch", "thread_identity_mismatch")
            else (parsed.get("thread_id") or rec.get("thread_id"))
        )
        rec.update(
            exit_code=exit_code,
            thread_id=safe_tid,
            finished_at=rec.get("finished_at") or iso(),
        )
        self.store.write_record(rec)
        # Clean up dispatch-owned settings file if present.
        sf = rec.get("settings_file")
        if isinstance(sf, str) and sf:
            sp = Path(sf)
            if sp.parent == dispatch_dir and not sp.is_symlink():
                sp.unlink(missing_ok=True)
        return rec

    def _finalize_claude_cli(self, rec, exit_code):
        ep = self.store.artifact(rec, "events_file", ".events.jsonl")
        out_path = self.store.artifact(rec, "output_file", ".md")
        stderr_text = stderr_tail(self.store.artifact(rec, "stderr_file", ".stderr.log"))
        parsed = parse_claude_cli_events(ep if ep and ep.is_file() else None, include_full_response=True)

        # Passively persist all observed 5h/7d rate limits (0 extra tokens),
        # using event written_at or events_file mtime so restarts never fabricate freshness.
        fallback_stamp = None
        if ep and ep.is_file():
            try:
                fallback_stamp = iso(ep.stat().st_mtime)
            except OSError:
                fallback_stamp = None
        snaps = parsed.get("rate_limit_snapshots") or (
            [parsed["rate_limit_snapshot"]] if parsed.get("rate_limit_snapshot") else []
        )
        for rl in snaps:
            if isinstance(rl, dict) and isinstance(rl.get("rate_limit_info"), dict):
                self.store.claude_cli_quota.update_from_rate_limit_event(
                    rl["rate_limit_info"],
                    captured_at=rl.get("written_at") or fallback_stamp,
                )

        expected_model = rec.get("resolved_model") or rec.get("model")
        expected_tid = rec.get("resume_session_id")
        status, failure_reason, error_message, warnings, full_response = classify_claude_cli_terminal(
            parsed,
            exit_code,
            expected_model=expected_model,
            expected_thread_id=expected_tid,
            stderr_text=stderr_text,
        )

        if not rec.get("resume_session_id") and parsed.get("init_cwd"):
            if normalize_dir(parsed["init_cwd"]) == normalize_dir(rec.get("work_dir")):
                rec["origin_work_dir"] = normalize_dir(rec["work_dir"])

        if status == "completed" and out_path and full_response and not out_path.is_symlink():
            try:
                atomic_write(out_path, full_response, mode=0o600)
            except OSError as exc:
                status = "failed"
                failure_reason = "reply_write_failed"
                error_message = f"Failed to persist Claude CLI final reply: {exc}"

        if rec["status"] != "cancelled":
            rec["status"] = status
            if failure_reason:
                rec["failure_reason"] = failure_reason
            if status == "failed":
                rec["error_message"] = error_message
        if warnings:
            rec["warnings"] = warnings
        safe_tid = (
            rec.get("thread_id")
            if failure_reason in ("resume_thread_mismatch", "thread_identity_mismatch")
            else (parsed.get("thread_id") or rec.get("thread_id"))
        )
        rec.update(
            exit_code=exit_code,
            thread_id=safe_tid,
            finished_at=rec.get("finished_at") or iso(),
        )
        self.store.write_record(rec)
        sf = rec.get("settings_file")
        if isinstance(sf, str) and sf:
            sp = Path(sf)
            if sp.parent == self.store.claude_cli_dispatches and not sp.is_symlink():
                sp.unlink(missing_ok=True)
        return rec

    def _finalize(self, rec, exit_code, *, guard_kill=None, quota_after_snap=None):
        prov = rec.get("provider") or PROVIDER_CODEX
        if prov == PROVIDER_CLAUDE_AGY:
            return self._finalize_claude(rec, exit_code, provider=PROVIDER_CLAUDE_AGY, guard_kill=guard_kill)
        if prov == PROVIDER_GEMINI_AGY:
            return self._finalize_claude(
                rec,
                exit_code,
                provider=PROVIDER_GEMINI_AGY,
                guard_kill=guard_kill,
                quota_after_snap=quota_after_snap,
            )
        if prov == PROVIDER_CLAUDE_CLI:
            return self._finalize_claude_cli(rec, exit_code)

        ep = self.store.artifact(rec, "events_file", ".events.jsonl")
        parsed = parse_events(ep if ep and ep.is_file() else None)
        if rec["status"] != "cancelled":
            if exit_code is None:
                # An output file alone may be empty, partial, or stale.
                status = "completed" if parsed["outcome"] == "completed" else "failed"
            else:
                status = "completed" if exit_code == 0 else "failed"
            rec["status"] = status
            if status == "failed":
                tail = stderr_tail(self.store.artifact(rec, "stderr_file", ".stderr.log"))
                message = tail or parsed["error_message"] or f"Codex exited with code {exit_code}"
                if exit_code is None:
                    message = "Process exited without a recorded turn.completed after restart." + (
                        " " + tail if tail else ""
                    )
                rec["error_message"] = message
        rec.update(
            exit_code=exit_code,
            thread_id=parsed["thread_id"] or rec.get("thread_id"),
            finished_at=rec.get("finished_at") or iso(),
        )
        self.store.write_record(rec)
        sf = rec.get("settings_file")
        if isinstance(sf, str) and sf:
            sp = Path(sf)
            if sp.parent == self.store.claude_cli_dispatches and not sp.is_symlink():
                sp.unlink(missing_ok=True)
        return rec

    def reconcile(self, dispatch_id):
        rec = self.store.record(dispatch_id)
        if rec["status"] != "running" or dispatch_id in self.managed or alive(rec):
            return rec
        prov = rec.get("provider") or PROVIDER_CODEX
        with self.store.transaction():
            rec = self.store.record(dispatch_id)
            if (
                rec["status"] == "running"
                and dispatch_id not in self.managed
                and not alive(rec)
                and not self._watcher_alive(dispatch_id, provider=prov)
            ):
                return self._finalize(rec, None)
            return rec

    def reconcile_running(self):
        for r in self.store.tracked():
            if r["status"] == "running" and r["dispatch_id"] not in self.managed:
                self.reconcile(r["dispatch_id"])

    def reject(self, dispatch_id, reason):
        with self.store.transaction():
            rec = self.store.record(dispatch_id)
            require_state(rec, "pending_approval")
            if len(reason.encode("utf-8")) > 4096:
                raise ValueError("Rejection reason exceeds 4 KiB")
            rec.update(status="rejected", finished_at=iso(), reject_reason=reason)
            self.store.write_record(rec)
            return rec

    def cancel(self, dispatch_id):
        with self.store.transaction():
            rec = self.store.record(dispatch_id)
            require_state(rec, "running")
            prov = rec.get("provider") or PROVIDER_CODEX
            proc = self.managed.get(dispatch_id)
            if not alive(rec):
                if proc is None and self._watcher_alive(dispatch_id, provider=prov):
                    raise ValueError("Worker has exited and its watcher is finalizing the result")
                return self._finalize(rec, proc.poll() if proc else None)
            pid = rec["pid"]
            # The launcher's child is a session leader. After restart, verify
            # birth time before signalling: a reused PID may belong to anybody.
            if not proc and (not rec.get("pid_birth") or rec["pid_birth"] != process_birth(pid)):
                raise ValueError("Cannot verify process identity for cancellation")
            try:
                if os.getpgid(pid) != pid:
                    raise ValueError("Dispatch process group does not match its PID")
                os.killpg(pid, signal.SIGTERM)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if proc:
                        proc.poll()
                    os.killpg(pid, 0)
                    time.sleep(0.05)
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            rec.update(status="cancelled", finished_at=iso())
            if proc:
                rec["exit_code"] = proc.wait()
            return self._finalize(rec, rec.get("exit_code"))
