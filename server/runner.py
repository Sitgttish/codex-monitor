"""Approval and process lifecycle for Codex and Claude (agy).

All state transitions use the same disk lock.
"""

from __future__ import annotations

import fcntl
import json
import os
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
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CODEX,
    agy_executable,
    build_child_env,
    build_launch_args,
    build_settings,
    encode_stdin_prompt,
    normalize_provider,
    validate_claude_options,
    validate_claude_prompt,
)
from .events import THREAD, classify_claude_terminal, parse_claude_events, parse_events
from .store import atomic_write, iso, normalize_dir, validate_options

GATE_EXEC_CODE = (
    "import os,sys;"
    "fd=int(sys.argv[1]);"
    "tok=os.read(fd,1);"
    "os.close(fd);"
    "sys.exit(1) if tok!=b'G' else os.execv(sys.argv[2],sys.argv[2:])"
)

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
        atomic_write(settings_path, json.dumps(build_settings(rec["sandbox"]), ensure_ascii=False), mode=0o600)

        args = build_launch_args(agy_bin, resolved_model, rec["sandbox"], settings_path, resume_session_id=resume)
        env = build_child_env(tmp_dir=tmp_dir, agy_bin=agy_bin)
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

    def approve(self, dispatch_id, model=None, effort=None, sandbox=None, fast_mode=None, provider=None):
        store = self.store
        with store.transaction():
            rec = store.record(dispatch_id)
            require_state(rec, "pending_approval")
            old_prov = normalize_provider(rec.get("provider"), default=PROVIDER_CODEX)
            prov = normalize_provider(provider, default=old_prov) if provider is not None else old_prov
            switched_provider = prov != old_prov
            old_record_path = store.record_path(dispatch_id, provider=old_prov) if switched_provider else None
            old_prompt_path = store.prompt_path(dispatch_id, provider=old_prov) if switched_provider else None
            if switched_provider:
                rec["provider"] = prov
                rec["resume_session_id"] = None
                rec["resolved_model"] = None
                if prov == PROVIDER_CLAUDE_AGY:
                    rec["fast_mode"] = False
            for key, value in (("model", model), ("effort", effort), ("sandbox", sandbox), ("fast_mode", fast_mode)):
                if value is not None:
                    rec[key] = value
            rec["fast_mode"] = bool(rec.get("fast_mode", False)) if prov == PROVIDER_CODEX else False

            cwd = rec["work_dir"]
            if not Path(cwd).is_absolute() or not Path(cwd).is_dir() or Path(cwd).resolve() != Path(cwd):
                raise ValueError("Dispatch working directory is unavailable")

            resume = rec.get("resume_session_id")
            if resume is not None:
                idx = store.index()
                provider_threads = idx["threads_by_provider"].get(prov, set())
                if not THREAD.fullmatch(resume) or resume not in provider_threads:
                    raise ValueError(
                        "Unknown Claude resume conversation"
                        if prov == PROVIDER_CLAUDE_AGY
                        else "Unknown Gemini resume thread"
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
                    args=(dispatch_id, proc, lease),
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

    def _watch(self, dispatch_id, proc, lease):
        try:
            proc.wait()
            with self.store.transaction():
                rec = self.store.record(dispatch_id)
                if rec["status"] in ("running", "cancelled") and rec.get("pid") == proc.pid:
                    self._finalize(rec, proc.returncode)
        finally:
            self.managed.pop(dispatch_id, None)
            os.close(lease)

    def _finalize_claude(self, rec, exit_code):
        ep = self.store.artifact(rec, "events_file", ".events.jsonl")
        out_path = self.store.artifact(rec, "output_file", ".md")
        stderr_text = stderr_tail(self.store.artifact(rec, "stderr_file", ".stderr.log"))
        parsed = parse_claude_events(ep if ep and ep.is_file() else None, include_full_response=True)

        expected_model = rec.get("resolved_model")
        expected_tid = rec.get("resume_session_id")
        status, failure_reason, error_message, warnings, full_response = classify_claude_terminal(
            parsed,
            exit_code,
            expected_model=expected_model,
            expected_thread_id=expected_tid,
            stderr_text=stderr_text,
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
                error_message = f"Failed to persist Claude final reply: {exc}"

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
        # Clean up dispatch-owned settings file if present.
        sf = rec.get("settings_file")
        if isinstance(sf, str) and sf:
            sp = Path(sf)
            if sp.parent == self.store.claude_dispatches and not sp.is_symlink():
                sp.unlink(missing_ok=True)
        return rec

    def _finalize(self, rec, exit_code):
        prov = rec.get("provider") or PROVIDER_CODEX
        if prov == PROVIDER_CLAUDE_AGY:
            return self._finalize_claude(rec, exit_code)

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
