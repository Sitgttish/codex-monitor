"""Approval and process lifecycle. All state transitions use the same disk lock."""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from .events import THREAD, parse_events
from .store import atomic_write, iso, validate_options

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


class Runner:
    def __init__(self, store):
        self.store = store
        self.managed = {}

    def _lease_path(self, dispatch_id):
        return self.store.record_path(dispatch_id).with_suffix(".watch.lock")

    def _watcher_alive(self, dispatch_id):
        # A different MCP server or waiter may see an exited child before its
        # watcher has committed the actual exit code. Only recover abandoned runs.
        try:
            fd = os.open(self._lease_path(dispatch_id), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def approve(self, dispatch_id, model=None, effort=None, sandbox=None, fast_mode=None):
        store = self.store
        with store.transaction():
            rec = store.record(dispatch_id)
            require_state(rec, "pending_approval")
            for key, value in (("model", model), ("effort", effort), ("sandbox", sandbox), ("fast_mode", fast_mode)):
                if value is not None:
                    rec[key] = value
            rec["fast_mode"] = rec.get("fast_mode", False)
            validate_options(rec["model"], rec["effort"], rec["sandbox"], rec["fast_mode"])
            cwd = rec["work_dir"]
            if not Path(cwd).is_absolute() or not Path(cwd).is_dir() or Path(cwd).resolve() != Path(cwd):
                raise ValueError("Dispatch working directory is unavailable")
            resume = rec.get("resume_session_id")
            if resume is not None:
                idx = store.index()
                if not THREAD.fullmatch(resume) or resume not in idx["threads"]:
                    raise ValueError("Unknown Gemini resume thread")
                orig_dirs = store.verified_thread_work_dirs(resume, idx, exclude_dispatch_id=dispatch_id)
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
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            stem = store.log_dir / f"codex-reply-{stamp}-{dispatch_id[:12]}"
            out, events, err = (stem.with_suffix(ext) for ext in (".md", ".events.jsonl", ".stderr.log"))
            args = [executable(), "exec"] + (["resume"] if resume else [])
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
            prompt_path = store.dispatches / (dispatch_id + ".prompt.md")
            if prompt_path.is_symlink():
                raise ValueError("Refusing symbolic link for prompt file")
            if not prompt_path.is_file() or prompt_path.read_text(encoding="utf-8") != rec["prompt"]:
                atomic_write(prompt_path, rec["prompt"])
            # Durably claim before spawning. Passing the immutable prompt file directly
            # as stdin ensures the surviving child receives the complete prompt even if
            # this MCP server exits immediately after spawn.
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
            store.write_record(rec)
            proc = None
            lease = None
            gate_w = None
            try:
                lease = os.open(self._lease_path(dispatch_id), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                gate_r, gate_w = os.pipe()
                with ExitStack() as stack:
                    stack.callback(os.close, gate_r)

                    def create(path):
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        return stack.enter_context(os.fdopen(fd, "wb"))

                    pfd = os.open(prompt_path, os.O_RDONLY | os.O_NOFOLLOW)
                    stdin_file = stack.enter_context(os.fdopen(pfd, "rb"))
                    create(out)
                    stdout, stderr = create(events), create(err)
                    # Gate execv on a 1-byte token written ONLY after PID & birth time
                    # are durably persisted. Run Python in isolated mode (-I -S) so
                    # project-local startup files in cwd can never execute before Codex's sandbox.
                    gated_args = [sys.executable, "-I", "-S", "-c", GATE_EXEC_CODE, str(gate_r), *args]
                    proc = subprocess.Popen(
                        gated_args,
                        cwd=cwd,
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
                    name=f"codex-{dispatch_id[:12]}",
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

    def _finalize(self, rec, exit_code):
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
        with self.store.transaction():
            rec = self.store.record(dispatch_id)
            if (
                rec["status"] == "running"
                and dispatch_id not in self.managed
                and not alive(rec)
                and not self._watcher_alive(dispatch_id)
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
            proc = self.managed.get(dispatch_id)
            if not alive(rec):
                if proc is None and self._watcher_alive(dispatch_id):
                    raise ValueError("Codex has exited and its watcher is finalizing the result")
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
