import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters, stdio_client

from server import quota as quota_module, store as store_module
from server.events import OUTPUT_LIMIT, REPLY_LIMIT, parse_events, wire_size
from server.runner import alive
from server.quota import Quota
from server.store import Store, iso, validate_options

ROOT = Path(__file__).resolve().parents[1]
URI = "ui://codex-monitor/app.html"
INLINE_URI = "ui://codex-monitor/inline.html"
THREAD = "01234567-1234-7123-8123-0123456789ab"
FOREIGN = "01234567-1234-7123-8123-0123456789ac"
WAITER = ROOT / "bin/wait_dispatch.py"

MOCK_RPC = r"""
import json, os, signal, sys, time
from pathlib import Path
if sys.argv[1:] == ["app-server"]:
    def receive(message):
        assert json.loads(sys.stdin.readline()) == message
    def response(**message):
        print(json.dumps(message), flush=True)
    receive(dict(jsonrpc="2.0", id=1, method="initialize", params={
        "clientInfo": {"name": "codex-monitor", "version": "1.0.0"},
        "capabilities": {"experimentalApi": True},
    }))
    response(method="remoteControl/status/changed", params={"status": "connected"})
    response(id=1, result={"userAgent": "mock"})
    receive(dict(jsonrpc="2.0", method="initialized"))
    receive(dict(jsonrpc="2.0", id=2, method="account/rateLimits/read", params={}))
    if os.getenv("QUOTA_MOCK_PID"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path(os.environ["QUOTA_MOCK_PID"]).write_text(str(os.getpid()))
        time.sleep(60)
    if os.getenv("QUOTA_MOCK_OFFLINE"):
        response(id=2, error={"code": -32000, "message": "sensitive diagnostics"})
    else:
        response(method="remoteControl/status/changed", params={"status": "listening"})
        response(id=2, result={"ordinaryUsageAllowed": True, "rateLimits": {
            "limitId": "codex", "planType": "prolite",
            "primary": {"usedPercent": 13.2, "windowDurationMins": 10080, "resetsAt": 4000000000},
            "secondary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 1},
            "credits": {"hasCredits": True, "unlimited": False, "balance": "1.25"},
        }})
    sys.stdin.read()  # Keep the server alive until the client closes its pipes.
    sys.exit(0)
"""

MOCK = MOCK_RPC + r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
def emit(kind, **kw):
    print(json.dumps(dict(type=kind, **kw)), flush=True)
def item(kind, ident, typ, **kw):
    emit("item." + kind, item=dict(id=ident, type=typ, **kw))
args = sys.argv[1:]
prompt = sys.stdin.read()
with open("invocations", "a") as log:
    print(json.dumps(dict(args=args, cwd=os.getcwd(), prompt=prompt, pid=os.getpid())), file=log)
emit("thread.started", thread_id="01234567-1234-7123-8123-0123456789ab")
emit("turn.started")
item("completed", "note", "agent_message", text="Inspecting changes")
item("completed", "thought", "reasoning", text="Comparing results")
item("started", "command", "command_execution", command="echo fixture", aggregated_output="", exit_code=None)
if prompt == "resist termination":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"])
    Path("child-pid").write_text(str(child.pid))
if prompt == "fail":
    emit("turn.failed", error={"message": "mock failure"})
    print("stderr failure detail", file=sys.stderr)
    sys.exit(7)
until = time.monotonic() + 12
while not Path("release").is_file() and time.monotonic() < until:
    time.sleep(.015)
item("completed", "command", "command_execution", command="echo fixture", aggregated_output="界"*6000, exit_code=0)
item("completed", "web", "web_search", query="test", action={"type":"search"},results=[{"domain":"example.org","snippet":"answer"}])
item("completed", "files", "file_change", changes=[{"path":"report.txt","kind":"add"}])
reply = "verified mock reply"
Path(args[args.index("-o")+1]).write_text(reply)
item("completed", "reply", "agent_message", text=reply)
emit("turn.completed", usage={"input_tokens":100,"cached_input_tokens":20,"output_tokens":6,"reasoning_output_tokens":2})
"""


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def quota_event(stamp, *, used=3, minutes=10080, reset=4_000_000_000):
    return dict(
        timestamp=iso(stamp), ordinal=1, type="event_msg",
        payload=dict(type="token_count", rate_limits=dict(
            limit_id="codex", plan_type="prolite",
            primary=dict(used_percent=used, window_minutes=minutes, resets_at=reset),
            secondary=None, credits=dict(has_credits=False, unlimited=False, balance="0"),
        )),
    )


class QuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.store = Store(self.base / "logs", self.base / "sessions", self.base / "data")
        self.folder = self.store.sessions_dir / "2026/12/03"
        self.path = self.folder / f"rollout-fixture-{FOREIGN}.jsonl"
        self.now = time.time()
        self.bin = self.base / "mock codex"
        self.bin.write_text("#!" + sys.executable + "\n" + MOCK_RPC)
        self.bin.chmod(0o700)

    def test_rollout_tail_cache_and_privacy(self):
        secret = "unique personal message and title"
        unknown = "unexpected string on a quota event"
        personal = dict(type="event_msg", payload={
            "type": "user_message", "message": secret, "unrelated_data": quota_event(self.now),
        })
        event = quota_event(self.now - 5, used=3.25)
        event["payload"]["rate_limits"]["private_title"] = unknown
        write_lines(self.path, [quota_event(self.now + 90, used=99), {"message": "x" * quota_module.TAIL_BYTES},
                                personal, event, dict(type="session_meta", payload={"title": secret})])
        with self.path.open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"token_count","rate_limits":')
        external = self.base / "outside.jsonl"
        write_lines(external, [quota_event(self.now + 120, used=99)])
        (self.folder / "rollout-symlink.jsonl").symlink_to(external)
        other_day = self.base / "unrelated-day"
        write_lines(other_day / "rollout-unrelated.jsonl", [quota_event(self.now + 100, used=99)])
        (self.folder.parent / "04").symlink_to(other_day, target_is_directory=True)
        too_old = self.folder / "rollout-too-old.jsonl"
        write_lines(too_old, [quota_event(self.now + 100, used=99)])
        os.utime(too_old, (self.now - 120, self.now - 120))
        for index in range(4):
            write_lines(self.folder / f"rollout-unrelated-{index}.jsonl", [personal])
        with (
            patch.object(quota_module, "_read_rollout", wraps=quota_module._read_rollout) as read,
            patch.object(quota_module, "_rate_limits", side_effect=AssertionError("Network used by a fast read")),
            patch.object(store_module, "rollout_turns", side_effect=AssertionError("Personal rollout indexed")),
            patch.object(quota_module.json, "loads", wraps=json.loads) as decode,
        ):
            quota = self.store.quota.read_cached_or_rollout()
            self.assertTrue(decode.call_args_list)
            self.assertTrue(all(secret.encode() not in call.args[0] for call in decode.call_args_list))
            state = self.store.list_state()
            self.store.fingerprint()
        self.assertEqual(read.call_count, 5)
        self.assertEqual(quota, state["quota"])
        self.assertEqual(quota["source"], "rollout_snapshot")
        self.assertEqual(quota["captured_at"], event["timestamp"])
        self.assertEqual(quota["primary"]["label"], "周限额（7天）")
        self.assertEqual(quota["primary"]["remaining_percent"], 96.8)
        self.assertEqual(state["projects"], [])
        self.assertNotIn(secret, json.dumps(state))
        self.assertNotIn(unknown, json.dumps(state))
        self.assertFalse(self.store.data_dir.exists())

    def test_invalid_or_symlinked_cache_is_ignored(self):
        self.store.data_dir.mkdir()
        path = self.store.data_dir / "quota_cache.json"
        path.write_text('{"available": true, "captured_at": "invalid"}')
        self.assertEqual(self.store.quota.read_cached_or_rollout()["source"], "unavailable")
        write_lines(self.path, [quota_event(self.now - 5, minutes=120)])
        quota = Quota(self.store.sessions_dir, self.store.data_dir)
        outside = self.base / "outside-cache.json"
        outside.write_text(json.dumps(dict(
            available=True, captured_at=iso(self.now + 10),
            primary=dict(window_minutes=300, used_percent=99),
        )))
        path.unlink()
        path.symlink_to(outside)
        result = quota.read_cached_or_rollout()
        self.assertEqual(result["source"], "rollout_snapshot")
        self.assertEqual(result["primary"]["label"], "2小时限额")

    def test_live_normalization_cache_freshness_and_expired_windows(self):
        write_lines(self.path, [quota_event(self.now - 10, used=20, minutes=1440)])
        with patch.dict(os.environ, CODEX_MONITOR_CODEX_BIN=str(self.bin)):
            live = self.store.quota.refresh_live()
        self.assertEqual(live["source"], "live_rpc")
        self.assertTrue(live["ordinary_usage_allowed"])
        self.assertEqual(live["credits"], dict(has_credits=True, unlimited=False, balance="1.25"))
        self.assertEqual(live["primary"]["remaining_percent"], 86.8)
        self.assertEqual(live["secondary"], dict(
            label="5小时限额", window_minutes=300, used_percent=0.0, remaining_percent=100.0,
            resets_at=1, reset_expired=True,
        ))
        path = self.store.data_dir / "quota_cache.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        fresh = Quota(self.store.sessions_dir, self.store.data_dir)
        self.assertEqual(fresh.read_cached_or_rollout(), live)
        capture = store_module.seconds(live["captured_at"])
        with patch.object(quota_module.time, "time", return_value=capture + 61):
            self.assertEqual(fresh.read_cached_or_rollout()["source"], "cached_rpc")
        write_lines(self.path, [quota_event(capture + 1, used=25, minutes=2880, reset=int(capture) + 2)])
        with patch.object(quota_module.time, "time", return_value=capture + 3):
            newer = fresh.read_cached_or_rollout()
        self.assertEqual(newer["source"], "rollout_snapshot")
        self.assertEqual(newer["primary"]["label"], "2天限额")
        self.assertEqual(newer["primary"]["used_percent"], 0.0)
        self.assertEqual(newer["primary"]["remaining_percent"], 100.0)
        self.assertTrue(newer["primary"]["reset_expired"])

    def test_offline_and_timeout_fallback_without_diagnostics_or_child_leaks(self):
        write_lines(self.path, [quota_event(self.now - 5, minutes=45)])
        quota = Quota(self.store.sessions_dir, self.store.data_dir, timeout=0.75)
        with patch.dict(os.environ, CODEX_MONITOR_CODEX_BIN=str(self.bin), QUOTA_MOCK_OFFLINE="1"):
            fallback = quota.refresh_live()
        self.assertEqual(fallback["source"], "rollout_snapshot")
        self.assertEqual(fallback["primary"]["label"], "45分钟限额")
        self.assertTrue(fallback["error"])
        self.assertNotIn("sensitive diagnostics", json.dumps(fallback))
        pid_file = self.base / "mock-pid"
        started = time.monotonic()
        with patch.dict(os.environ, CODEX_MONITOR_CODEX_BIN=str(self.bin), QUOTA_MOCK_PID=str(pid_file)):
            result = quota.refresh_live()
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("timed out", result["error"])
        self.assertEqual(result["captured_at"], fallback["captured_at"])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        self.assertFalse(self.store.data_dir.exists())


class HistoricalTests(unittest.TestCase):
    def test_annotations_and_overview_metrics_follow_bridge_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            store = Store(base / "logs", base / "sessions", base / "data")
            history = store.log_dir / "codex-reply-script.events.jsonl"
            write_lines(history, [
                dict(type="thread.started", thread_id=THREAD),
                dict(type="item.completed", item=dict(id="cmd", type="command_execution", command="/bin/zsh -lc 'rg -n fixture'")),
                dict(type="item.completed", item=dict(id="web", type="web_search", query="fixture")),
                dict(type="item.completed", item=dict(id="files", type="file_change", changes=[dict(path="a.txt", kind="add")])),
                dict(type="turn.completed"),
            ])
            original = history.read_bytes()
            annotations = store.log_dir / "summaries.json"
            fallback = store.data_dir / "summaries.json"
            fallback.parent.mkdir()
            fallback.write_text(json.dumps({THREAD: {"human_summary": "Fallback", "source_conversation": "Gemini chat"}}))
            annotations.write_text("{ malformed")
            self.assertEqual(store.detail(THREAD)["human_summary"], "Fallback")
            fingerprint = store.fingerprint()["fingerprint"]
            annotations.write_text(json.dumps({
                history.name: {"title": "已检查的项目", "human_summary": "找出哪些文件需要更新"},
            }))
            self.assertNotEqual(store.fingerprint()["fingerprint"], fingerprint)
            detail = store.detail(THREAD)
            session = store.list_state()["projects"][0]["sessions"][0]
            for response in (detail, session):
                self.assertEqual(response["title"], "已检查的项目")
                self.assertEqual(response["human_summary"], "找出哪些文件需要更新")
                self.assertEqual(response["source_conversation"], "Gemini chat")
            old_round, = detail["rounds"]
            self.assertEqual(old_round["human_summary"], session["human_summary"])
            self.assertEqual(old_round["source_conversation"], session["source_conversation"])
            self.assertEqual(session["latest_activity"], "$ rg -n fixture")
            self.assertEqual(session["elapsed_seconds"], old_round["duration_seconds"])
            self.assertEqual([session[k] for k in ("command_count", "web_search_count", "file_change_count")], [1, 1, 1])
            self.assertEqual(history.read_bytes(), original)
            annotations.unlink()
            annotations.symlink_to(fallback)
            self.assertEqual(store.detail(THREAD)["human_summary"], "Fallback")
            rec = store.propose(
                "Review", "Technical prompt", str(base), "gpt-test", "high", "read-only",
                "", [], None, "Gemini", "Review the report", "Original conversation",
            )
            fallback.write_text(json.dumps({rec["dispatch_id"]: {"human_summary": "Do not override"}}))
            card, = store.list_state()["pending_dispatches"]
            self.assertEqual(card["human_summary"], "Review the report")
            self.assertEqual(card["source_conversation"], "Original conversation")
            key = card["session_key"]
            proposal = store.detail(key)
            self.assertEqual(proposal["rounds"][0]["prompt"], "Technical prompt")
            self.assertEqual(proposal["rounds"][0]["human_summary"], card["human_summary"])
            self.assertEqual(proposal["source_conversation"], card["source_conversation"])
            summary = next(s for p in store.list_state()["projects"] for s in p["sessions"] if s["session_key"] == key)
            self.assertEqual(summary["latest_activity"], "等待你审批")
            self.assertEqual(store.record(rec["dispatch_id"])["human_summary"], card["human_summary"])
            updated = time.time()
            events = store.log_dir / "codex-reply-running.events.jsonl"
            write_lines(events, [
                dict(type="item.completed", item=dict(id="note", type="agent_message", text="Checking\ninput files")),
            ])
            store.write_record(dict(rec, status="running", pid=123, started_at=iso(updated - 5), events_file=str(events)))
            with patch.object(store_module.time, "time", return_value=updated):
                running = next(s for p in store.list_state()["projects"] for s in p["sessions"] if s["session_key"] == key)
            self.assertEqual(running["latest_activity"], "Checking input files")
            self.assertAlmostEqual(running["elapsed_seconds"], 5, places=5)
            self.assertEqual(running["latest_dispatch_id"], rec["dispatch_id"])
            self.assertEqual(running["latest_pid"], 123)
            with patch.object(store_module.time, "time", return_value=updated + 2):
                running = next(s for p in store.list_state()["projects"] for s in p["sessions"] if s["session_key"] == key)
            self.assertAlmostEqual(running["elapsed_seconds"], 7, places=5)

    def test_real_bridge_history_and_session_allowlist(self):
        root = Path.home() / ".codex"
        logs = root / "gemini-bridge-logs"
        try:
            if not logs.is_dir():
                self.skipTest("Local Gemini bridge history is unavailable")
            list(logs.iterdir())
        except PermissionError:
            self.skipTest("Local Gemini bridge history is unreadable inside sandbox")
        store = Store(log_dir=logs, sessions_dir=root / "sessions")
        allowed, expected = set(), {}
        for path in logs.glob("codex-reply-*.events.jsonl"):
            if not path.stat().st_size or path.is_symlink():
                continue
            counts = defaultdict(set)
            usage = None
            with path.open("rb") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("type") == "thread.started":
                        allowed.add(row["thread_id"])
                    if row.get("type") == "item.completed":
                        item = row["item"]
                        counts[item["type"]].add(item["id"])
                    if row.get("type") == "turn.completed":
                        usage = row.get("usage")
            if usage:
                expected[path.name] = counts, usage
        opened = set()

        def audit(path):
            self.assertIn(path.name[-42:-6], allowed)
            opened.add(path)
            return original(path)

        original = store_module.objects
        with patch.object(store_module, "objects", side_effect=audit):
            idx = store.index()
        self.assertGreater(len(opened), 0)
        self.assertGreater(len(expected), 0)
        actual = {Path(r["events_file"]).name: r for r in idx["records"].values() if r.get("events_file")}
        self.assertTrue(idx["threads"] <= allowed)
        for name, (counts, usage) in expected.items():
            row = actual[name]
            self.assertEqual(row["command_count"], len(counts["command_execution"]))
            self.assertEqual(row["web_search_count"], len(counts["web_search"]))
            self.assertEqual(row["project_name"], Path(row["work_dir"]).name)
            self.assertTrue(row["model"] and row["prompt"] and row["effort"] and row["sandbox"])
            self.assertTrue(row["final_reply"] and row["output_file"])
            self.assertGreater(len(Path(row["output_file"]).read_bytes()), 0)
        for summary, rounds in idx["sessions"].values():
            raw_by_round = [
                expected[Path(r["events_file"]).name][1]
                for r in rounds
                if r.get("events_file") and Path(r["events_file"]).name in expected
            ]
            if not raw_by_round:
                continue
            prev_in = 0
            for r in rounds:
                if not r.get("events_file") or Path(r["events_file"]).name not in expected:
                    continue
                raw_in = expected[Path(r["events_file"]).name][1]["input_tokens"]
                expected_delta = raw_in - prev_in if prev_in and raw_in > prev_in else raw_in
                self.assertEqual(r["usage"]["input_tokens"], expected_delta)
                prev_in = raw_in
            self.assertEqual(summary["usage"]["input_tokens"], raw_by_round[-1]["input_tokens"])
        self.assertTrue(any(r["web_search_count"] for r in actual.values()))

    def test_isolated_rollout_partial_events_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = Store(base / "logs", base / "sessions")
            folder = store.sessions_dir / "2026/12/03"
            meta = dict(
                type="turn_context",
                payload=dict(
                    cwd="/project/demo", effort="high", model="fixture", sandbox_policy={"type": "read-only"}
                ),
            )

            def user(text):
                return dict(
                    type="response_item",
                    payload=dict(role="user", content=[dict(type="input_text", text=text)]),
                )

            def assistant(text):
                return dict(
                    type="response_item",
                    payload=dict(role="assistant", content=[dict(type="output_text", text=text)]),
                )

            write_lines(
                folder / f"rollout-first-{THREAD}.jsonl",
                [
                    meta,
                    user("<environment_context>secret setup</environment_context>"),
                    user("round one"),
                    assistant("reply one"),
                    user("nearby personal turn"),
                    assistant("unrelated personal reply"),
                    user("round two"),
                    assistant("reply two"),
                ],
            )
            foreign = folder / f"rollout-other-{FOREIGN}.jsonl"
            write_lines(foreign, [user("private other conversation")])
            history = store.log_dir / "codex-reply-20261203-010001.events.jsonl"
            write_lines(
                history,
                [
                    dict(type="thread.started", thread_id=THREAD),
                    dict(type="item.completed", item=dict(type="agent_message", id="m1", text="reply one")),
                    {"type": "turn.completed"},
                ],
            )
            second = store.log_dir / "codex-reply-20261203-020001.events.jsonl"
            write_lines(
                second,
                [
                    dict(type="thread.started", thread_id=THREAD),
                    dict(type="item.completed", item=dict(type="agent_message", id="m2", text="reply two")),
                ],
            )
            with second.open("ab") as f:
                f.write(b'{"type":"turn.fa')
            (store.log_dir / "codex-reply-empty.events.jsonl").touch()
            (store.log_dir / "codex-reply-link.events.jsonl").symlink_to(foreign)
            write_lines(
                store.log_dir / "other.events.jsonl", [dict(type="thread.started", thread_id=FOREIGN)]
            )
            with patch.object(store_module, "parse_events", wraps=parse_events) as parse:
                idx = store.index()
                self.assertEqual(idx["threads"], {THREAD})
                self.assertEqual(len(idx["records"]), 2)
                detail = store.detail(THREAD)
                self.assertEqual(
                    [(r["round_number"], r["prompt"]) for r in detail["rounds"]],
                    [(1, "round one"), (2, "round two")],
                )
                self.assertNotIn("nearby personal turn", json.dumps(detail))
                fingerprint = store.fingerprint()
                self.assertEqual(parse.call_count, 2)
                with second.open("ab") as f:
                    f.write(b'iled","error":{"message":"failed turn"}}\n')
                self.assertNotEqual(fingerprint["fingerprint"], store.fingerprint()["fingerprint"])
                self.assertEqual(parse.call_count, 2)  # Polling never replays JSONL.
                self.assertEqual(store.detail(THREAD)["rounds"][1]["status"], "failed")
                self.assertEqual(parse.call_count, 3)
            self.assertNotIn("private other conversation", json.dumps(detail))
            self.assertFalse(store.dispatches.exists())
            self.assertFalse(store.data_dir.exists())

    def test_personal_turn_in_a_resumed_bridge_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "logs", Path(tmp) / "sessions")
            transcript = []
            for prompt, reply in [
                ("private personal turn", "personal answer"),
                ("actual bridge prompt", "bridge answer"),
            ]:
                for role, text in (("user", prompt), ("assistant", reply)):
                    transcript.append(
                        dict(type="response_item", payload=dict(role=role, content=[dict(text=text)]))
                    )
            write_lines(store.sessions_dir / f"rollout-imported-{THREAD}.jsonl", transcript)
            write_lines(
                store.log_dir / "codex-reply-imported.events.jsonl",
                [
                    dict(type="thread.started", thread_id=THREAD),
                    dict(
                        type="item.completed",
                        item=dict(type="agent_message", id="message", text="bridge answer"),
                    ),
                    dict(type="turn.completed"),
                ],
            )
            detail = store.detail(THREAD)
            self.assertEqual(detail["rounds"][0]["prompt"], "actual bridge prompt")
            self.assertNotIn("personal", json.dumps(detail))
            # Ambiguous identical replies (personal + bridge both answering "ok") must not guess.
            ambiguous = Path(tmp) / "ambig"
            store2 = Store(ambiguous / "logs", ambiguous / "sessions")
            transcript2 = []
            for prompt, reply in [("secret personal", "ok"), ("bridge task", "ok")]:
                for role, text in (("user", prompt), ("assistant", reply)):
                    transcript2.append(
                        dict(type="response_item", payload=dict(role=role, content=[dict(text=text)]))
                    )
            write_lines(store2.sessions_dir / f"rollout-ambig-{THREAD}.jsonl", transcript2)
            write_lines(
                store2.log_dir / "codex-reply-ambig.events.jsonl",
                [
                    dict(type="thread.started", thread_id=THREAD),
                    dict(type="item.completed", item=dict(type="agent_message", id="m", text="ok")),
                    dict(type="turn.completed"),
                ],
            )
            detail2 = store2.detail(THREAD)
            self.assertEqual(detail2["rounds"][0]["prompt"], "")
            self.assertNotIn("secret personal", json.dumps(detail2))

    def test_input_validation_and_bounded_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = Store(base / "logs", base / "sessions")
            for options in [
                ("bad model", "low", "read-only"),
                ("", "low", "read-only"),
                ("--help", "low", "read-only"),
                ("m", "bogus", "read-only"),
                ("m", "high", "danger-full-access"),
                ("m", "high", "read-only", "yes"),
            ]:
                with self.assertRaises(ValueError):
                    validate_options(*options)
            props = dict(
                objective="task",
                prompt="work",
                work_dir=tmp,
                model="m",
                effort="high",
                sandbox="read-only",
                context_summary="",
                context_files=[],
                resume_session_id=None,
                gemini_model="G",
            )
            for bad in [
                dict(prompt="  "),
                dict(work_dir=str(base / "missing")),
                dict(resume_session_id=FOREIGN),
            ]:
                with self.assertRaises(ValueError):
                    store.propose(**(props | bad))
            with self.assertRaises(ValueError):
                store.record("../escape")
            rows = [dict(type="thread.started", thread_id=THREAD)]
            for i in range(140):
                rows.append(
                    dict(
                        type="item.completed",
                        item=dict(
                            id=str(i),
                            type="command_execution",
                            command="m",
                            aggregated_output="界" * 9000,
                            exit_code=0,
                        ),
                    )
                )
            rows.append(dict(type="item.completed", item=dict(type="agent_message", id="msg", text="big reply")))
            rows.append(dict(type="turn.completed", usage={}))
            ep = store.log_dir / "codex-reply-big.events.jsonl"
            write_lines(ep, rows)
            ep.with_name("codex-reply-big.md").write_text("界" * 90000)
            d = store.detail(THREAD)
            self.assertLess(wire_size(d), 500_000)
            r = d["rounds"][0]
            self.assertEqual(r["command_count"], 140)
            self.assertLess(len(r["steps"]), 140)
            self.assertLessEqual(len(r["final_reply"].encode()), REPLY_LIMIT)
            self.assertTrue(r["final_reply_truncated"])
            for step in r["steps"]:
                if step["kind"] == "command":
                    self.assertTrue(step["output_truncated"])
                    self.assertLessEqual(len(step["output"].encode()), OUTPUT_LIMIT)
            prompt = "多行\n" * 50000
            # Unknown original work_dir must be rejected for resume.
            with self.assertRaises(ValueError):
                store.propose(**(props | dict(prompt=prompt, resume_session_id=THREAD)))
            # Once the original work_dir is verified via matching rollout, same-dir resume succeeds.
            write_lines(
                store.sessions_dir / f"rollout-big-{THREAD}.jsonl",
                [
                    dict(
                        type="turn_context",
                        payload=dict(
                            cwd=str(Path(tmp).resolve()), effort="high", model="m", sandbox_policy={"type": "read-only"}
                        ),
                    ),
                    dict(type="response_item", payload=dict(role="user", content=[dict(text="initial")])),
                    dict(type="response_item", payload=dict(role="assistant", content=[dict(text="big reply")])),
                ],
            )
            store._index = None
            rec = store.propose(**(props | dict(prompt=prompt, resume_session_id=THREAD)))
            detail = store.detail(rec["dispatch_id"])
            self.assertLess(wire_size(detail), 500_000)
            pending = next(r for r in detail["rounds"] if r["dispatch_id"] == rec["dispatch_id"])
            self.assertLess(len(pending["prompt"]), len(prompt))
            self.assertEqual(Path(pending["prompt_file"]).read_text(), prompt)
            self.assertEqual(store.record(rec["dispatch_id"])["prompt"], prompt)

    def test_resumed_thread_cumulative_usage_is_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = Store(base / "logs", base / "sessions", base / "data")
            props = dict(
                objective="Resume usage test",
                work_dir=str(base),
                model="gpt-6.2-sol",
                effort="high",
                sandbox="read-only",
                context_summary="",
                context_files=[],
                gemini_model="Gemini",
            )

            def add_round(prompt, created_at, finished_at, usage=None, status="completed", resume=None):
                rec = store.propose(**(props | dict(prompt=prompt, resume_session_id=resume)))
                ep = store.log_dir / f"codex-reply-{rec['dispatch_id']}.events.jsonl"
                out = store.log_dir / f"codex-reply-{rec['dispatch_id']}.md"
                out.write_text("ok")
                ev = [dict(type="thread.started", thread_id=THREAD)]
                if usage is not None:
                    ev.append(dict(type="turn.completed", usage=usage))
                elif status == "failed":
                    ev.append(dict(type="turn.failed", error="boom"))
                write_lines(ep, ev)
                saved = store.record(rec["dispatch_id"])
                saved.update(
                    created_at=created_at,
                    updated_at=finished_at,
                    finished_at=finished_at,
                    status=status,
                    thread_id=THREAD,
                    events_file=str(ep),
                    output_file=str(out),
                )
                store.write_record(saved)
                return rec["dispatch_id"]

            r1 = add_round(
                "round 1",
                "2026-12-03T10:00:00Z",
                "2026-12-03T10:05:00Z",
                usage=dict(input_tokens=1000, cached_input_tokens=800, output_tokens=50, reasoning_output_tokens=10),
            )
            r2_fail = add_round(
                "round 2 failed",
                "2026-12-03T11:00:00Z",
                "2026-12-03T11:01:00Z",
                usage=None,
                status="failed",
                resume=THREAD,
            )
            r3 = add_round(
                "round 3 resumed",
                "2026-12-04T15:00:00Z",
                "2026-12-04T15:05:00Z",
                usage=dict(input_tokens=2500, cached_input_tokens=2000, output_tokens=130, reasoning_output_tokens=30),
                resume=THREAD,
            )
            r4_reset = add_round(
                "round 4 non-monotonic",
                "2026-12-04T16:00:00Z",
                "2026-12-04T16:05:00Z",
                usage=dict(input_tokens=400, cached_input_tokens=300, output_tokens=20, reasoning_output_tokens=5),
                resume=THREAD,
            )

            idx = store.index()
            recs = idx["records"]
            self.assertEqual(recs[r1]["usage"]["input_tokens"], 1000)
            self.assertIsNone(recs[r2_fail]["usage"])
            self.assertEqual(recs[r3]["usage"]["input_tokens"], 1500)
            self.assertEqual(recs[r3]["usage"]["cached_input_tokens"], 1200)
            self.assertEqual(recs[r3]["usage"]["output_tokens"], 80)
            self.assertEqual(recs[r3]["usage"]["reasoning_output_tokens"], 20)
            self.assertAlmostEqual(recs[r3]["usage"]["cache_hit_rate"], 80.0)
            # Non-monotonic counter falls back to raw values without going negative.
            self.assertEqual(recs[r4_reset]["usage"]["input_tokens"], 400)
            self.assertEqual(recs[r4_reset]["usage"]["cached_input_tokens"], 300)

            (summary, _) = next(iter(idx["sessions"].values()))
            self.assertEqual(summary["usage"]["input_tokens"], 2900)
            self.assertEqual(summary["usage"]["cached_input_tokens"], 2300)
            self.assertEqual(summary["usage"]["output_tokens"], 150)
            self.assertEqual(summary["usage"]["reasoning_output_tokens"], 35)

            # Time-window summary only counts rounds inside the active window using deltas.
            window_end = store_module.seconds("2026-12-04T18:00:00Z")
            quota = dict(
                available=True,
                primary=dict(
                    label="5小时窗口",
                    window_minutes=300,
                    resets_at=window_end,
                    used_percent=10.0,
                    remaining_percent=90.0,
                    reset_expired=False,
                ),
            )
            usage_summary = store_module.build_usage_summary(recs, quota, window_end - 60)
            self.assertEqual(usage_summary["all_time"]["input_tokens"], 2900)
            self.assertEqual(usage_summary["current_window"]["input_tokens"], 1900)
            self.assertEqual(usage_summary["current_window"]["cached_input_tokens"], 1500)
            self.assertEqual(usage_summary["current_window"]["output_tokens"], 100)

            # Rebuilding index must not mutate cached events in place.
            store._index = None
            idx_again = store.index()
            self.assertEqual(idx_again["records"][r3]["usage"]["input_tokens"], 1500)


class WireTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        codex = self.base / "mock codex"
        codex.write_text("#!" + sys.executable + "\n" + MOCK)
        codex.chmod(0o700)
        self.store = Store(self.base / "logs", self.base / "sessions", self.base / "plugin data")
        self.env = dict(
            CODEX_MONITOR_LOG_DIR=str(self.store.log_dir),
            CODEX_MONITOR_SESSIONS_DIR=str(self.store.sessions_dir),
            CODEX_MONITOR_CODEX_BIN=str(codex),
            PYTHONDONTWRITEBYTECODE="1",
            TMPDIR=str(self.base),
        )
        self.prompt = dict(
            objective="Verify the fixture", prompt="literal $HOME\n多行 ' \" text", work_dir=str(self.base)
        )

    @asynccontextmanager
    async def connect(self, equals=False, extra=None):
        data = str(self.store.data_dir)
        args = ["--data-dir=" + data] if equals else ["--data-dir", data]
        params = StdioServerParameters(
            command="bash", args=[str(ROOT / "bin/codex-monitor-server"), *args], env=self.env | (extra or {})
        )
        with (self.base / "mcp.stderr").open("a") as log:
            async with stdio_client(params, errlog=log) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    yield client

    async def call(self, client, name, args=None):
        res = await client.call_tool(name, args or {})
        self.assertFalse(res.isError, res.content)
        self.assertTrue(res.content[0].text)
        self.assertIsInstance(res.structuredContent, dict)
        return res.structuredContent

    async def waiter(self, ident, timeout="6"):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(WAITER),
            ident,
            "--timeout",
            timeout,
            "--poll",
            ".02",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=os.environ | self.env,
        )
        out, err = await asyncio.wait_for(child.communicate(), float(timeout) + 3)
        self.assertEqual(err, b"")
        return child.returncode, json.loads(out)

    async def wait_file(self, name):
        for _ in range(300):
            path = self.base / name
            if path.is_file() and path.stat().st_size:
                return path
            await asyncio.sleep(0.02)
        self.fail("Mock did not create " + name)

    async def test_resource_tools_and_persistence(self):
        html = self.base / "custom.html"
        html.write_bytes((ROOT / "ui/app.html").read_bytes())
        async with self.connect(equals=True, extra=dict(CODEX_MONITOR_HTML=str(html))) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            visible = {
                "open_codex_monitor",
                "propose_codex_dispatch",
                "get_codex_dispatch_result",
                "list_codex_dispatches",
                "recommend_dispatch_route",
                "offer_dispatch_prompt",
            }
            hidden = {
                "app_" + k
                for k in (
                    "get_fingerprint",
                    "list_state",
                    "get_session",
                    "approve_dispatch",
                    "reject_dispatch",
                    "cancel_dispatch",
                    "get_preferences",
                    "save_preferences",
                    "get_quota",
                    "refresh_quota",
                    "check_update",
                    "install_update",
                )
            }
            self.assertEqual(set(tools), visible | hidden)
            for name in hidden:
                self.assertEqual(tools[name].meta, {"ui": {"visibility": ["app"]}})
            for name in visible:
                self.assertNotIn("visibility", (tools[name].meta or {}).get("ui", {}))
            op = tools["open_codex_monitor"]
            self.assertEqual(op.meta["ui"]["resourceUri"], URI)
            self.assertEqual(
                op.meta["com.google.antigravity/ui"]["entrypoints"],
                [dict(type=t, title="Codex Monitor") for t in ("aux_pane", "global")],
            )
            prop = tools["propose_codex_dispatch"]
            self.assertEqual(prop.meta, {"ui": {"resourceUri": INLINE_URI}})
            offer = tools["offer_dispatch_prompt"]
            self.assertEqual(offer.meta, {"ui": {"resourceUri": "ui://codex-monitor/offer.html"}})
            resources = {str(r.uri): r for r in (await client.list_resources()).resources}
            self.assertEqual(set(resources), {URI, INLINE_URI, "ui://codex-monitor/offer.html"})
            resource = resources[URI]
            self.assertEqual(resource.meta, {"ui": {"prefersBorder": False}})
            self.assertEqual(resource.mimeType, "text/html;profile=mcp-app")
            (item,) = (await client.read_resource(URI)).contents
            self.assertEqual(item.mimeType, resource.mimeType)
            self.assertEqual(item.text, html.read_text())
            (inline_item,) = (await client.read_resource(INLINE_URI)).contents
            self.assertEqual(inline_item.mimeType, resource.mimeType)
            self.assertIn('data-boot-surface="inline"', inline_item.text)
            html.write_text("<html>updated</html>")
            self.assertEqual((await client.read_resource(URI)).contents[0].text, html.read_text())
            self.assertEqual(
                (await client.read_resource(INLINE_URI)).contents[0].text,
                '<html data-boot-surface="inline">updated</html>',
            )
            state = await self.call(client, "open_codex_monitor")
            self.assertIsNone(state["selected_session_key"])
            self.assertEqual(state["list_state"]["projects"], [])
            empty_quota = await self.call(client, "app_get_quota")
            self.assertEqual(state["list_state"]["quota"], empty_quota)
            self.assertEqual(empty_quota["source"], "unavailable")
            live_quota = await self.call(client, "app_refresh_quota")
            self.assertEqual(live_quota["primary"]["remaining_percent"], 86.8)
            self.assertEqual(await self.call(client, "app_get_quota"), live_quota)
            proposal = await self.call(client, "propose_codex_dispatch", self.prompt | {
                "human_summary": "Check that the sample works",
                "source_conversation": "Fixture checks",
            })
            self.assertEqual(proposal["surface"], "inline_approval")
            self.assertEqual(proposal["selected_dispatch_id"], proposal["dispatch_id"])
            self.assertEqual(proposal["selected_session_key"], proposal["session_key"])
            opened = await self.call(client, "open_codex_monitor", {"dispatch_id": proposal["dispatch_id"]})
            pending, = opened["list_state"]["pending_dispatches"]
            self.assertEqual(pending["human_summary"], "Check that the sample works")
            self.assertEqual(pending["source_conversation"], "Fixture checks")
            prefs = await self.call(client, "app_get_preferences")
            self.assertEqual(prefs, dict(auto_follow=True, theme_override="system"))
            await self.call(client, "app_save_preferences", {"auto_follow": False})
            self.assertTrue(
                (await client.call_tool("app_save_preferences", {"theme_override": "invalid"})).isError
            )
        async with self.connect() as client:
            self.assertEqual(
                await self.call(client, "app_save_preferences", {"theme_override": "dark"}),
                dict(auto_follow=False, theme_override="dark"),
            )
            self.assertEqual(
                json.loads((self.store.data_dir / "preferences.json").read_text()),
                dict(auto_follow=False, theme_override="dark"),
            )

    async def test_approval_race_stream_waiter_and_resume(self):
        async with self.connect() as a, self.connect() as b:
            self.assertTrue(
                (
                    await a.call_tool(
                        "propose_codex_dispatch", self.prompt | {"sandbox": "danger-full-access"}
                    )
                ).isError
            )
            proposal = await self.call(a, "propose_codex_dispatch", self.prompt)
            ident = proposal["dispatch_id"]
            args = {"dispatch_id": ident}
            self.assertEqual(proposal["status"], "pending_approval")
            self.assertFalse((self.base / "invocations").exists())
            self.assertEqual(
                (self.store.dispatches / (ident + ".prompt.md")).read_text(), self.prompt["prompt"]
            )
            self.assertEqual((await self.waiter(ident, "0"))[0], 124)
            self.assertEqual((await self.waiter("unknown", "0"))[0], 2)
            view = await self.call(a, "open_codex_monitor", args)
            self.assertEqual(view["selected_session_key"], proposal["session_key"])
            self.assertEqual(view["selected_dispatch_id"], ident)
            self.assertNotIn("rounds", view["list_state"]["projects"][0]["sessions"][0])
            self.assertEqual(view["list_state"]["pending_dispatches"][0]["dispatch_id"], ident)
            self.assertTrue(
                (await b.call_tool("app_approve_dispatch", args | {"sandbox": "danger-full-access"})).isError
            )
            override = args | dict(model="gpt-test", effort="xhigh", sandbox="workspace-write")
            replies = await asyncio.gather(
                a.call_tool("app_approve_dispatch", override), b.call_tool("app_approve_dispatch", override)
            )
            self.assertCountEqual([r.isError for r in replies], [False, True])
            running = next(r.structuredContent for r in replies if not r.isError)
            self.assertEqual(running["status"], "running")
            for field in ("pid", "started_at", "approved_at", "events_file", "output_file", "stderr_file"):
                self.assertTrue(running[field])
            invocations = await self.wait_file("invocations")
            (invocation,) = [json.loads(line) for line in invocations.read_text().splitlines()]
            self.assertEqual(invocation["prompt"], self.prompt["prompt"])
            self.assertEqual(
                invocation["args"],
                [
                    "exec",
                    "--ignore-user-config",
                    "--skip-git-repo-check",
                    "--json",
                    "-m",
                    "gpt-test",
                    "-c",
                    'model_reasoning_effort="xhigh"',
                    "-s",
                    "workspace-write",
                    "-C",
                    str(self.base),
                    "-o",
                    running["output_file"],
                    "-",
                ],
            )
            (round_,) = (await self.call(b, "app_get_session", {"session_key": proposal["session_key"]}))[
                "rounds"
            ]
            self.assertEqual(round_["steps"][-1]["status"], "in_progress")
            self.assertEqual(round_["thread_id"], THREAD)
            waiting = asyncio.create_task(self.waiter(ident))
            (self.base / "release").touch()
            code, done = await waiting
            self.assertEqual(
                (code, done["status"], done["exit_code"], done["thread_id"]), (0, "completed", 0, THREAD)
            )
            data = await self.call(a, "get_codex_dispatch_result", args)
            self.assertEqual(
                [data[n] for n in ("command_count", "web_search_count", "file_change_count")], [1, 1, 1]
            )
            self.assertEqual(data["usage"]["cache_hit_rate"], 20)
            self.assertEqual(data["final_reply"], "verified mock reply")
            self.assertEqual(Path(data["output_file"]).read_text(), data["final_reply"])
            listed = await self.call(b, "list_codex_dispatches", {"limit": 1})
            self.assertEqual(listed["dispatches"][0]["dispatch_id"], ident)
            new = await self.call(
                a,
                "propose_codex_dispatch",
                self.prompt | dict(resume_session_id=THREAD, prompt="continue", fast_mode=True),
            )
            self.assertEqual(new["session_key"], proposal["session_key"])
            resumed = await self.call(a, "app_approve_dispatch", {"dispatch_id": new["dispatch_id"]})
            self.assertTrue(resumed["fast_mode"])
            self.assertEqual((await self.waiter(new["dispatch_id"]))[1]["status"], "completed")
            args = json.loads(invocations.read_text().splitlines()[-1])["args"]
            self.assertEqual(
                args,
                [
                    "exec",
                    "resume",
                    "--ignore-user-config",
                    "--skip-git-repo-check",
                    "--json",
                    "-m",
                    "gpt-6-astra",
                    "-c",
                    'model_reasoning_effort="high"',
                    "-c",
                    'service_tier="priority"',
                    "-c",
                    'sandbox_mode="read-only"',
                    "-o",
                    resumed["output_file"],
                    THREAD,
                    "-",
                ],
            )
            rounds = (await self.call(b, "app_get_session", {"session_key": THREAD}))["rounds"]
            self.assertEqual([r["round_number"] for r in rounds], [1, 2])
            self.assertEqual([r["fast_mode"] for r in rounds], [False, True])
            self.assertEqual([r["prompt"] for r in rounds], [self.prompt["prompt"], "continue"])

    async def test_reject_failure_and_group_cancel(self):
        async with self.connect() as a, self.connect() as b:

            async def propose(prompt):
                r = await self.call(a, "propose_codex_dispatch", self.prompt | {"prompt": prompt})
                return dict(dispatch_id=r["dispatch_id"])

            args = await propose("reject")
            rejected = await self.call(b, "app_reject_dispatch", args | {"reason": "Needs revision"})
            self.assertEqual(rejected["status"], "rejected")
            self.assertEqual((await self.waiter(args["dispatch_id"]))[1]["reject_reason"], "Needs revision")
            self.assertTrue((await a.call_tool("app_approve_dispatch", args)).isError)
            self.assertFalse((self.base / "invocations").exists())
            args = await propose("fail")
            await self.call(a, "app_approve_dispatch", args)
            rc, failed = await self.waiter(args["dispatch_id"])
            self.assertEqual((rc, failed["status"], failed["exit_code"]), (0, "failed", 7))
            self.assertIn("stderr failure detail", failed["error_message"])
            args = await propose("resist termination")
            run = await self.call(a, "app_approve_dispatch", args)
            child = int((await self.wait_file("child-pid")).read_text())
            cancel = await self.call(b, "app_cancel_dispatch", args)
            self.assertEqual(cancel["status"], "cancelled")
            self.assertEqual((await self.waiter(args["dispatch_id"]))[1]["status"], "cancelled")
            for _ in range(80):
                if not alive(dict(pid=child)) and not alive(dict(pid=run["pid"])):
                    break
                await asyncio.sleep(0.025)
            self.assertFalse(alive(dict(pid=child)))
            self.assertFalse(alive(dict(pid=run["pid"])))

    async def test_restart_reconciliation(self):
        async with self.connect() as client:
            for ident, complete in (("dead-success", True), ("dead-partial", False)):
                proposal = await self.call(
                    client, "propose_codex_dispatch", self.prompt | dict(objective=ident)
                )
                ep = self.store.log_dir / ("codex-reply-" + ident + ".events.jsonl")
                rows = [dict(type="thread.started", thread_id=THREAD)]
                if complete:
                    rows.append(dict(type="turn.completed", usage={}))
                write_lines(ep, rows)
                with self.store.transaction():
                    rec = self.store.record(proposal["dispatch_id"])
                    rec.update(status="running", pid=2**30, events_file=str(ep))
                    self.store.write_record(rec)
        async with self.connect() as client:
            state = await self.call(client, "app_list_state")
            self.assertEqual(state["running_count"], 0)
            for r in self.store.index()["records"].values():
                self.assertEqual(r["status"], "completed" if r["objective"] == "dead-success" else "failed")
                self.assertEqual(r["thread_id"], THREAD)
                self.assertTrue(r["finished_at"])
                if r["status"] == "failed":
                    self.assertIn("restart", r["error_message"])

    async def test_running_child_survives_server_restart(self):
        async with self.connect() as client:
            proposal = await self.call(client, "propose_codex_dispatch", self.prompt)
            args = {"dispatch_id": proposal["dispatch_id"]}
            run = await self.call(client, "app_approve_dispatch", args)
            await self.wait_file("invocations")
        self.assertTrue(alive({"pid": run["pid"]}))
        async with self.connect() as replacement:
            current = await self.call(replacement, "get_codex_dispatch_result", args)
            self.assertEqual(current["status"], "running")
            (self.base / "release").touch()
            _, done = await self.waiter(args["dispatch_id"])
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["thread_id"], THREAD)
            self.assertIsNone(done["exit_code"])  # Only the original parent can obtain waitpid status.
            result = await self.call(replacement, "get_codex_dispatch_result", args)
            self.assertEqual(result["final_reply"], "verified mock reply")
            raw_res = await replacement.call_tool("get_codex_dispatch_result", args)
            self.assertIn("[WORKFLOW HINT:", raw_res.content[0].text)
            self.assertIn(f"thread_id={THREAD}", raw_res.content[0].text)

    async def test_cross_directory_resume_is_rejected(self):
        dir_a = (self.base / "project-a").resolve()
        dir_b = (self.base / "project-b").resolve()
        dir_a.mkdir()
        dir_b.mkdir()
        async with self.connect() as client:
            first = await self.call(
                client,
                "propose_codex_dispatch",
                self.prompt | dict(work_dir=str(dir_a)),
            )
            await self.call(client, "app_approve_dispatch", {"dispatch_id": first["dispatch_id"]})
            (dir_a / "release").touch()
            code, done = await self.waiter(first["dispatch_id"])
            self.assertEqual((code, done["status"], done["thread_id"]), (0, "completed", THREAD))
            # Cross-directory resume must be rejected at propose time.
            bad = await client.call_tool(
                "propose_codex_dispatch",
                self.prompt | dict(work_dir=str(dir_b), resume_session_id=THREAD, sandbox="workspace-write"),
            )
            self.assertTrue(bad.isError)
            err_text = bad.content[0].text
            self.assertIn(str(dir_a), err_text)
            self.assertIn("start a new thread", err_text)
            # Same-directory resume succeeds.
            ok = await self.call(
                client,
                "propose_codex_dispatch",
                self.prompt | dict(work_dir=str(dir_a), resume_session_id=THREAD),
            )
            self.assertEqual(ok["status"], "pending_approval")
            # Defense in depth: tampered pending record with mismatched work_dir is also blocked on approve.
            with self.store.transaction():
                rec = self.store.record(ok["dispatch_id"])
                rec["work_dir"] = str(dir_b)
                self.store.write_record(rec)
            blocked = await client.call_tool("app_approve_dispatch", {"dispatch_id": ok["dispatch_id"]})
            self.assertTrue(blocked.isError)
            self.assertIn(str(dir_a), blocked.content[0].text)
            # Unknown-origin historical thread must be rejected at both propose and approve gates.
            orphan_tid = "01234567-1234-7123-8123-0123456789cd"
            write_lines(
                self.store.log_dir / "codex-reply-orphan.events.jsonl",
                [dict(type="thread.started", thread_id=orphan_tid), dict(type="turn.completed")],
            )
            orphan_bad = await client.call_tool(
                "propose_codex_dispatch",
                self.prompt | dict(work_dir=str(dir_b), resume_session_id=orphan_tid),
            )
            self.assertTrue(orphan_bad.isError)
            self.assertIn("could not be verified", orphan_bad.content[0].text)
            # Even if a pending record manually references orphan_tid with dir_b, approve must NOT treat
            # that pending record as verified origin evidence.
            fake = await self.call(client, "propose_codex_dispatch", self.prompt | dict(work_dir=str(dir_b)))
            with self.store.transaction():
                rec = self.store.record(fake["dispatch_id"])
                rec["resume_session_id"] = orphan_tid
                self.store.write_record(rec)
            orphan_approve = await client.call_tool("app_approve_dispatch", {"dispatch_id": fake["dispatch_id"]})
            self.assertTrue(orphan_approve.isError)
            self.assertIn("could not be verified", orphan_approve.content[0].text)
            # Legacy completed resume record with dir_b must NOT count as original provenance either.
            with self.store.transaction():
                rec = self.store.record(fake["dispatch_id"])
                rec["status"] = "completed"
                rec["thread_id"] = orphan_tid
                self.store.write_record(rec)
            legacy_resume = await client.call_tool(
                "propose_codex_dispatch",
                self.prompt | dict(work_dir=str(dir_b), resume_session_id=orphan_tid),
            )
            self.assertTrue(legacy_resume.isError)
            self.assertIn("could not be verified", legacy_resume.content[0].text)

    async def test_waiter_runs_under_system_python_39(self):
        sys_py = Path("/usr/bin/python3")
        if not sys_py.is_file():
            self.skipTest("/usr/bin/python3 unavailable")
        # Verify Python 3.9 compatibility of arbitrary fractional precision ISO Z parsing and waiter execution.
        check = await asyncio.create_subprocess_exec(
            str(sys_py),
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from server import events, quota, runner, store; "
            "samples = ['2026-12-05T12:00:00Z', '2026-12-05T12:00:00.5Z', '2026-12-05T12:00:00.12Z', "
            "'2026-12-05T12:00:00.1234Z', '2026-12-05T12:00:00.12345Z', '2026-12-05T12:00:00.123456789Z']; "
            "assert all(store.seconds(s) > 0 for s in samples); "
            "assert all(quota._timestamp(s) is not None for s in samples)",
            str(ROOT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(check.communicate(), 5)
        self.assertEqual(check.returncode, 0, err.decode("utf-8", "replace"))

        async with self.connect() as client:
            proposal = await self.call(client, "propose_codex_dispatch", self.prompt)
            ident = proposal["dispatch_id"]
            proc = await asyncio.create_subprocess_exec(
                str(sys_py),
                str(WAITER),
                ident,
                "--timeout",
                "0",
                "--poll",
                ".02",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=os.environ | self.env,
            )
            out, err = await asyncio.wait_for(proc.communicate(), 5)
            self.assertEqual(err, b"")
            self.assertEqual(proc.returncode, 124)
            self.assertEqual(json.loads(out)["status"], "pending_approval")
            # Pending approval does not burn the execution timeout by default.
            pending_wait = await asyncio.create_subprocess_exec(
                str(sys_py),
                str(WAITER),
                ident,
                "--timeout",
                "0.08",
                "--poll",
                ".02",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=os.environ | self.env,
            )
            await asyncio.sleep(0.16)
            await self.call(client, "app_reject_dispatch", {"dispatch_id": ident, "reason": "ok"})
            out2, err2 = await asyncio.wait_for(pending_wait.communicate(), 5)
            self.assertEqual(err2, b"")
            self.assertEqual(pending_wait.returncode, 0)
            self.assertEqual(json.loads(out2)["status"], "rejected")


class BundleTests(unittest.TestCase):
    def test_sdk_host_pane_and_global(self):
        for mode in (
            "pane",
            "global",
            "global-thread",
            "inline",
            "inline-safety",
            "pane-cross-session",
            "pane-unbound",
            "claude-inline",
            "claude-global",
            "claude-cli-inline",
            "claude-cli-global",
            "gemini-inline",
            "gemini-global",
            "human-review",
        ):
            with self.subTest(mode=mode):
                proc = subprocess.run(
                    ["node", str(ROOT / "tests/ui_host.mjs"), mode],
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
                self.assertEqual(proc.stderr, "")

    def test_self_contained_module(self):
        html = (ROOT / "ui/app.html").read_text()
        self.assertLess(len(html.encode()), 1024 * 1024)
        self.assertIn('<script type="module">', html)
        self.assertNotRegex(html.lower(), r"<script\s+[^>]*src\s*=|<link\s+[^>]*rel\s*=\s*[\"']stylesheet")
        self.assertNotIn("/*__INLINE_", html)
        self.assertIn("app_approve_dispatch", html)
        self.assertIn("com.google.antigravity/toggle-aux-pane", html)


class ReauditGuardTests(unittest.TestCase):
    def setUp(self):
        self._state_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._state_tmp.cleanup)
        self._conv_seq = 0

    def _run_hook(self, payload, *, python_bin=None, state_dir=None, auto_conv_id=True):
        exe = str(python_bin or sys.executable)
        effective = dict(payload)
        if auto_conv_id and "conversationId" not in effective:
            self._conv_seq += 1
            effective["conversationId"] = f"auto-conv-{self._conv_seq}"
        env = {k: v for k, v in os.environ.items() if k != "CODEX_MONITOR_CHILD"} | {
            "CODEX_MONITOR_HOOK_STATE_DIR": str(state_dir or self._state_tmp.name)
        }
        proc = subprocess.run(
            [exe, str(ROOT / "bin/reaudit_stop_hook.py")],
            input=json.dumps(effective),
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def _write_transcript(self, rows, *, full_rows=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        logs_dir = Path(tmp.name) / ".system_generated" / "logs"
        path = logs_dir / "transcript.jsonl"
        write_lines(path, rows)
        if full_rows is not None:
            write_lines(logs_dir / "transcript_full.jsonl", full_rows)
        return path

    @staticmethod
    def _done(step_index, content="OK", **extra):
        row = {"step_index": step_index, "type": "GENERIC", "status": "DONE", "content": content}
        row.update(extra)
        return row

    @staticmethod
    def _completed_result_content(dispatch_id="d1", thread_id=THREAD):
        header = json.dumps({"dispatch_id": dispatch_id, "status": "completed", "thread_id": thread_id})
        return f"Created At: 2026-12-05T08:00:00-05:00\n{header}\n\nAudit findings..."

    def test_plugin_rule_and_hooks_manifest_valid(self):
        hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("codex-reaudit-guard", hooks)
        stop_handlers = hooks["codex-reaudit-guard"]["Stop"]
        self.assertTrue(any("reaudit_stop_hook.py" in h.get("command", "") for h in stop_handlers))
        rule = (ROOT / "rules/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Post-Audit Closure", rule)
        self.assertIn("Ask First, Then Pop Card", rule)

    def test_stop_hook_catches_forgotten_reaudit_and_passes_clean_cases(self):
        base_steps = [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "让 Codex 审一下代码"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'},
                    }
                ],
            },
            self._done(2, self._completed_result_content()),
            {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "把问题都修掉吧"},
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/server/server.py"'}}],
            },
            self._done(5, "Made 1 replacement in /repo/server/server.py starting at line 10 (+4/-2 lines)."),
        ]
        # 1. Forgotten re-audit (even mentioning Codex in past tense) -> must trigger continue.
        for past_tense in (
            "已按 Codex 第一轮意见修完 server.py，单测全绿！",
            "Fixed the issues from the Codex audit.",
        ):
            t1 = self._write_transcript(base_steps + [{"step_index": 6, "type": "PLANNER_RESPONSE", "content": past_tense}])
            out1 = self._run_hook(
                {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t1)}
            )
            self.assertEqual(out1.get("decision"), "continue", past_tense)
            self.assertIn("server.py", out1.get("reason", ""))

        # System Python 3.9 compatibility smoke check on macOS.
        sys_py = Path("/usr/bin/python3")
        if sys_py.is_file():
            out_py39 = self._run_hook(
                {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t1)},
                python_bin=sys_py,
            )
            self.assertEqual(out_py39.get("decision"), "continue")

        # 2. Already asked Option B question (including natural Chinese phrasings) -> silent pass.
        for offer_text in (
            "已修完并跑绿测试。**是否挂单给 Codex 做二轮复审？** 你回一声「挂吧」我立刻弹审批卡。",
            "修完了，要不要再让 Codex 看一眼？",
        ):
            t2 = self._write_transcript(base_steps + [{"step_index": 6, "type": "PLANNER_RESPONSE", "content": offer_text}])
            self.assertEqual(
                self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t2)}),
                {},
                offer_text,
            )

        # 3. Anti-loop: continuationActive=True -> silent pass.
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": True, "transcriptPath": str(t1)}),
            {},
        )

        # 4. Background task still running, missing required fields, or non-normal termination -> silent pass.
        for bad_payload in (
            {"terminationReason": "NO_TOOL_CALL", "fullyIdle": False, "continuationActive": False, "transcriptPath": str(t1)},
            {"terminationReason": "USER_CANCELED", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t1)},
            {"fullyIdle": True, "continuationActive": False, "transcriptPath": str(t1)},
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": False, "transcriptPath": str(t1)},
        ):
            self.assertEqual(self._run_hook(bad_payload), {}, bad_payload)

        # 5. User opted out -> silent pass.
        self.assertEqual(
            self._run_hook(
                {
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                    "lastUserInput": "改完直接收工，这次不用找 Codex 复审",
                    "transcriptPath": str(t1),
                }
            ),
            {},
        )

        # 6. Only edited handoff/markdown doc -> silent pass.
        t_doc = self._write_transcript(
            base_steps[:4]
            + [
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/Users/x/AI_Workspace/_Handoffs/multi-agent.md"'}}]},
                self._done(5, "Made 1 replacement (+5/-1 lines)."),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "已更新交接文档。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_doc)}),
            {},
        )

        # 7. Already proposed follow-up dispatch after edit -> silent pass.
        t_proposed = self._write_transcript(
            base_steps
            + [
                {
                    "step_index": 6,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"propose_codex_dispatch"'}}],
                    "content": "已挂出审批卡。",
                },
                self._done(7, "Proposal abc is pending_approval"),
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_proposed)}),
            {},
        )

        # 8. Unrelated later turn with no edits -> silent pass.
        t_later = self._write_transcript(
            base_steps
            + [
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "已改完。"},
                {"step_index": 7, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "明天天气怎么样？"},
                {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "晴天。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_later)}),
            {},
        )

        # 9. Dots / AgentBridge anti-recursion sessions -> silent pass.
        for origin_msg in (
            "source: dots\nfix bug",
            "source: agentbridge\nfix bug",
            '{"source":"dots","task":"fix bug"}',
            'source: dots\nUser quoted "allow_codex_escalation: true" in prose but header omits it.',
        ):
            t_dots = self._write_transcript(
                [{"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": origin_msg}]
                + base_steps[1:]
                + [{"step_index": 6, "type": "PLANNER_RESPONSE", "content": "已修复。"}]
            )
            self.assertEqual(
                self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_dots)}),
                {},
                origin_msg,
            )

    def test_tier2_first_pass_audit_thresholds_and_brakes(self):
        big_module = "\n".join(f"line_{i} = {i}" for i in range(65))
        small_module = "\n".join(f"line_{i} = {i}" for i in range(15))
        ctx_lines = "\n".join(f"unchanged_{i} = {i}" for i in range(30))

        # 1. Single big file (>= 60 lines) with truncated compact transcript + full transcript fallback -> triggers Tier 2.
        compact_rows = [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "帮我加一个导出器模块"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "truncated_fields": ["tool_calls"],
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": '"/repo/server/exporter.py"', "Content": '"line_0 = 0\\nline_1 = 1...'}}
                ],
            },
            self._done(2, "Created file."),
            {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "已完成 exporter.py 并跑绿单测！"},
        ]
        full_rows = [
            compact_rows[0],
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": "/repo/server/exporter.py", "Content": big_module}}
                ],
            },
            compact_rows[2],
            compact_rows[3],
        ]
        compact_path = self._write_transcript(compact_rows, full_rows=full_rows)
        out_big = self._run_hook(
            {
                "conversationId": "conv-tier2-big",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "transcriptPath": str(compact_path),
            }
        )
        self.assertEqual(out_big.get("decision"), "continue")
        self.assertIn("First-Pass Audit Guard", out_big.get("reason", ""))
        self.assertIn("exporter.py", out_big.get("reason", ""))

        # P1 #2: Calling again with the SAME conversationId must be suppressed by persisted Tier-2 marker!
        self.assertEqual(
            self._run_hook(
                {
                    "conversationId": "conv-tier2-big",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                    "transcriptPath": str(compact_path),
                }
            ),
            {},
        )

        # Verify Tier 2 under macOS system Python 3.9 with a fresh conversationId.
        sys_py = Path("/usr/bin/python3")
        if sys_py.is_file():
            out_py39 = self._run_hook(
                {
                    "conversationId": "conv-tier2-py39",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                    "transcriptPath": str(compact_path),
                },
                python_bin=sys_py,
            )
            self.assertEqual(out_py39.get("decision"), "continue")

        # 2. Small single-file edit (< 60 lines) -> silent pass.
        t_small = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "微调一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/app.py", "Content": small_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "改完了。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_small)}),
            {},
        )

        # 3. 3 logic files with only 2 real changed lines each (padded with 30 unchanged context lines) -> 6 lines (< 25) -> silent pass.
        t_3_tiny = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "统一改一下字段名"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "args": {
                                "Path": f"/repo/mod_{idx}.py",
                                "Target": f"{ctx_lines}\nold_a = 1\nold_b = 2",
                                "Replacement": f"{ctx_lines}\nnew_a = 1\nnew_b = 2",
                            },
                        }
                        for idx in range(3)
                    ],
                },
                self._done(2, "OK"),
                self._done(3, "OK"),
                self._done(4, "OK"),
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "三处命名已同步改完。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_3_tiny)}),
            {},
        )

        # 4. 3 logic files with 10 changed lines each (30 lines >= 25) -> triggers Tier 2.
        ten_old = "\n".join(f"old_{i} = {i}" for i in range(10))
        ten_new = "\n".join(f"new_{i} = {i + 100}" for i in range(10))
        t_3_real = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "调整利润公式和校验"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": f"/repo/core_{idx}.py", "Target": ten_old, "Replacement": ten_new}}
                        for idx in range(3)
                    ],
                },
                self._done(2, "OK"),
                self._done(3, "OK"),
                self._done(4, "OK"),
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "核心模块全部改完，单测通过。"},
            ]
        )
        out_multi = self._run_hook(
            {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_3_real)}
        )
        self.assertEqual(out_multi.get("decision"), "continue")
        self.assertIn("3 file(s)", out_multi.get("reason", ""))

        # 5. Pure CSS edits (even >= 60 lines across 4 files) -> excluded -> silent pass.
        t_css = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "美化界面配色"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "write_file", "args": {"Path": f"/repo/ui/style_{idx}.css", "Content": big_module}}
                        for idx in range(4)
                    ],
                },
                self._done(2, "OK"),
                self._done(3, "OK"),
                self._done(4, "OK"),
                self._done(5, "OK"),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "样式调整完毕。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_css)}),
            {},
        )

        # 6. Closing text already asked for a Codex first-pass audit -> silent pass.
        t_asked = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "帮我写导出器"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exporter.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "写完并跑绿了。**要不要挂一张只读单让 Codex 做一轮首轮代码审计？**"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_asked)}),
            {},
        )

        # 7. Anti-nagging: earlier turn already offered first-pass audit (even if truncated in compact) -> silent pass.
        t_no_nag = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写第一个模块"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "truncated_fields": ["content"], "content": "写完了..."},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "接着写第二个模块吧"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/mod2.py", "Content": big_module}}]},
                self._done(4, "Created file."),
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "第二个模块写完了。"},
            ],
            full_rows=[
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "写完了，要不要让 Codex 做一轮首轮审计？"},
            ],
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_no_nag)}),
            {},
        )

        # 8. Earlier turn user opted out -> silent pass on later big turn.
        t_prior_optout = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "这次先别找 Codex，直接帮我写"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "好的。"},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "继续把导出器补齐"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exporter.py", "Content": big_module}}]},
                self._done(4, "Created file."),
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "导出器补齐完成。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_prior_optout)}),
            {},
        )

    def test_codex_audit_p1_and_p2_regressions(self):
        big_module = "\n".join(f"line_{i} = {i}" for i in range(65))

        # P1 #1: Unrelated prior "挂单列表已修复" must NOT suppress Tier 2; contentless final step must NOT reuse prior offer.
        t_unrelated = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "先修一下 UI"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "挂单列表已修复。"},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "现在写导出器"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exporter.py", "Content": big_module}}]},
                self._done(4, "Created file."),
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": ""},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_unrelated)}).get("decision"),
            "continue",
        )

        # P1 #3: "Please skip the audit" suppresses; "don't skip audit" does NOT suppress; Tier-1 opt-out persists across same change set.
        t_skip_art = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Write exporter. Please skip the audit."},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exporter.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_skip_art)}),
            {},
        )
        t_dont_skip = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Write exporter and don't skip audit."},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exporter.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_dont_skip)}).get("decision"),
            "continue",
        )
        t_t1_retain = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "审一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(2, self._completed_result_content()),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "已读完结果，要不要之后复审？"},
                {"step_index": 4, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "不用了"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "好的。"},
                {"step_index": 6, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "finish the same fix"},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(8, "Made 1 replacement (+3/-1 lines)."),
                {"step_index": 9, "type": "PLANNER_RESPONSE", "content": "Finished."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_t1_retain)}),
            {},
        )

        # P1 #4: Running poll / wrong MCP server must NOT arm Tier 1; eager tool name with completed status DOES arm Tier 1.
        running_hdr = json.dumps({"dispatch_id": "d1", "status": "running", "thread_id": THREAD})
        t_poll_only = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "查一下状态"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"'}}]},
                self._done(2, f"{running_hdr}\n"),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"other_server"', "ToolName": '"get_codex_dispatch_result"'}}]},
                self._done(4, self._completed_result_content()),
                {"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "顺手改一行"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(7, "Made 1 replacement (+1/-1 lines)."),
                {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "改完了。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_poll_only)}),
            {},
        )
        t_eager = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "读结果"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "mcp_codex-monitor_monitor_get_codex_dispatch_result", "args": {"dispatch_id": "d1"}}]},
                self._done(2, self._completed_result_content()),
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "改一下依赖"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/requirements.txt"'}}]},
                self._done(5, "Made 1 replacement (+1/-1 lines)."),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "依赖已更新。"},
            ]
        )
        out_eager = self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_eager)})
        self.assertEqual(out_eager.get("decision"), "continue")
        self.assertIn("requirements.txt", out_eager.get("reason", ""))

        # P1 #5: 18,000-line reorder edit completes well under 1s (Tier 1 skips diff; Tier 2 uses bounded O(N) fallback).
        huge_old = "\n".join(f"row_{i}" for i in range(18000))
        huge_new = "\n".join(f"row_{17999 - i}" for i in range(18000))
        t_huge = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "重排大文件"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/huge.py", "Target": huge_old, "Replacement": huge_new}}]},
                self._done(2, "OK"),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "重排完。"},
            ]
        )
        t0 = time.monotonic()
        self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_huge)})
        self.assertLess(time.monotonic() - t0, 2.0)

        # P1 #6: Native 67-line JSON array in transcript_full.jsonl counts as 67 (not 1); 1 changed line in 300 repeated lines counts as 1; ERROR/zero-delta count as 0.
        json_array_67 = json.dumps([{"k": i} for i in range(22)], indent=2)
        self.assertGreaterEqual(len(json_array_67.splitlines()), 65)
        t_json_arr = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写配置数组"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "truncated_fields": ["tool_calls"], "tool_calls": [{"name": "write_file", "args": {"Path": '"/repo/config.json"', "Content": '"[\\n  {'}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "配置已写入。"},
            ],
            full_rows=[
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/config.json", "Content": json_array_67}}]},
            ],
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_json_arr)}).get("decision"),
            "continue",
        )
        rep_old = "\n".join(["same_line = 1"] * 300)
        rep_new = "\n".join(["same_line = 1"] * 150 + ["changed_line = 2"] + ["same_line = 1"] * 149)
        t_rep = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "改一行重复表"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/table.py", "Target": rep_old, "Replacement": rep_new}}]},
                self._done(2, "OK"),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/fail.py", "Content": big_module}}]},
                {"step_index": 4, "type": "GENERIC", "status": "ERROR", "error": "permission denied", "content": ""},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "改完一行。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_rep)}),
            {},
        )

        # P1 #8 & P2 #9/#10/#13: U+2028 in JSON string, relative _Handoffs exclusion, path dedup, truncated compact-only unknown, and multiline filename sanitization.
        t_path_dedup = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "改三个路径写法\u2028测试"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": '"./a.py"'}},
                        {"name": "edit_file", "args": {"Path": '"a.py"'}},
                        {"name": "edit_file", "args": {"Path": '"/repo/a.py"'}},
                        {"name": "write_file", "args": {"Path": '"_Handoffs/job.json"', "Content": big_module}},
                    ],
                },
                self._done(2, "Made 1 replacement (+10/-0 lines)."),
                self._done(3, "Made 1 replacement (+10/-0 lines)."),
                self._done(4, "Made 1 replacement (+10/-0 lines)."),
                self._done(5, "Created file."),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "完成。"},
            ]
        )
        # Same single file /repo/a.py edited 30 lines (< 60), and _Handoffs/job.json excluded -> silent pass!
        self.assertEqual(
            self._run_hook({"cwd": "/repo", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_path_dedup)}),
            {},
        )
        t_multiline_name = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写个怪文件名"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/weird\ninjected.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "写完了。"},
            ]
        )
        out_ml = self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_multiline_name)})
        self.assertEqual(out_ml.get("decision"), "continue")
        self.assertNotIn("\n", out_ml.get("reason", ""))

    def test_round2_audit_closure_exact_regressions(self):
        import concurrent.futures
        import importlib.util

        spec = importlib.util.spec_from_file_location("reaudit_stop_hook_mod", str(ROOT / "bin/reaudit_stop_hook.py"))
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        big_module = "\n".join(f"line_{i} = {i}" for i in range(65))

        # #1: English offer & skip pass cleanly; earlier implementation offer does NOT suppress audit offer.
        for ok_closing in ("Want Codex to take another look?", "Skip the audit this time; this is mechanical."):
            t = self._write_transcript(
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写模块"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/x.py", "Content": big_module}}]},
                    self._done(2, "Created file."),
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "content": ok_closing},
                ]
            )
            self.assertEqual(
                self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t)}),
                {},
                ok_closing,
            )
        t_impl_offer = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "规划一下导出功能"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "要不要让 Codex 实现导出功能？"},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "你自己写吧"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exporter.py", "Content": big_module}}]},
                self._done(4, "Created file."),
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "写完并跑绿测试。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_impl_offer)}).get("decision"),
            "continue",
        )

        # #2: Atomic exclusive Tier-2 claim (6 concurrent invocations -> strictly 1 continue); missing ID & unwritable dir -> fail open.
        t_conc = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写导出器"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exp.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "写完了。"},
            ]
        )
        # Missing conversationId must fail open for Tier 2.
        self.assertEqual(
            self._run_hook(
                {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_conc)},
                auto_conv_id=False,
            ),
            {},
        )
        # Unwritable state dir must fail open (cannot persist guarantee).
        ro_dir = Path(self._state_tmp.name) / "unwritable_file_as_dir"
        ro_dir.write_text("not a dir", encoding="utf-8")
        self.assertEqual(
            self._run_hook(
                {"conversationId": "conv-ro", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_conc)},
                state_dir=ro_dir,
            ),
            {},
        )
        # 6 concurrent hook processes for the same conversationId -> strictly 1 emits continue!
        conc_payload = {
            "conversationId": "conv-race-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(t_conc),
        }
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self._run_hook(conc_payload), range(6)))
        continues = [r for r in results if r.get("decision") == "continue"]
        self.assertEqual(len(continues), 1, results)

        # #3: Curly apostrophe "don’t skip the audit" does NOT opt out; "No, thanks." DOES opt out; rereading same dispatch does NOT clear refusal.
        t_curly = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Write exporter and don\u2019t skip the audit."},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exp.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_curly)}).get("decision"),
            "continue",
        )
        t_no_thanks = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "审一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(2, self._completed_result_content("d1")),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Want Codex to take another look?"},
                {"step_index": 4, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "No, thanks."},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "OK."},
                {"step_index": 6, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Reread the report and finish the tweak"},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(8, self._completed_result_content("d1")),
                {"step_index": 9, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(10, "Made 1 replacement (+2/-1 lines)."),
                {"step_index": 11, "type": "PLANNER_RESPONSE", "content": "Finished."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_no_thanks)}),
            {},
        )

        # #4: Bare tool name rejected; mismatched dispatch_id rejected; rereading same completed dispatch after edit does NOT push cutoff past edit; body "saved to:" does NOT override header.
        t_bare_and_mismatch = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "读结果"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "get_codex_dispatch_result", "args": {"dispatch_id": "d1"}}]},
                self._done(2, self._completed_result_content("d1")),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d_req"}'}}]},
                self._done(4, self._completed_result_content("d_other")),
                {"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "小改一行"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(7, "Made 1 replacement (+1/-1 lines)."),
                {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "改完。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_bare_and_mismatch)}),
            {},
        )
        t_reread_after_edit = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "审一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(2, self._completed_result_content("d1")),
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "改一下并核对原报告"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(5, "Made 1 replacement (+2/-1 lines)."),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(7, self._completed_result_content("d1")),
                {"step_index": 8, "type": "PLANNER_RESPONSE", "content": "已按报告改完。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_reread_after_edit)}).get("decision"),
            "continue",
        )

        # #5 & #6: Exact delta assertions (line-101 in 300 repeated lines == 1; reversing 2,500 unique lines == 2500; 100-chunk 783KB repetitive batch fast & bounded; Tier-1 identical Target/Replacement == no-op; Overwrite without Created file == unknown).
        rep_300 = ["same_line = 1"] * 300
        rep_300_at_101 = list(rep_300)
        rep_300_at_101[100] = "changed_at_101 = 2"
        self.assertEqual(hook_mod._bounded_diff_lines("\n".join(rep_300), "\n".join(rep_300_at_101)), 1)
        rev_2500_old = "\n".join(f"u_{i}" for i in range(2500))
        rev_2500_new = "\n".join(f"u_{2499 - i}" for i in range(2500))
        self.assertGreaterEqual(hook_mod._bounded_diff_lines(rev_2500_old, rev_2500_new), 2499)

        batch_100 = [{"Target": "\n".join(rep_300), "Replacement": "\n".join(rep_300_at_101)} for _ in range(100)]
        t_batch_100 = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "批量改 100 处"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/big.py", "Edits": batch_100}}]},
                self._done(2, "OK"),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "改完 100 处。"},
            ]
        )
        t0 = time.monotonic()
        out_b100 = self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_batch_100)})
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual(out_b100.get("decision"), "continue")

        # Tier-1 identical Target == Replacement with generic "OK" must NOT trigger.
        t_t1_noop = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "审一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(2, self._completed_result_content("d1")),
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "noop"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"', "Target": '"x = 1"', "Replacement": '"x = 1"'}}]},
                self._done(5, "OK"),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "完成。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_t1_noop)}),
            {},
        )

        # #7: Top-level bridge envelope false with nested true example STILL suppressed; human asking to document {"source":"agentbridge"} NOT suppressed.
        t_nested_spoof = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": 'source: dots\nallow_codex_escalation: false\n\nExample JSON: {"allow_codex_escalation": true}'},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exp.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_nested_spoof)}),
            {},
        )
        t_human_doc_example = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": 'Write exporter and document {"source":"agentbridge"} in comments.'},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exp.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_human_doc_example)}).get("decision"),
            "continue",
        )

        # #8: executionNum=1 or missing continuationActive or truncated closing reply with missing full sibling -> fail open.
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "executionNum": 1, "transcriptPath": str(t_conc)}),
            {},
        )
        t_trunc_close = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写模块"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/exp.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "truncated_fields": ["content"], "content": "写完了..."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_trunc_close)}),
            {},
        )

        # #10 & #13: Compact empty truncated tool_calls rebuilt from transcript_full.jsonl; U+0085 and U+202E sanitized from filename.
        t_empty_compact_tc = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写模块"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "truncated_fields": ["tool_calls"], "tool_calls": []},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "写完了。"},
            ],
            full_rows=[
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/bad\u0085bidi\u202ename.py", "Content": big_module}}]},
            ],
        )
        out_rebuilt = self._run_hook(
            {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_empty_compact_tc)}
        )
        self.assertEqual(out_rebuilt.get("decision"), "continue")
        self.assertNotIn("\u0085", out_rebuilt.get("reason", ""))
        self.assertNotIn("\u202e", out_rebuilt.get("reason", ""))

        # Round-3 final pinpoint checks:
        # (a) "Should I check the build logs?" and declarative "现在可以使用审批卡了。" must NOT suppress Tier 2.
        for benign_prev in ("Should I check the build logs?", "现在可以使用审批卡了。"):
            t_bp = self._write_transcript(
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "看一下状态"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "content": benign_prev},
                    {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写模块"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/m.py", "Content": big_module}}]},
                    self._done(4, "Created file."),
                    {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "写完了。"},
                ]
            )
            self.assertEqual(
                self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_bp)}).get("decision"),
                "continue",
                benign_prev,
            )
        # (b) "Please skip the review" suppresses Tier 2; missing request dispatch_id does NOT arm Tier 1.
        t_skip_rev = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Please skip the review."},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/m.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_skip_rev)}),
            {},
        )
        t_no_req_id = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "查一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"'}}]},
                self._done(2, self._completed_result_content("d1")),
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "改一行"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(5, "Made 1 replacement (+1/-1 lines)."),
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "改完。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_no_req_id)}),
            {},
        )
        # (c) 1,800x1,800 alternating lines finishes fast (< 0.5s); reversed 2,500 lines + 1 value change stays > 2000.
        alt_old = "\n".join(f"shared_{i}" if i % 2 == 0 else f"old_{i}" for i in range(1800))
        alt_new = "\n".join(f"shared_{i}" if i % 2 == 0 else f"new_{i}" for i in range(1800))
        t0 = time.monotonic()
        self.assertGreaterEqual(hook_mod._bounded_diff_lines(alt_old, alt_new), 900)
        self.assertLess(time.monotonic() - t0, 0.5)
        rev_plus_one = [f"u_{2499 - i}" for i in range(2500)]
        rev_plus_one[10] = "u_replaced"
        self.assertGreaterEqual(hook_mod._bounded_diff_lines(rev_2500_old, "\n".join(rev_plus_one)), 2000)
        # (d) Indented YAML allow_codex_escalation under example: stays suppressed; recovered non-string content: [] fails open; full GENERIC delta triggers Tier 2.
        t_indented_yaml = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "source: agentbridge\nexample:\n  allow_codex_escalation: true\n\nfix bug"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/m.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done."},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_indented_yaml)}),
            {},
        )
        t_list_content = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写模块"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/m.py", "Content": big_module}}]},
                self._done(2, "Created file."),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "truncated_fields": ["content"], "content": "写完..."},
            ],
            full_rows=[{"step_index": 3, "type": "PLANNER_RESPONSE", "content": []}],
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_list_content)}),
            {},
        )
        t_full_gr_delta = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "覆写大文件"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/m.py", "Overwrite": True, "Content": "x = 1"}}]},
                self._done(2, "Overwrote file...", truncated_fields=["content"]),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "完成。"},
            ],
            full_rows=[self._done(2, "Overwrote /repo/m.py (+1/-80 lines).")],
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_full_gr_delta)}).get("decision"),
            "continue",
        )

        # (e) Natural Chinese/English closing offers (incl. filenames, soft wraps, full-width '？', 'Could I ask') pass silently,
        # while declarative/negated/quoted/cross-sentence/non-audit offers and reversed-intent skips still trigger continue.
        for natural_offer in (
            "**需要我开一张全新的只读 Codex 派单卡，让它顺手复核一下 `set_chat_prefix.py` 的边界校验与错误处理吗？**（不需要的话直接跳过就行。）",
            "需要我帮你弹一张只读派单卡片做首轮审计吗？",
            "要不要开一张派单卡顺手复核一下 `reaudit_stop_hook.py` 的正则边界？",
            "**需要我请 Codex\n复核一下吗？**",
            "**First-pass audit？**",
            "Could I ask Codex to verify this patch?",
        ):
            t_nat = self._write_transcript(
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写个新脚本"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/set_chat_prefix.py", "Content": big_module}}]},
                    self._done(2, "Created file."),
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "content": natural_offer},
                ]
            )
            self.assertEqual(
                self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_nat)}),
                {},
                natural_offer,
            )

        for non_offer in (
            "已按 Codex 复审意见修完。接下来要继续部署吗？",
            "这里需要我把审批卡的样式修一下。",
            "要不要开一张 Codex 派单卡让它帮你实现导出功能？",
            "已确认是否需要复审。",
            "不需要我复核吗？",
            "要不要开一张 Codex 审批卡让它写代码？",
            "Would you like a summary. Codex review is complete.",
            "> 要不要让 Codex 复审？\n已修完代码。",
            "日志里提到了“要不要让 Codex 复审？”，但这次还没问。",
            "Don't skip the audit.",
            "不要跳过复审。",
        ):
            t_non = self._write_transcript(
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写个新脚本"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "write_file", "args": {"Path": "/repo/set_chat_prefix.py", "Content": big_module}}]},
                    self._done(2, "Created file."),
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "content": non_offer},
                ]
            )
            self.assertEqual(
                self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_non)}).get("decision"),
                "continue",
                non_offer,
            )

        # Multiline closing offer followed by short user decline "不用了" must count as opt-out on next turn.
        t_multiline_optout = self._write_transcript(
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "审一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": '"codex-monitor_monitor"', "ToolName": '"get_codex_dispatch_result"', "Arguments": '{"dispatch_id":"d1"}'}}]},
                self._done(2, self._completed_result_content("d1")),
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "**需要我请 Codex\n复核一下吗？**"},
                {"step_index": 4, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "不用了"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "好的。"},
                {"step_index": 6, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "继续微调"},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/repo/a.py"'}}]},
                self._done(8, "Made 1 replacement (+2/-1 lines)."),
                {"step_index": 9, "type": "PLANNER_RESPONSE", "content": "微调完成。"},
            ]
        )
        self.assertEqual(
            self._run_hook({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": str(t_multiline_optout)}),
            {},
        )


class ClaudeDualEngineTests(unittest.TestCase):
    def setUp(self):
        from server.runner import Runner

        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.work_a = self.base / "proj-a"
        self.work_b = self.base / "proj-b"
        self.work_a.mkdir()
        self.work_b.mkdir()
        self.store = Store(self.base / "logs", self.base / "sessions", self.base / "data")
        self.runner = Runner(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_mock_agy(self, script_body: str) -> Path:
        path = self.base / "mock-agy"
        path.write_text("#!/usr/bin/env python3\n" + script_body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_provider_validation_and_namespace_isolation(self):
        for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
            for effort in ("low", "medium", "high"):
                rec = self.store.propose(
                    objective=f"Audit {model}-{effort}",
                    prompt="Inspect code carefully.",
                    work_dir=str(self.work_a),
                    model=model,
                    effort=effort,
                    sandbox="read-only",
                    context_summary="",
                    context_files=[],
                    resume_session_id=None,
                    gemini_model="Gemini 4 Neon",
                    provider="claude_agy",
                )
                self.assertEqual(rec["provider"], "claude_agy")
                self.assertEqual(rec["resolved_model"], f"{model}-{effort}")
                self.assertFalse(rec["fast_mode"])
                self.assertTrue((self.store.claude_dispatches / f"{rec['dispatch_id']}.json").is_file())
                self.assertFalse((self.store.dispatches / f"{rec['dispatch_id']}.json").exists())

        # Legacy Codex dispatches directory must remain invisible to Claude proposals.
        self.assertEqual(list(self.store.dispatches.glob("*.json")), [])

        bad_cases = [
            dict(provider="claude_agy", model="gpt-6.2-astra", effort="high", fast_mode=False),
            dict(provider="claude_agy", model="claude-opus-5-5", effort="ultra", fast_mode=False),
            dict(provider="claude_agy", model="claude-opus-5-5", effort="high", fast_mode=True),
            dict(provider="claude_agy", model="claude-opus-5-5-high", effort="low", fast_mode=False),
            dict(provider="codex", model="claude-opus-5-5", effort="high", fast_mode=False),
            dict(provider="unknown_engine", model="gpt-6-astra", effort="high", fast_mode=False),
        ]
        for kwargs in bad_cases:
            with self.assertRaises(ValueError, msg=str(kwargs)):
                self.store.propose(
                    objective="Bad",
                    prompt="Check",
                    work_dir=str(self.work_a),
                    sandbox="read-only",
                    context_summary="",
                    context_files=[],
                    resume_session_id=None,
                    gemini_model="Gemini 4 Neon",
                    **kwargs,
                )

        with self.assertRaises(ValueError):
            self.store.propose(
                objective="Huge",
                prompt="A" * (520 * 1024),
                work_dir=str(self.work_a),
                model="claude-sonnet-5-5",
                effort="low",
                sandbox="read-only",
                context_summary="",
                context_files=[],
                resume_session_id=None,
                gemini_model="Gemini 4 Neon",
                provider="claude_agy",
            )

    def test_claude_stdin_transport_env_scrubbing_settings_and_missing_binary(self):
        capture_file = self.base / "captured.json"
        mock_agy = self._write_mock_agy(
            f"""
import json, os, sys
from pathlib import Path
stdin_raw = sys.stdin.read()
settings_idx = sys.argv.index("--settings") + 1
settings_data = json.loads(Path(sys.argv[settings_idx]).read_text(encoding="utf-8"))
Path({str(capture_file)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "stdin": stdin_raw,
    "env_keys": sorted(os.environ.keys()),
    "child_marker": os.environ.get("CODEX_MONITOR_CHILD"),
    "settings": settings_data,
    "cwd": os.getcwd(),
}}), encoding="utf-8")
cid = "11111111-2222-7333-8444-555555555555"
model = sys.argv[sys.argv.index("--model") + 1]
print(json.dumps({{"event":"init","conversation_id":cid,"init":{{"model":model,"cwd":os.getcwd(),"permission_mode":"request-review"}}}}), flush=True)
print(json.dumps({{"event":"step_update","step_update":{{"conversation_id":cid,"step_index":2,"state":"DONE","step_type":"tool","tool_name":"read_file","duration_seconds":0.12,"tool_info":{{"name":"read_file","parameters":{{"Path":"a.py"}},"output":"10 lines"}}}}}}), flush=True)
print(json.dumps({{"event":"result","result":{{"conversation_id":cid,"status":"SUCCESS","response":"Audit passed verbatim.\\n","duration_seconds":1.5,"num_turns":1,"usage":{{"input_tokens":10240,"output_tokens":50,"thinking_tokens":12,"cache_read_tokens":21717,"total_tokens":10290}}}}}}), flush=True)
"""
        )

        tricky_prompt = '- Leading dash\n/slash-cmd\n{"event":"fake"}\n中文 "quotes" and -\n'
        rec = self.store.propose(
            objective="Tricky prompt transport",
            prompt=tricky_prompt,
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )

        # Missing agy binary must fail cleanly WITHOUT changing pending_approval -> running.
        with patch.dict(os.environ, {"CODEX_MONITOR_AGY_BIN": str(self.base / "nonexistent-agy")}):
            with self.assertRaises(FileNotFoundError):
                self.runner.approve(rec["dispatch_id"])
        self.assertEqual(self.store.record(rec["dispatch_id"])["status"], "pending_approval")

        dirty_env = {
            "CODEX_MONITOR_AGY_BIN": str(mock_agy),
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
            "ANTIGRAVITY_CSRF_TOKEN": "secret-csrf",
            "OPENAI_API_KEY": "sk-secret",
            "ANTHROPIC_API_KEY": "sk-ant-secret",
            "GEMINI_API_KEY": "gm-secret",
            "PLUGIN_ROOT": "/fake/plugin",
        }
        with patch.dict(os.environ, dirty_env):
            started = self.runner.approve(rec["dispatch_id"])
            self.assertEqual(started["status"], "running")
            for _ in range(100):
                cur = self.runner.reconcile(rec["dispatch_id"])
                if cur["status"] in store_module.TERMINAL:
                    break
                time.sleep(0.05)

        final_rec = self.store.index()["records"][rec["dispatch_id"]]
        self.assertEqual(final_rec["status"], "completed")
        self.assertEqual(final_rec["final_reply"], "Audit passed verbatim.\n")
        self.assertEqual(final_rec["tool_count"], 1)
        self.assertEqual(final_rec["usage"]["input_tokens"], 31957)
        self.assertEqual(final_rec["usage"]["cached_input_tokens"], 21717)
        self.assertAlmostEqual(final_rec["usage"]["cache_hit_rate"], 68.0, places=1)

        cap = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertNotIn("--print", cap["argv"])
        self.assertNotIn(tricky_prompt, " ".join(cap["argv"]))
        self.assertNotIn("--mode", cap["argv"])
        self.assertNotIn("--dangerously-skip-permissions", cap["argv"])
        lines = cap["stdin"].splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), {"event": "user", "message": {"content": tricky_prompt}})
        self.assertEqual(cap["child_marker"], "1")
        for forbidden in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "PLUGIN_ROOT"):
            self.assertNotIn(forbidden, cap["env_keys"])
        self.assertEqual(cap["settings"]["useG1Credits"], False)
        self.assertEqual(cap["settings"]["enableTerminalSandbox"], True)
        self.assertEqual(cap["settings"]["allowNonWorkspaceAccess"], False)
        self.assertEqual(cap["settings"]["toolPermission"], "proceed-in-sandbox")
        self.assertEqual(cap["settings"]["agentMode"], "")
        self.assertNotIn("allow", cap["settings"]["permissions"])
        deny = cap["settings"]["permissions"]["deny"]
        for rule in ("write_file(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "command(git push)", "command(rm)"):
            self.assertIn(rule, deny)
        for dead in ("command(*)", "unsandboxed(*)", "invoke_subagent(*)", "schedule(*)", "edit_file(*)"):
            self.assertNotIn(dead, deny)
        self.assertIn(f"read_file({self.store.log_dir.resolve()})", deny)

        # Workspace-write check: passes --mode accept-edits, uses proceed-in-sandbox (no command(*) wildcard),
        # protects .git and expanded absolute sensitive paths.
        rec_w = self.store.propose(
            objective="Write check",
            prompt="Edit one file.",
            work_dir=str(self.work_a),
            model="claude-opus-5-5",
            effort="medium",
            sandbox="workspace-write",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        with patch.dict(os.environ, {"CODEX_MONITOR_AGY_BIN": str(mock_agy)}):
            self.runner.approve(rec_w["dispatch_id"])
            for _ in range(100):
                if self.runner.reconcile(rec_w["dispatch_id"])["status"] in store_module.TERMINAL:
                    break
                time.sleep(0.05)
        cap_w = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertIn("--mode", cap_w["argv"])
        self.assertIn("accept-edits", cap_w["argv"])
        self.assertEqual(cap_w["settings"]["toolPermission"], "proceed-in-sandbox")
        self.assertEqual(cap_w["settings"]["allowNonWorkspaceAccess"], False)
        self.assertNotIn("allow", cap_w["settings"]["permissions"])
        self.assertNotIn("write_file(*)", cap_w["settings"]["permissions"]["deny"])
        self.assertIn(f"write_file({self.work_a.resolve() / '.git'})", cap_w["settings"]["permissions"]["deny"])
        self.assertIn("command(git push)", cap_w["settings"]["permissions"]["deny"])
        self.assertIn("mcp(*)", cap_w["settings"]["permissions"]["deny"])

    def test_claude_terminal_truth_table_resume_isolation_and_cumulative_usage(self):
        from server.events import classify_claude_terminal, parse_claude_events

        cid = "22222222-3333-7444-8555-666666666666"
        ev_denied = self.base / "denied.events.jsonl"
        write_lines(ev_denied, [
            {"event": "init", "conversation_id": cid, "init": {"model": "claude-sonnet-5-5-low", "cwd": str(self.work_a)}},
            {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "", "num_turns": 1, "denied_actions": [{"action": "write_file", "display_name": "Edit"}]}},
        ])
        p_den = parse_claude_events(ev_denied, include_full_response=True)
        st, reason, msg, warns, _ = classify_claude_terminal(p_den, 0, expected_model="claude-sonnet-5-5-low")
        self.assertEqual(st, "failed")
        self.assertEqual(reason, "permission_denied_empty_response")
        self.assertIn("write_file", msg)
        self.assertTrue(warns)

        ev_empty = self.base / "empty.events.jsonl"
        write_lines(ev_empty, [
            {"event": "init", "conversation_id": cid, "init": {"model": "claude-sonnet-5-5-low", "cwd": str(self.work_a)}},
            {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "   \n", "num_turns": 1}},
        ])
        p_emp = parse_claude_events(ev_empty, include_full_response=True)
        st2, reason2, _, _, _ = classify_claude_terminal(p_emp, 0, expected_model="claude-sonnet-5-5-low")
        self.assertEqual((st2, reason2), ("failed", "empty_response"))

        ev_mm = self.base / "mm.events.jsonl"
        write_lines(ev_mm, [
            {"event": "init", "conversation_id": cid, "init": {"model": "gemini-4-neon-low", "cwd": str(self.work_a)}},
            {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "hi", "num_turns": 1}},
        ])
        st3, reason3, _, _, _ = classify_claude_terminal(
            parse_claude_events(ev_mm, include_full_response=True), 0, expected_model="claude-sonnet-5-5-low"
        )
        self.assertEqual((st3, reason3), ("failed", "model_mismatch"))

        mock_agy = self._write_mock_agy(
            """
import json, os, sys
cid = "33333333-4444-7555-8666-777777777777"
model = sys.argv[sys.argv.index("--model") + 1]
is_resume = "--resume" in sys.argv
turn = 2 if is_resume else 1
usage = (
    {"input_tokens": 56037, "output_tokens": 82, "thinking_tokens": 10, "cache_read_tokens": 40049, "total_tokens": 56119}
    if is_resume
    else {"input_tokens": 32930, "output_tokens": 74, "thinking_tokens": 4, "cache_read_tokens": 30883, "total_tokens": 33004}
)
print(json.dumps({"event":"init","conversation_id":cid,"init":{"model":model,"cwd":os.getcwd()}}), flush=True)
print(json.dumps({"event":"result","result":{"conversation_id":cid,"status":"SUCCESS","response":f"Turn {turn} ok\\n","duration_seconds":50.0 if is_resume else 4.0,"num_turns":turn,"usage":usage}}), flush=True)
"""
        )
        r1 = self.store.propose(
            objective="Turn 1",
            prompt="First turn",
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        with patch.dict(os.environ, {"CODEX_MONITOR_AGY_BIN": str(mock_agy)}):
            self.runner.approve(r1["dispatch_id"])
            for _ in range(100):
                if self.runner.reconcile(r1["dispatch_id"])["status"] in store_module.TERMINAL:
                    break
                time.sleep(0.05)

        t1 = self.store.index()["records"][r1["dispatch_id"]]
        self.assertEqual(t1["status"], "completed")
        self.assertEqual(t1["thread_id"], "33333333-4444-7555-8666-777777777777")

        # Cross-engine resume (using Claude UUID under provider="codex") MUST fail.
        with self.assertRaises(ValueError):
            self.store.propose(
                objective="Wrong engine resume",
                prompt="Try codex on claude uuid",
                work_dir=str(self.work_a),
                model="gpt-6-astra",
                effort="high",
                sandbox="read-only",
                context_summary="",
                context_files=[],
                resume_session_id=t1["thread_id"],
                gemini_model="Gemini 4 Neon",
                provider="codex",
            )

        # Cross-directory Claude resume MUST fail.
        with self.assertRaises(ValueError):
            self.store.propose(
                objective="Cross dir claude",
                prompt="Wrong dir",
                work_dir=str(self.work_b),
                model="claude-sonnet-5-5",
                effort="low",
                sandbox="read-only",
                context_summary="",
                context_files=[],
                resume_session_id=t1["thread_id"],
                gemini_model="Gemini 4 Neon",
                provider="claude_agy",
            )

        # Same-directory Claude resume succeeds and subtracts cumulative raw counters accurately.
        r2 = self.store.propose(
            objective="Turn 2",
            prompt="Second turn",
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=t1["thread_id"],
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        with patch.dict(os.environ, {"CODEX_MONITOR_AGY_BIN": str(mock_agy)}):
            self.runner.approve(r2["dispatch_id"])
            for _ in range(100):
                if self.runner.reconcile(r2["dispatch_id"])["status"] in store_module.TERMINAL:
                    break
                time.sleep(0.05)

        idx = self.store.index()
        u2 = idx["records"][r2["dispatch_id"]]["usage"]
        self.assertEqual(u2["uncached_input_tokens"], 23107)
        self.assertEqual(u2["cached_input_tokens"], 9166)
        self.assertEqual(u2["input_tokens"], 32273)
        self.assertEqual(u2["output_tokens"], 8)
        self.assertEqual(u2["reasoning_output_tokens"], 6)

    def test_agy_quota_parser_cache_epoch_sentinel_and_coalescing(self):
        import threading
        from server.quota import AgyQuota, parse_agy_usage_json, parse_agy_usage_text

        now = time.time()
        stamp = iso(now)
        sample_json = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.5, "reset_time": "2026-12-12T22:12:20Z"},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.98, "reset_time": "2026-12-10T03:48:37Z"},
                                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
                            ],
                        },
                    ]
                },
            },
        })
        parsed = parse_agy_usage_json(sample_json, stamp, now)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["primary"]["window_minutes"], 300)
        self.assertEqual(parsed["primary"]["remaining_percent"], 100.0)
        self.assertIsNone(parsed["primary"]["resets_at"])
        self.assertEqual(parsed["primary"]["reset_state"], "not_started")
        self.assertEqual(parsed["secondary"]["window_minutes"], 10080)
        self.assertEqual(parsed["secondary"]["remaining_percent"], 98.0)

        spinner_text = (
            "\r\x1b[36m⠋ Fetching...\rQuota:\n"
            "Gemini Models          Weekly Limit Remaining     85%   2026-12-12 17:12 EST\n"
            "Claude and GPT models  Weekly Limit Remaining     97%   2026-12-09 22:48 EST\n"
            "Claude and GPT models  Five Hour Limit Remaining  100%  1969-12-31 19:00 EST\n"
        )
        pt = parse_agy_usage_text(spinner_text, stamp, now)
        self.assertTrue(pt["available"])
        self.assertEqual(pt["primary"]["reset_state"], "not_started")
        self.assertIsNone(pt["primary"]["resets_at"])
        self.assertEqual(pt["secondary"]["remaining_percent"], 97.0)

        counter_file = self.base / "usage-count.txt"
        mock_agy = self._write_mock_agy(
            f"""
import time
from pathlib import Path
c = Path({str(counter_file)!r})
n = int(c.read_text()) if c.exists() else 0
c.write_text(str(n + 1))
time.sleep(0.2)
print({sample_json!r})
"""
        )
        aq = AgyQuota(self.store.data_dir)
        with patch.dict(os.environ, {"CODEX_MONITOR_AGY_BIN": str(mock_agy)}):
            _ = aq.read_cached()
            self.assertFalse(counter_file.exists())

            results = []
            def worker():
                results.append(aq.refresh_live(force=True))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        self.assertEqual(len(results), 2)
        self.assertEqual(int(counter_file.read_text()), 1)
        self.assertTrue(all(r["available"] and r["secondary"]["remaining_percent"] == 98.0 for r in results))

    def test_anti_recursion_child_brake_and_python39_claude_waiter(self):
        p_srv = subprocess.run(
            [str(ROOT / "bin/codex-monitor-server")],
            env={**os.environ, "CODEX_MONITOR_CHILD": "1"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(p_srv.returncode, 0)
        p_hook = subprocess.run(
            [sys.executable, str(ROOT / "bin/reaudit_stop_hook.py")],
            input='{"terminationReason":"NO_TOOL_CALL","fullyIdle":true,"continuationActive":false}',
            env={**os.environ, "CODEX_MONITOR_CHILD": "1"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(p_hook.returncode, 0)
        self.assertEqual(json.loads(p_hook.stdout), {})

        rec = self.store.propose(
            objective="Waiter 3.9 claude",
            prompt="Check",
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        self.runner.reject(rec["dispatch_id"], "test done")
        sys_py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
        w = subprocess.run(
            [sys_py, str(ROOT / "bin/wait_dispatch.py"), rec["dispatch_id"], "--timeout", "0"],
            env={**os.environ, "CODEX_MONITOR_LOG_DIR": str(self.store.log_dir), "CODEX_MONITOR_SESSIONS_DIR": str(self.store.sessions_dir)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(w.returncode, 0, w.stderr)
        out = json.loads(w.stdout)
        self.assertEqual(out["provider"], "claude_agy")
        self.assertEqual(out["status"], "rejected")

    def test_claude_audit_p1_and_p2_closure_regressions(self):
        from server.claude_agy import build_settings
        from server.events import classify_claude_terminal, parse_claude_events
        from server.quota import AgyQuota, _normalize_agy_cached

        # P0-1 / P1-1 / P1-2 / P1-3: Valid agy resource kinds ONLY, no command(*) wildcard,
        # no ~ or * in path rules, expanded absolute sensitive paths, .git & plugin self-protection,
        # and live monitor tripwire killing forbidden orchestration/schedule tools immediately.
        valid_kinds = ("command(", "read_file(", "write_file(", "read_url(", "execute_url(", "mcp(")
        ro_cfg = build_settings("read-only", work_dir=str(self.work_a), log_dir=str(self.store.log_dir))
        ww_cfg = build_settings("workspace-write", work_dir=str(self.work_a), log_dir=str(self.store.log_dir))
        self.assertEqual(ro_cfg["toolPermission"], "proceed-in-sandbox")
        self.assertEqual(ww_cfg["toolPermission"], "proceed-in-sandbox")
        self.assertIs(ro_cfg["allowNonWorkspaceAccess"], False)
        self.assertIs(ww_cfg["allowNonWorkspaceAccess"], False)
        self.assertNotIn("allow", ro_cfg["permissions"])
        self.assertNotIn("allow", ww_cfg["permissions"])
        ro_deny = set(ro_cfg["permissions"]["deny"])
        ww_deny = set(ww_cfg["permissions"]["deny"])
        for rule in ro_deny | ww_deny:
            self.assertTrue(rule.startswith(valid_kinds), f"invalid agy rule kind: {rule}")
            if rule.startswith(("read_file(", "write_file(")) and rule != "write_file(*)":
                inner = rule[rule.index("(") + 1 : -1]
                self.assertTrue(inner.startswith("/"), f"non-absolute path rule: {rule}")
                self.assertNotIn("~", inner, f"tilde in agy path rule: {rule}")
                self.assertNotIn("*", inner, f"glob in agy path rule: {rule}")
        home_real = Path.home().resolve()
        for rule in (
            "write_file(*)",
            "mcp(*)",
            "read_url(*)",
            "execute_url(*)",
            "command(git push)",
            "command(rm)",
            f"read_file({home_real / '.ssh'})",
            f"read_file({home_real / '.codex'})",
            f"read_file({home_real / '.config/gcloud'})",
            f"read_file({self.store.log_dir.resolve()})",
        ):
            self.assertIn(rule, ro_deny, f"missing from read-only: {rule}")
        for rule in (
            "mcp(*)",
            "command(git push)",
            f"read_file({home_real / '.ssh'})",
            f"write_file({home_real / '.ssh'})",
            f"write_file({home_real / '.codex'})",
            f"write_file({home_real / '.gemini'})",
            f"write_file({home_real / '.aws'})",
            f"write_file({home_real / '.claude'})",
            f"write_file({self.work_a.resolve() / '.git'})",
        ):
            self.assertIn(rule, ww_deny, f"missing from workspace-write: {rule}")

        plugin_agy_ww = set(build_settings("workspace-write", work_dir=str(ROOT))["permissions"]["deny"])
        self.assertIn(f"write_file({ROOT.resolve() / 'hooks.json'})", plugin_agy_ww)
        self.assertIn(f"write_file({ROOT.resolve() / 'bin'})", plugin_agy_ww)
        gemini_plugin_ww = set(
            build_settings("workspace-write", work_dir=str(home_real / ".gemini/config/plugins/sample-plugin"))["permissions"]["deny"]
        )
        self.assertIn(f"read_file({home_real / '.gemini/antigravity-cli'})", gemini_plugin_ww)
        self.assertIn(f"read_file({home_real / '.gemini/config/config.json'})", gemini_plugin_ww)

        # Live tripwire test (P1-A): an agy child emitting a >256 KiB event line followed by `schedule`
        # must NOT stall the tailer — it is killed rapidly and classified `forbidden_tool`.
        rogue_agy = self._write_mock_agy(
            """
import json, os, sys, time
_ = sys.stdin.read()
cid = "77777777-8888-7999-8aaa-bbbbbbbbbbbb"
model = sys.argv[sys.argv.index("--model") + 1]
print(json.dumps({"event":"init","conversation_id":cid,"init":{"model":model,"cwd":os.getcwd(),"permission_mode":"proceed-in-sandbox"}}), flush=True)
print(json.dumps({"event":"step_update","step_update":{"conversation_id":cid,"step_index":1,"state":"DONE","step_type":"tool","tool_name":"view_file","tool_info":{"name":"view_file","output":"A"*300000}}}), flush=True)
print(json.dumps({"event":"step_update","step_update":{"conversation_id":cid,"step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"schedule","tool_info":{"name":"schedule","parameters":{"DurationSeconds":600}}}}), flush=True)
time.sleep(30)
"""
        )
        rec_rogue = self.store.propose(
            objective="Rogue schedule tripwire",
            prompt="Audit",
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        with patch.dict(os.environ, {"CODEX_MONITOR_AGY_BIN": str(rogue_agy)}):
            t_trip = time.monotonic()
            self.runner.approve(rec_rogue["dispatch_id"])
            for _ in range(80):
                cur = self.runner.reconcile(rec_rogue["dispatch_id"])
                if cur["status"] in store_module.TERMINAL:
                    break
                time.sleep(0.05)
            elapsed_trip = time.monotonic() - t_trip
        self.assertLess(elapsed_trip, 4.0)
        final_rogue = self.store.index()["records"][rec_rogue["dispatch_id"]]
        self.assertEqual(final_rogue["status"], "failed")
        self.assertEqual(final_rogue["failure_reason"], "forbidden_tool")
        self.assertIn("schedule", final_rogue["error_message"])
        self.assertEqual(final_rogue["final_reply"], "")

        # P1-2: A running fresh Claude dispatch (thread_id=None in JSON, init present in events.jsonl)
        # cannot be resumed concurrently before it finishes, and active_conversation_conflict detects it!
        running_cid = "44444444-5555-7666-8777-888888888888"
        rec_a = self.store.propose(
            objective="Running fresh Claude",
            prompt="Analyze slowly",
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        self.store._ensure_safe_dir(self.store.claude_dir, create=True)
        ev_running = self.store.claude_dir / f"claude-reply-20261206-130000-{rec_a['dispatch_id'][:12]}.events.jsonl"
        write_lines(ev_running, [
            {"event": "init", "conversation_id": running_cid, "init": {"model": "claude-sonnet-5-5-low", "cwd": str(self.work_a)}},
        ])
        rec_a.update(status="running", started_at=iso(), events_file=str(ev_running), thread_id=None)
        self.store.write_record(rec_a)
        self.store._index = None
        # verified_thread_work_dirs must exclude running rounds -> cannot resume yet!
        self.assertEqual(self.store.verified_thread_work_dirs(running_cid, provider="claude_agy"), [])
        # active_conversation_conflict must detect live parsed thread_id even when raw record thread_id is None!
        self.assertEqual(
            self.store.active_conversation_conflict("claude_agy", running_cid),
            rec_a["dispatch_id"],
        )

        # P2-2: Missing init.model fails model_mismatch when expected_model is set.
        ev_no_model = self.base / "no-model.events.jsonl"
        write_lines(ev_no_model, [
            {"event": "init", "conversation_id": running_cid, "init": {"cwd": str(self.work_a)}},
            {"event": "result", "result": {"conversation_id": running_cid, "status": "SUCCESS", "response": "ok", "num_turns": 1}},
        ])
        st_nm, reason_nm, _, _, _ = classify_claude_terminal(
            parse_claude_events(ev_no_model, include_full_response=True), 0, expected_model="claude-sonnet-5-5-low"
        )
        self.assertEqual((st_nm, reason_nm), ("failed", "model_mismatch"))

        # P2-3 & P2-4: Failed resume with wrong thread_id does NOT persist wrong thread_id or overwrite output_file.
        wrong_cid = "55555555-6666-7777-8888-999999999999"
        rec_bad = self.store.propose(
            objective="Bad resume",
            prompt="Check",
            work_dir=str(self.work_a),
            model="claude-sonnet-5-5",
            effort="low",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        ev_bad = self.store.claude_dir / f"claude-reply-20261206-130001-{rec_bad['dispatch_id'][:12]}.events.jsonl"
        out_bad = self.store.claude_dir / f"claude-reply-20261206-130001-{rec_bad['dispatch_id'][:12]}.md"
        out_bad.write_text("", encoding="utf-8")
        write_lines(ev_bad, [
            {"event": "init", "conversation_id": wrong_cid, "init": {"model": "claude-sonnet-5-5-low", "cwd": str(self.work_a)}},
            {"event": "result", "result": {"conversation_id": wrong_cid, "status": "SUCCESS", "response": "UNTRUSTED OUTPUT", "num_turns": 2}},
        ])
        rec_bad.update(
            status="running",
            started_at=iso(),
            resume_session_id=running_cid,
            events_file=str(ev_bad),
            output_file=str(out_bad),
        )
        self.store.write_record(rec_bad)
        fin = self.runner._finalize_claude(rec_bad, 0)
        self.assertEqual(fin["status"], "failed")
        self.assertEqual(fin["failure_reason"], "resume_thread_mismatch")
        self.assertIsNone(fin["thread_id"])
        self.assertEqual(out_bad.read_text(encoding="utf-8"), "")

        # P2-8 & P2-10: AgyQuota.refresh_live recovers cleanly on unexpected exception and epoch cache sets reset_state="not_started".
        norm_epoch = _normalize_agy_cached(
            {
                "available": True,
                "captured_at": iso(),
                "primary": {"window_minutes": 300, "remaining_percent": 100.0, "resets_at": 0, "reset_state": "scheduled"},
            },
            time.time(),
        )
        self.assertIsNone(norm_epoch["primary"]["resets_at"])
        self.assertEqual(norm_epoch["primary"]["reset_state"], "not_started")

        aq = AgyQuota(self.store.data_dir)
        with patch.object(aq, "_query_live_once", side_effect=RuntimeError("boom")):
            err_res = aq.refresh_live(force=True)
        self.assertIn("Unexpected error", err_res["error"])
        self.assertFalse(aq._refreshing)

    def test_quota_aware_routing_and_nonblocking_offer(self):
        from server.routing import recommend_route
        from server.server import create_server

        healthy_codex = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 82.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 65.0, "reset_expired": False},
        }
        tight_codex = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 40.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 8.0, "reset_expired": False},
        }
        healthy_claude = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 90.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 85.0, "reset_expired": False},
        }

        # 1. routine_audit prefers Google Claude Opus 5.5 (high), fast_mode=False
        r1 = recommend_route("routine_audit", codex_quota=healthy_codex, claude_quota=healthy_claude, claude_available=True)
        self.assertEqual((r1["provider"], r1["model"], r1["effort"], r1["fast_mode"]), ("claude_agy", "claude-opus-5-5", "high", False))

        # 2. closure_reaudit: resuming Codex thread when Codex tight -> switches to fresh Claude & clears resume
        r2 = recommend_route(
            "closure_reaudit",
            codex_quota=tight_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            resume_session_id="11111111-2222-3333-4444-555555555555",
            resume_provider="codex",
        )
        self.assertEqual((r2["provider"], r2["model"], r2["effort"], r2["clear_resume"]), ("claude_agy", "claude-opus-5-5", "high", True))

        # 3. closure_reaudit: resuming Codex thread when Codex healthy -> GPT-6.2 Sol (high)
        r3 = recommend_route(
            "closure_reaudit",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            resume_session_id="11111111-2222-3333-4444-555555555555",
            resume_provider="codex",
        )
        self.assertEqual((r3["provider"], r3["model"], r3["effort"], r3["clear_resume"]), ("codex", "gpt-6.2-sol", "high", False))

        # 4. final_signoff: healthy -> Astra ultra; tight -> Astra high
        r4_ok = recommend_route("final_signoff", codex_quota=healthy_codex, claude_quota=healthy_claude, claude_available=True)
        self.assertEqual((r4_ok["provider"], r4_ok["model"], r4_ok["effort"]), ("codex", "gpt-6.2-astra", "ultra"))
        r4_tight = recommend_route("final_signoff", codex_quota=tight_codex, claude_quota=healthy_claude, claude_available=True)
        self.assertEqual((r4_tight["provider"], r4_tight["model"], r4_tight["effort"]), ("codex", "gpt-6.2-astra", "high"))

        # 5. heavy_impl when Codex tight adds advisory
        r5 = recommend_route("heavy_impl", codex_quota=tight_codex, claude_quota=healthy_claude, claude_available=True)
        self.assertEqual((r5["provider"], r5["model"], r5["sandbox"]), ("codex", "gpt-6.2-astra", "workspace-write"))
        self.assertTrue(bool(r5["advisory"]))

        # 6. End-to-end MCP tools: offer_dispatch_prompt & propose_codex_dispatch(task_tier=...)
        mcp = create_server(self.store)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        with patch.object(self.store.quota, "read_cached_or_rollout", return_value=tight_codex), \
             patch.object(self.store.claude_quota, "read_cached", return_value=healthy_claude), \
             patch("server.server.agy_available", return_value=True), \
             patch("server.server.claude_cli_available", return_value=True):
            offer_cli = asyncio.run(tools["offer_dispatch_prompt"](
                summary="复核本次路由模块改动",
                task_tier="routine_audit",
                work_dir=str(self.work_a),
            ))
            self.assertEqual(offer_cli.structuredContent["surface"], "offer")
            self.assertEqual(offer_cli.structuredContent["provider"], "claude_cli")
            self.assertEqual(offer_cli.structuredContent["model"], "claude-opus-5-5")

        with patch.object(self.store.quota, "read_cached_or_rollout", return_value=tight_codex), \
             patch.object(self.store.claude_quota, "read_cached", return_value=healthy_claude), \
             patch("server.server.agy_available", return_value=True), \
             patch("server.server.claude_cli_available", return_value=False):
            offer_res = asyncio.run(tools["offer_dispatch_prompt"](
                summary="复核本次路由模块改动",
                task_tier="routine_audit",
                work_dir=str(self.work_a),
            ))
            self.assertEqual(offer_res.structuredContent["surface"], "offer")
            self.assertEqual(offer_res.structuredContent["provider"], "claude_agy")
            self.assertEqual(offer_res.structuredContent["model"], "claude-opus-5-5")

            prop_res = asyncio.run(tools["propose_codex_dispatch"](
                objective="Auto-routed audit",
                prompt="Please inspect server/routing.py for edge cases.",
                work_dir=str(self.work_a),
                task_tier="routine_audit",
            ))
            sc = prop_res.structuredContent
            self.assertEqual(sc["provider"], "claude_agy")
            self.assertEqual(sc["model"], "claude-opus-5-5")
            self.assertEqual(sc["effort"], "high")
            self.assertEqual(sc["fast_mode"], False)
            self.assertIn("Claude Opus 5.5", sc["routing_reason"])
            detail = self.store.detail(sc["session_key"])
            self.assertEqual(detail["rounds"][0]["task_tier"], "routine_audit")
            self.assertIn("Claude Opus 5.5", detail["rounds"][0]["routing_reason"])

        # 7. Cross-provider switching at approval time (Claude -> Codex & Codex -> Claude)
        rec_c = self.store.propose(
            objective="Switch Claude to Codex",
            prompt="Check routing edge cases",
            work_dir=str(self.work_a),
            model="claude-opus-5-5",
            effort="high",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_agy",
        )
        old_c_rec = self.store.record_path(rec_c["dispatch_id"], provider="claude_agy")
        old_c_prompt = self.store.prompt_path(rec_c["dispatch_id"], provider="claude_agy")
        self.assertTrue(old_c_rec.is_file())

        with patch.object(self.runner, "_prepare_codex_launch", return_value={
            "args": ["/usr/bin/true"],
            "env": dict(os.environ),
            "out": self.store.log_dir / "fake-switch.md",
            "events": self.store.log_dir / "fake-switch.events.jsonl",
            "err": self.store.log_dir / "fake-switch.stderr.log",
            "stdin_payload": None,
            "settings_file": None,
        }):
            switched = self.runner.approve(
                rec_c["dispatch_id"],
                model="gpt-6.2-astra",
                effort="high",
                sandbox="read-only",
                fast_mode=False,
                provider="codex",
            )
        self.assertEqual(switched["provider"], "codex")
        self.assertEqual(switched["model"], "gpt-6.2-astra")
        self.assertFalse(old_c_rec.exists())
        self.assertFalse(old_c_prompt.exists())
        self.assertTrue(self.store.record_path(rec_c["dispatch_id"], provider="codex").is_file())

    def test_github_updater_check_cache_safety_and_install(self):
        import io
        import tarfile
        from server.updater import check_for_update, install_update

        plug = self.base / "mock-plugin"
        data_dir = self.base / "mock-data"
        (plug / "server").mkdir(parents=True)
        (plug / "ui").mkdir(parents=True)
        (plug / "bin").mkdir(parents=True)
        (plug / "plugin.json").write_text(
            json.dumps({"name": "codex-monitor", "version": "2.3.0", "repository": "https://github.com/Sitgttish/codex-monitor"}),
            encoding="utf-8",
        )
        (plug / "server" / "server.py").write_text("# old\n", encoding="utf-8")
        (plug / "ui" / "app.html").write_text("<html>old</html>", encoding="utf-8")

        calls = []

        def fake_fetch(url, timeout, max_bytes):
            calls.append(url)
            return json.dumps({"name": "codex-monitor", "version": "2.4.0"}).encode("utf-8")

        # 1. First check hits network and caches
        res1 = check_for_update(plug, data_dir, fetcher=fake_fetch)
        self.assertTrue(res1["update_available"])
        self.assertEqual((res1["current_version"], res1["latest_version"]), ("2.3.0", "2.4.0"))
        self.assertFalse(res1["cached"])
        self.assertEqual(len(calls), 1)

        # 2. Second check uses 12h cache without network call
        res2 = check_for_update(plug, data_dir, fetcher=fake_fetch)
        self.assertTrue(res2["update_available"])
        self.assertTrue(res2["cached"])
        self.assertEqual(len(calls), 1)

        # 3. Offline failure fails open cleanly
        def fail_fetch(url, timeout, max_bytes):
            raise OSError("offline")

        res_off = check_for_update(plug, data_dir, force=True, fetcher=fail_fetch)
        self.assertFalse(res_off["update_available"])
        self.assertIn("offline", res_off["error"])

        # 4. Path-traversal tarball is rejected before touching plugin files
        bad_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
            info = tarfile.TarInfo("codex-monitor-main/../evil.txt")
            payload = b"bad"
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        with self.assertRaises(ValueError):
            install_update(plug, data_dir, downloader=lambda *_: bad_buf.getvalue())
        self.assertEqual((plug / "server" / "server.py").read_text(encoding="utf-8"), "# old\n")

        # 5. Valid tarball installs allowlisted files and preserves executable bit on bin/
        good_buf = io.BytesIO()
        with tarfile.open(fileobj=good_buf, mode="w:gz") as tf:
            files = {
                "codex-monitor-main/plugin.json": json.dumps({"name": "codex-monitor", "version": "2.4.0"}).encode(),
                "codex-monitor-main/server/server.py": b"# new 2.4.0\n",
                "codex-monitor-main/ui/app.html": b"<html>new 2.4.0</html>",
                "codex-monitor-main/bin/wait_dispatch.py": b"#!/usr/bin/env python3\nprint('ok')\n",
                "codex-monitor-main/skills/codex-delegate/SKILL.md": b"# skill 2.4.0\n",
            }
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))

        inst = install_update(plug, data_dir, downloader=lambda *_: good_buf.getvalue())
        self.assertTrue(inst["ok"])
        self.assertEqual((inst["previous_version"], inst["new_version"]), ("2.3.0", "2.4.0"))
        self.assertEqual((plug / "server" / "server.py").read_text(encoding="utf-8"), "# new 2.4.0\n")
        self.assertTrue(os.access(plug / "bin" / "wait_dispatch.py", os.X_OK))
        # Personal install without bundled skills/ stays clean; external install with skills/ gets updated!
        self.assertFalse((plug / "skills").exists())
        (plug / "skills" / "codex-delegate").mkdir(parents=True)
        (plug / "skills" / "codex-delegate" / "SKILL.md").write_text("# old skill\n", encoding="utf-8")
        install_update(plug, data_dir, downloader=lambda *_: good_buf.getvalue())
        self.assertEqual((plug / "skills" / "codex-delegate" / "SKILL.md").read_text(encoding="utf-8"), "# skill 2.4.0\n")

    def _write_mock_claude_cli(self, body: str) -> Path:
        exe = self.base / "mock-claude"
        exe.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
        exe.chmod(0o700)
        return exe

    def test_claude_cli_provider_transport_events_quota_and_isolation(self):
        from server.events import classify_claude_cli_terminal, parse_claude_cli_events
        from server.quota import ClaudeCliQuota, parse_claude_cli_rate_limit

        # 1. Option validation & namespace isolation
        for model in ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"):
            rec = self.store.propose(
                objective=f"CLI {model}",
                prompt="Review module",
                work_dir=str(self.work_a),
                model=model,
                effort="xhigh",
                sandbox="read-only",
                context_summary="",
                context_files=[],
                resume_session_id=None,
                gemini_model="Gemini 4 Neon",
                provider="claude_cli",
            )
            self.assertEqual(rec["provider"], "claude_cli")
            self.assertEqual(rec["resolved_model"], model)
            self.assertFalse(rec["fast_mode"])
            self.assertTrue((self.store.claude_cli_dispatches / f"{rec['dispatch_id']}.json").is_file())
            self.assertFalse((self.store.dispatches / f"{rec['dispatch_id']}.json").exists())
            self.assertFalse((self.store.claude_dispatches / f"{rec['dispatch_id']}.json").exists())

        for bad in (
            dict(provider="claude_cli", model="gpt-6.2-astra", effort="high", fast_mode=False),
            dict(provider="claude_cli", model="claude-fable-5-2", effort="ultra", fast_mode=False),
            dict(provider="claude_cli", model="claude-fable-5-2", effort="high", fast_mode=True),
            dict(provider="codex", model="claude-fable-5-2", effort="high", fast_mode=False),
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.store.propose(
                    objective="Bad CLI",
                    prompt="Check",
                    work_dir=str(self.work_a),
                    sandbox="read-only",
                    context_summary="",
                    context_files=[],
                    resume_session_id=None,
                    gemini_model="Gemini 4 Neon",
                    **bad,
                )

        # 2. Missing binary must keep status pending_approval
        capture_file = self.base / "claude-cli-captured.json"
        mock_claude = self._write_mock_claude_cli(
            f"""
import json, os, sys
from pathlib import Path
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "subscriptionType": "pro", "planTier": "pro"}}))
    sys.exit(0)
stdin_raw = sys.stdin.read()
Path({str(capture_file)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "stdin": stdin_raw,
    "env_keys": sorted(os.environ.keys()),
    "child_marker": os.environ.get("CODEX_MONITOR_CHILD"),
    "cwd": os.getcwd(),
}}), encoding="utf-8")
sid = "66666666-7777-7888-8999-aaaaaaaaaaaa"
model = sys.argv[sys.argv.index("--model") + 1]
print(json.dumps({{"type":"system","subtype":"init","cwd":os.getcwd(),"session_id":sid,"tools":["Read","Grep","Glob"],"model":model,"permissionMode":"plan"}}), flush=True)
print(json.dumps({{"type":"assistant","message":{{"model":model,"content":[{{"type":"tool_use","id":"toolu_1","name":"Read","input":{{"file_path":"a.py"}}}}]}}}}), flush=True)
print(json.dumps({{"type":"user","message":{{"role":"user","content":[{{"type":"tool_result","tool_use_id":"toolu_1","content":"line 1\\nline 2","is_error":False}}]}}}}), flush=True)
print(json.dumps({{"type":"rate_limit_event","rate_limit_info":{{"status":"allowed","resetsAt":4000000000,"rateLimitType":"five_hour","unifiedWindows":{{"five_hour":{{"utilization":0.04,"resetsAt":4000000000,"status":"allowed"}},"seven_day":{{"utilization":0.12,"resetsAt":4000500000,"status":"allowed"}}}}}},"written_at":"2026-12-07T05:23:23Z"}}), flush=True)
print(json.dumps({{"duration_ms":2100,"num_turns":1,"total_cost_usd":0.03,"type":"result","subtype":"success","is_error":False,"session_id":sid,"result":"Fable CLI audit passed.\\n","permission_denials":[],"usage":{{"input_tokens":10,"cache_creation_input_tokens":1990,"cache_read_input_tokens":8000,"output_tokens":120,"output_tokens_details":{{"thinking_tokens":40}}}}}}), flush=True)
"""
        )

        tricky_prompt = '- Leading dash\n/slash-cmd\n中文 "quotes"\n'
        rec = self.store.propose(
            objective="Fable CLI live mock",
            prompt=tricky_prompt,
            work_dir=str(self.work_a),
            model="claude-fable-5-2",
            effort="high",
            sandbox="read-only",
            context_summary="",
            context_files=[],
            resume_session_id=None,
            gemini_model="Gemini 4 Neon",
            provider="claude_cli",
        )
        with patch.dict(os.environ, {"CODEX_MONITOR_CLAUDE_BIN": str(self.base / "nonexistent-claude")}):
            with self.assertRaises(FileNotFoundError):
                self.runner.approve(rec["dispatch_id"])
        self.assertEqual(self.store.record(rec["dispatch_id"])["status"], "pending_approval")

        dirty_env = {
            "CODEX_MONITOR_CLAUDE_BIN": str(mock_claude),
            "ANTHROPIC_API_KEY": "sk-ant-must-not-leak",
            "OPENAI_API_KEY": "sk-openai-must-not-leak",
            "ANTIGRAVITY_CSRF_TOKEN": "csrf-must-not-leak",
        }
        with patch.dict(os.environ, dirty_env):
            started = self.runner.approve(rec["dispatch_id"])
            self.assertEqual(started["status"], "running")
            for _ in range(100):
                cur = self.runner.reconcile(rec["dispatch_id"])
                if cur["status"] in store_module.TERMINAL:
                    break
                time.sleep(0.05)

        final_rec = self.store.index()["records"][rec["dispatch_id"]]
        self.assertEqual(final_rec["status"], "completed")
        self.assertEqual(final_rec["final_reply"], "Fable CLI audit passed.\n")
        self.assertEqual(final_rec["tool_count"], 1)
        self.assertEqual(final_rec["usage"]["input_tokens"], 10000)
        self.assertEqual(final_rec["usage"]["cached_input_tokens"], 8000)
        self.assertAlmostEqual(final_rec["usage"]["cache_hit_rate"], 80.0, places=1)
        self.assertEqual(final_rec["usage"]["reasoning_output_tokens"], 40)

        cap = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertEqual(cap["stdin"], tricky_prompt)
        self.assertIn("--permission-mode", cap["argv"])
        self.assertIn("dontAsk", cap["argv"])
        self.assertIn("Read,Grep,Glob,Bash", cap["argv"])
        self.assertEqual(cap["child_marker"], "1")
        for forbidden in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTIGRAVITY_CSRF_TOKEN", "TZ"):
            self.assertNotIn(forbidden, cap["env_keys"])

        # 3. Passive quota cache captured from rate_limit_event (0.04 -> 4% used / 96% remaining)
        q_snap = self.store.claude_cli_quota.read_cached()
        self.assertTrue(q_snap["available"])
        self.assertEqual(q_snap["primary"]["used_percent"], 4.0)
        self.assertEqual(q_snap["primary"]["remaining_percent"], 96.0)
        self.assertEqual(q_snap["secondary"]["used_percent"], 12.0)
        self.assertEqual(q_snap["secondary"]["remaining_percent"], 88.0)

        # 4. 0-token auth status refresh enriches plan_type to claude_pro without burning prompt quota
        with patch.dict(os.environ, {"CODEX_MONITOR_CLAUDE_BIN": str(mock_claude)}):
            refreshed = self.store.claude_cli_quota.refresh_live(force=True)
        self.assertEqual(refreshed["plan_type"], "claude_pro")
        self.assertTrue(refreshed["available"])

        # 5. Terminal truth table: model mismatch & empty denied response
        ev_mm = self.base / "cli-mm.events.jsonl"
        write_lines(ev_mm, [
            {"type": "system", "subtype": "init", "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "model": "claude-sonnet-5-5"},
            {"type": "result", "subtype": "success", "is_error": False, "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "result": "ok"},
        ])
        st_mm, r_mm, _, _, _ = classify_claude_cli_terminal(
            parse_claude_cli_events(ev_mm, include_full_response=True), 0, expected_model="claude-fable-5-2"
        )
        self.assertEqual((st_mm, r_mm), ("failed", "model_mismatch"))

        # 6. Python 3.9 wait_dispatch.py works on claude_cli namespace
        sys_py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
        w = subprocess.run(
            [sys_py, str(ROOT / "bin/wait_dispatch.py"), rec["dispatch_id"], "--timeout", "0"],
            env={**os.environ, "CODEX_MONITOR_LOG_DIR": str(self.store.log_dir), "CODEX_MONITOR_SESSIONS_DIR": str(self.store.sessions_dir)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(w.returncode, 0, w.stderr)
        out = json.loads(w.stdout)
        self.assertEqual(out["provider"], "claude_cli")
        self.assertEqual(out["status"], "completed")

    def test_7_tier_fullstack_and_cross_family_routing(self):
        from server.routing import recommend_route

        healthy_codex = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 85.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 75.0, "reset_expired": False},
        }
        healthy_claude = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 90.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 85.0, "reset_expired": False},
        }
        healthy_cli = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 95.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 92.0, "reset_expired": False},
        }

        # fullstack_refactor -> official Claude Fable 5.2 (workspace-write)
        r_ref = recommend_route(
            "fullstack_refactor",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_quota=healthy_cli,
            claude_cli_available=True,
        )
        self.assertEqual((r_ref["provider"], r_ref["model"], r_ref["sandbox"]), ("claude_cli", "claude-fable-5-2", "workspace-write"))

        # frontend_visual_debug -> official Claude Fable 5.2 (read-only)
        r_fe = recommend_route(
            "frontend_visual_debug",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_quota=healthy_cli,
            claude_cli_available=True,
        )
        self.assertEqual((r_fe["provider"], r_fe["model"], r_fe["sandbox"]), ("claude_cli", "claude-fable-5-2", "read-only"))

        # db_security_schema -> GPT-6.2 Astra (ultra)
        r_db = recommend_route(
            "db_security_schema",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_quota=healthy_cli,
            claude_cli_available=True,
        )
        self.assertEqual((r_db["provider"], r_db["model"], r_db["effort"]), ("codex", "gpt-6.2-astra", "ultra"))

        # Cross-family anti-self-audit: Claude-authored code audited by Codex!
        r_anti_c = recommend_route(
            "routine_audit",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_quota=healthy_cli,
            claude_cli_available=True,
            authored_by="claude",
        )
        self.assertEqual((r_anti_c["provider"], r_anti_c["model"]), ("codex", "gpt-6.2-astra"))

        # Cross-family anti-self-audit: Codex-authored code signed off by Claude Fable 5.2!
        r_anti_o = recommend_route(
            "final_signoff",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_quota=healthy_cli,
            claude_cli_available=True,
            authored_by="codex",
        )
        self.assertEqual((r_anti_o["provider"], r_anti_o["model"]), ("claude_cli", "claude-fable-5-2"))

    def test_claude_cli_audit_p0_p1_p2_closure_regressions(self):
        from server.claude_cli import build_claude_cli_env, build_claude_cli_launch_args, build_claude_cli_settings
        from server.events import classify_claude_cli_terminal, parse_claude_cli_events
        from server.quota import ClaudeCliQuota, parse_claude_cli_rate_limit
        from server.routing import recommend_route
        from server.server import create_server

        # P0-1 + P1-1..4 + P2 closure: Launch args enforce --restricted, --permission-prompts none,
        # --settings (disableAllHooks + OS sandbox + expanded sensitive denies + read-only work_dir denyWrite
        # + workspace-write .git & plugin self-protection + scoped allow rules + fail-closed work_dir=None),
        # UUID check on --resume, and fixed PATH + en_US.UTF-8 locale without artificial TZ override.
        with self.assertRaises(ValueError):
            build_claude_cli_settings("read-only", work_dir=None)
        with self.assertRaises(ValueError):
            build_claude_cli_settings("workspace-write", work_dir="")

        settings_obj = build_claude_cli_settings("read-only", work_dir=str(self.work_a), log_dir=str(self.store.log_dir))
        self.assertIs(settings_obj["disableAllHooks"], True)
        self.assertIs(settings_obj["sandbox"]["enabled"], True)
        self.assertIs(settings_obj["sandbox"]["failIfUnavailable"], True)
        self.assertIs(settings_obj["sandbox"]["allowUnsandboxedCommands"], False)
        self.assertIs(settings_obj["sandbox"]["autoAllowBashIfSandboxed"], True)
        self.assertEqual(settings_obj["sandbox"]["network"]["allowedDomains"], [])
        self.assertIs(settings_obj["sandbox"]["network"]["allowLocalBinding"], False)
        for cred in ("~/.ssh", "~/.gemini", "~/.config/gh", "~/.config/gcloud", "~/.netrc", "~/.kube", "~/.zsh_history", str(self.store.log_dir.resolve())):
            self.assertIn(cred, settings_obj["sandbox"]["filesystem"]["denyRead"])
        self.assertIn(str(self.work_a.resolve()), settings_obj["sandbox"]["filesystem"]["denyWrite"])
        self.assertEqual(settings_obj["permissions"]["allow"], ["Read(./**)", "Grep(./**)", "Glob(./**)", "Bash"])
        self.assertIn("Read(~/.ssh/**)", settings_obj["permissions"]["deny"])
        self.assertIn("Read(~/.codex/**)", settings_obj["permissions"]["deny"])
        self.assertIn("Read(~/.gemini/**)", settings_obj["permissions"]["deny"])
        self.assertIn("Bash(git push *)", settings_obj["permissions"]["deny"])
        self.assertIn("Bash(rm *)", settings_obj["permissions"]["deny"])
        self.assertEqual(settings_obj["permissions"]["additionalDirectories"], [])

        ww_settings = build_claude_cli_settings("workspace-write", work_dir=str(self.work_a), log_dir=str(self.store.log_dir))
        self.assertIs(ww_settings["sandbox"]["enabled"], True)
        self.assertIs(ww_settings["sandbox"]["allowUnsandboxedCommands"], False)
        self.assertNotIn(str(self.work_a.resolve()), ww_settings["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn(str(self.work_a.resolve() / ".git"), ww_settings["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn("Edit(.git/**)", ww_settings["permissions"]["deny"])
        self.assertIn("Write(.git/**)", ww_settings["permissions"]["deny"])
        self.assertIn("~/.ssh", ww_settings["sandbox"]["filesystem"]["denyWrite"])
        self.assertEqual(
            ww_settings["permissions"]["allow"],
            ["Read(./**)", "Grep(./**)", "Glob(./**)", "Edit(./**)", "Write(./**)", "Bash"],
        )
        self.assertIn("Bash(git push *)", ww_settings["permissions"]["deny"])
        self.assertNotIn("Bash(rm *)", ww_settings["permissions"]["deny"])

        # Plugin-root granular protection: `~/.gemini` stays in denyRead, ONLY work_dir is in allowRead,
        # antigravity-cli & config/config.json stay blocked, and monitor's own hooks/bin stay unwritable.
        gemini_plugin_dir = (Path.home() / ".gemini/config/plugins/sample-plugin").resolve()
        plugin_settings = build_claude_cli_settings("read-only", work_dir=str(gemini_plugin_dir))
        self.assertNotIn("Read(~/.gemini/**)", plugin_settings["permissions"]["deny"])
        self.assertIn("Read(~/.gemini/antigravity/**)", plugin_settings["permissions"]["deny"])
        self.assertIn("Read(~/.gemini/antigravity-cli/**)", plugin_settings["permissions"]["deny"])
        self.assertIn("Read(~/.gemini/config/config.json)", plugin_settings["permissions"]["deny"])
        self.assertIn("Read(~/.ssh/**)", plugin_settings["permissions"]["deny"])
        self.assertIn("~/.gemini", plugin_settings["sandbox"]["filesystem"]["denyRead"])
        self.assertEqual(plugin_settings["sandbox"]["filesystem"]["allowRead"], [str(gemini_plugin_dir)])
        self.assertIn("~/.ssh", plugin_settings["sandbox"]["filesystem"]["denyRead"])

        gemini_plugin_ww = build_claude_cli_settings("workspace-write", work_dir=str(gemini_plugin_dir))
        # P1-C: `~/.gemini` stays in denyRead (with allowRead=[work_dir]), but NOT in denyWrite
        # so workspace-write Bash (`npm run build`, `.pytest_cache`) works inside plugin dirs!
        self.assertIn("~/.gemini", gemini_plugin_ww["sandbox"]["filesystem"]["denyRead"])
        self.assertNotIn("~/.gemini", gemini_plugin_ww["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn("~/.gemini/antigravity-cli", gemini_plugin_ww["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn("~/.gemini/config/config.json", gemini_plugin_ww["sandbox"]["filesystem"]["denyWrite"])

        plugin_ww = build_claude_cli_settings("workspace-write", work_dir=str(ROOT))
        self.assertIn(str(ROOT.resolve() / ".git"), plugin_ww["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn(str(ROOT.resolve() / "hooks.json"), plugin_ww["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn(str(ROOT.resolve() / "bin"), plugin_ww["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn("Write(hooks.json)", plugin_ww["permissions"]["deny"])
        self.assertIn("Edit(bin/**)", plugin_ww["permissions"]["deny"])
        # P2-c: Ancestor work_dir (plugins parent) still protects codex-monitor hooks/bin.
        ancestor_ww = build_claude_cli_settings("workspace-write", work_dir=str(ROOT.parent))
        self.assertIn(str(ROOT.resolve() / "hooks.json"), ancestor_ww["sandbox"]["filesystem"]["denyWrite"])
        self.assertIn(f"Write({ROOT.name}/hooks.json)", ancestor_ww["permissions"]["deny"])

        fake_bin = self._write_mock_claude_cli("import sys; sys.exit(0)\n")
        fake_settings = self.base / "s.json"
        fake_settings.write_text("{}", encoding="utf-8")
        with patch.dict(os.environ, {"CODEX_MONITOR_CLAUDE_BIN": str(fake_bin)}):
            argv = build_claude_cli_launch_args(
                model="claude-fable-5-2",
                effort="high",
                sandbox="read-only",
                settings_file=fake_settings,
            )
            self.assertIn("--restricted", argv)
            self.assertIn("--permission-prompts", argv)
            self.assertIn("none", argv)
            self.assertIn("--settings", argv)
            self.assertIn("dontAsk", argv)
            self.assertIn("Read,Grep,Glob,Bash", argv)
            argv_ww = build_claude_cli_launch_args(
                model="claude-fable-5-2",
                effort="high",
                sandbox="workspace-write",
                settings_file=fake_settings,
            )
            self.assertIn("acceptEdits", argv_ww)
            self.assertIn("Read,Grep,Glob,Edit,Write,Bash", argv_ww)
            with self.assertRaises(ValueError):
                build_claude_cli_launch_args(
                    model="claude-fable-5-2",
                    effort="high",
                    sandbox="read-only",
                    resume_session_id="--dangerously-skip-permissions",
                )

        clean_env = build_claude_cli_env(
            {"HOME": str(self.base), "PATH": "/evil/bin:/usr/bin", "LANG": "zh_CN.UTF-8", "ANTHROPIC_API_KEY": "sk-bad"},
            claude_bin=str(fake_bin),
            sandbox="read-only",
        )
        self.assertEqual(clean_env["LANG"], "en_US.UTF-8")
        self.assertEqual(clean_env["LC_ALL"], "en_US.UTF-8")
        self.assertEqual(clean_env["DISABLE_AUTOUPDATER"], "1")
        self.assertEqual(clean_env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertNotIn("TZ", clean_env)
        self.assertNotIn("/evil/bin", clean_env["PATH"])
        self.assertNotIn("ANTHROPIC_API_KEY", clean_env)
        ww_env = build_claude_cli_env(
            {"HOME": str(self.base)},
            claude_bin=str(fake_bin),
            sandbox="workspace-write",
        )
        self.assertNotIn("PYTHONDONTWRITEBYTECODE", ww_env)
        self.assertNotIn("TZ", ww_env)

        # Bash tool calls in claude_cli stream-json: normal ok, real exit code parsing,
        # permission-denial None exit_code, duplicate tool_use_id dedup, non-string command fallback,
        # run_in_background warning, and dangling in_progress sweep on terminal result.
        ev_bash = self.base / "cli-bash.events.jsonl"
        write_lines(ev_bash, [
            {"type": "system", "subtype": "init", "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "model": "claude-opus-5-5"},
            {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [
                {"type": "tool_use", "id": "toolu_bash_1", "name": "Bash", "input": {"command": "python3 -m unittest"}},
                {"type": "tool_use", "id": "toolu_bash_1", "name": "Bash", "input": {"command": "python3 -m unittest"}},
                {"type": "tool_use", "id": "toolu_bash_2", "name": "Bash", "input": {"command": "pytest -q"}},
                {"type": "tool_use", "id": "toolu_bash_3", "name": "Bash", "input": {"command": 123, "description": "Check denied cmd"}},
                {"type": "tool_use", "id": "toolu_bash_4", "name": "Bash", "input": {"command": "sleep 1", "run_in_background": True}},
            ]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_bash_1", "content": "Ran 1 test in 0.001s\nOK", "is_error": False},
                {"type": "tool_result", "tool_use_id": "toolu_bash_2", "content": "Exit code 2\nFAILED test_x", "is_error": True},
                {"type": "tool_result", "tool_use_id": "toolu_bash_3", "content": "Permission to run command has been denied.", "is_error": True},
            ]}},
            {"type": "result", "subtype": "success", "is_error": False, "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "result": "Tests inspected."},
        ])
        p_bash = parse_claude_cli_events(ev_bash, include_full_response=True)
        self.assertEqual(p_bash["command_count"], 4)
        self.assertEqual(p_bash["tool_count"], 0)
        cmd_steps = {s["id"]: s for s in p_bash["steps"] if s.get("kind") == "command"}
        self.assertEqual(len(cmd_steps), 4)
        self.assertEqual((cmd_steps["toolu_bash_1"]["status"], cmd_steps["toolu_bash_1"]["exit_code"]), ("completed", 0))
        self.assertEqual((cmd_steps["toolu_bash_2"]["status"], cmd_steps["toolu_bash_2"]["exit_code"]), ("failed", 2))
        self.assertEqual((cmd_steps["toolu_bash_3"]["command"], cmd_steps["toolu_bash_3"]["exit_code"]), ("Check denied cmd", None))
        # Unmatched tool_use swept to failed on terminal result.
        self.assertEqual((cmd_steps["toolu_bash_4"]["status"], cmd_steps["toolu_bash_4"]["exit_code"]), ("failed", None))
        self.assertTrue(any("run_in_background" in w for w in p_bash["warnings"]))

        # MAX_STEPS truncation emits warning and keeps step count bounded.
        ev_many = self.base / "cli-many.events.jsonl"
        many_blocks = [{"type": "tool_use", "id": f"t_{i}", "name": "Read", "input": {"file_path": f"f{i}.py"}} for i in range(410)]
        write_lines(ev_many, [
            {"type": "system", "subtype": "init", "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "model": "claude-opus-5-5"},
            {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": many_blocks}},
            {"type": "result", "subtype": "success", "is_error": False, "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "result": "Done"},
        ])
        p_many = parse_claude_cli_events(ev_many, include_full_response=True)
        self.assertLessEqual(len(p_many["steps"]), 400)
        self.assertTrue(any("超过" in w and "截断" in w for w in p_many["warnings"]))

        # P1-1: claude auth status uses DEVNULL stdin, process-group kill on timeout, and failure cooldown.
        hanging_claude = self._write_mock_claude_cli(
            "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)\n"
        )
        cq = ClaudeCliQuota(self.store.data_dir, timeout=0.35)
        with patch.dict(os.environ, {"CODEX_MONITOR_CLAUDE_BIN": str(hanging_claude)}):
            t0 = time.monotonic()
            r_to = cq.refresh_live(force=True)
            self.assertLess(time.monotonic() - t0, 3.0)
            self.assertIn("超时", r_to["error"])
            # Cooldown returns cached error immediately without re-spawning when force=False.
            t1 = time.monotonic()
            r_cd = cq.refresh_live(force=False)
            self.assertLess(time.monotonic() - t1, 0.2)
            self.assertEqual(r_cd["error"], r_to["error"])

        # P1-2: Cross-family routing guards on all 4 previously-leaking branches.
        healthy_codex = {"available": True, "primary": {"window_minutes": 300, "remaining_percent": 80.0, "reset_expired": False}, "secondary": {"window_minutes": 10080, "remaining_percent": 75.0, "reset_expired": False}}
        exhausted_codex = {"available": True, "primary": {"window_minutes": 300, "remaining_percent": 0.0, "reset_expired": False}, "secondary": {"window_minutes": 10080, "remaining_percent": 0.0, "reset_expired": False}}
        healthy_claude = {"available": True, "primary": {"window_minutes": 300, "remaining_percent": 90.0, "reset_expired": False}, "secondary": {"window_minutes": 10080, "remaining_percent": 85.0, "reset_expired": False}}

        r_cr = recommend_route(
            "closure_reaudit",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            authored_by="codex",
            resume_session_id="11111111-2222-3333-4444-555555555555",
            resume_provider="codex",
        )
        self.assertEqual(r_cr["provider"], "claude_agy")
        self.assertTrue(r_cr["clear_resume"])

        r_fs_ex = recommend_route(
            "final_signoff",
            codex_quota=exhausted_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_available=True,
            authored_by="claude",
        )
        self.assertEqual(r_fs_ex["provider"], "codex")
        self.assertTrue(bool(r_fs_ex["advisory"]))

        r_db_ex = recommend_route(
            "db_security_schema",
            codex_quota=exhausted_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_available=True,
            authored_by="claude",
        )
        self.assertEqual(r_db_ex["provider"], "codex")
        self.assertTrue(bool(r_db_ex["advisory"]))

        r_fe_c = recommend_route(
            "frontend_visual_debug",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_available=True,
            authored_by="claude",
        )
        self.assertEqual(r_fe_c["provider"], "codex")

        # P1-3: Failed / model_mismatch runs NEVER leak text into final_reply or last_message.
        ev_err = self.base / "cli-err.events.jsonl"
        write_lines(ev_err, [
            {"type": "system", "subtype": "init", "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "model": "claude-fable-5-2"},
            {"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "result": "SECRET ERROR TEXT"},
        ])
        p_err = parse_claude_cli_events(ev_err, include_full_response=True)
        self.assertEqual(p_err["last_message"], "")
        self.assertEqual(p_err["final_reply"], "")
        # Early non-zero exit with no init/result surfaces stderr instead of model_mismatch.
        ev_empty = self.base / "cli-crash.events.jsonl"
        ev_empty.write_text("", encoding="utf-8")
        st_c, reason_c, msg_c, _, _ = classify_claude_cli_terminal(
            parse_claude_cli_events(ev_empty, include_full_response=True),
            2,
            stderr_text="unknown option '--foo'",
            expected_model="claude-fable-5-2",
        )
        self.assertEqual((st_c, reason_c), ("failed", "nonzero_exit"))
        self.assertIn("unknown option", msg_c)
        # Suffixed model like claude-opus-5-5[1m] matches claude-opus-5-5.
        ev_1m = self.base / "cli-1m.events.jsonl"
        write_lines(ev_1m, [
            {"type": "system", "subtype": "init", "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "model": "claude-opus-5-5[1m]"},
            {"type": "result", "subtype": "success", "is_error": False, "session_id": "66666666-7777-7888-8999-aaaaaaaaaaaa", "result": "OK"},
        ])
        st_1m, _, _, _, _ = classify_claude_cli_terminal(
            parse_claude_cli_events(ev_1m, include_full_response=True), 0, expected_model="claude-opus-5-5"
        )
        self.assertEqual(st_1m, "completed")

        # P1-4: Per-window merge + monotonic captured_at + allowed_warning.
        cq2 = ClaudeCliQuota(self.base / "quota-merge")
        now_ts = time.time()
        cq2.update_from_rate_limit_event(
            {"status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.25, "resetsAt": int(now_ts) + 3600},
            captured_at=iso(now_ts - 10),
            now=now_ts,
        )
        merged = cq2.update_from_rate_limit_event(
            {"status": "allowed", "rateLimitType": "seven_day", "utilization": 0.15, "resetsAt": int(now_ts) + 86400},
            captured_at=iso(now_ts - 5),
            now=now_ts,
        )
        self.assertEqual(merged["primary"]["used_percent"], 25.0)
        self.assertEqual(merged["secondary"]["used_percent"], 15.0)
        # Older timestamp must NOT clobber newer cache.
        kept = cq2.update_from_rate_limit_event(
            {"status": "allowed", "rateLimitType": "five_hour", "utilization": 0.99, "resetsAt": int(now_ts) + 3600},
            captured_at=iso(now_ts - 600),
            now=now_ts,
        )
        self.assertEqual(kept["primary"]["used_percent"], 25.0)
        aw = parse_claude_cli_rate_limit({"status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.8}, now=now_ts)
        self.assertTrue(aw["ordinary_usage_allowed"])

        # P2: Explicit sandbox="read-only" is NOT silently upgraded on fullstack_refactor,
        # and CJK prompt adds non-blocking English reminder on claude_cli.
        mcp = create_server(self.store)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        with patch("server.server.claude_cli_available", return_value=True):
            res_ro = asyncio.run(tools["propose_codex_dispatch"](
                objective="Explicit RO",
                prompt="Inspect files in English only.",
                work_dir=str(self.work_a),
                sandbox="read-only",
                task_tier="fullstack_refactor",
            ))
            self.assertEqual(self.store.record(res_ro.structuredContent["dispatch_id"])["sandbox"], "read-only")
            res_cjk = asyncio.run(tools["propose_codex_dispatch"](
                objective="CJK check",
                prompt="请检查这个文件",
                work_dir=str(self.work_a),
                provider="claude_cli",
                task_tier="routine_audit",
            ))
            self.assertEqual(res_cjk.structuredContent["model"], "claude-fable-5-2")
            self.assertIn("纯英文", res_cjk.structuredContent["routing_reason"])

        # Round-2 polish checks: frontend_visual_debug same-family advisory, Codex ordinary_usage_allowed=False,
        # expired sticky block clearing, and advisory surfacing on propose_codex_dispatch.
        r_fe_fb = recommend_route(
            "frontend_visual_debug",
            codex_quota=healthy_codex,
            claude_available=False,
            claude_cli_available=False,
            authored_by="codex",
        )
        self.assertTrue(bool(r_fe_fb["advisory"]))
        blocked_codex = dict(healthy_codex, ordinary_usage_allowed=False)
        r_cb = recommend_route(
            "final_signoff",
            codex_quota=blocked_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_available=True,
        )
        self.assertEqual(r_cb["provider"], "claude_cli")
        cq_exp = ClaudeCliQuota(self.base / "quota-sticky-exp")
        cq_exp.update_from_rate_limit_event(
            {"status": "rejected", "rateLimitType": "five_hour", "utilization": 1.0, "resetsAt": int(now_ts) - 10},
            captured_at=iso(now_ts - 100),
            now=now_ts,
        )
        self.assertIsNone(cq_exp.read_cached(now=now_ts)["ordinary_usage_allowed"])
        # When Codex is exhausted and authored_by="claude" with no healthy Gemini fallback,
        # P1-5 refuses creating a doomed card; when Gemini is healthy, Carbon takes over with an advisory.
        with patch.object(self.store.quota, "read_cached_or_rollout", return_value=exhausted_codex), \
             patch.object(self.store.gemini_quota, "read_cached", return_value={"available": False}), \
             patch.object(self.store.gemini_quota, "refresh_live", return_value={"available": False}), \
             patch("server.server.agy_available", return_value=True), \
             patch("server.server.claude_cli_available", return_value=True):
            with self.assertRaisesRegex(ValueError, "人工复核"):
                asyncio.run(tools["propose_codex_dispatch"](
                    objective="Advisory check",
                    prompt="Verify security policy.",
                    work_dir=str(self.work_a),
                    task_tier="final_signoff",
                    authored_by="claude",
                ))
        with patch.object(self.store.quota, "read_cached_or_rollout", return_value=exhausted_codex), \
             patch("server.server.agy_available", return_value=False), \
             patch("server.server.claude_cli_available", return_value=True):
            res_adv = asyncio.run(tools["propose_codex_dispatch"](
                objective="Advisory check",
                prompt="Build bounded heavy module.",
                work_dir=str(self.work_a),
                task_tier="heavy_impl",
            ))
            self.assertIn("提醒：", res_adv.structuredContent["routing_reason"])

        # Offer bar explicit provider override & Agy 429 automatic circuit breaker (P1-B)
        # + Official Claude CLI primary priority over small-capacity Google Claude pool.
        with patch.object(self.store.claude_quota, "read_cached", return_value=healthy_claude), \
             patch("server.server.agy_available", return_value=True), \
             patch("server.server.claude_cli_available", return_value=True):
            offer_pin = asyncio.run(tools["offer_dispatch_prompt"](
                summary="Use native Claude CLI for review",
                task_tier="routine_audit",
                work_dir=str(self.work_a),
                authored_by="gemini",
                provider="claude_cli",
            ))
            self.assertEqual(offer_pin.structuredContent["provider"], "claude_cli")
            self.assertEqual(offer_pin.structuredContent["model"], "claude-opus-5-5")
            self.assertEqual(offer_pin.structuredContent["advisory"], "")
            self.assertIn("已按指定选用 Claude Code", offer_pin.structuredContent["routing_reason"])

        # Official Claude CLI is preferred FIRST over Google Claude on routine_audit & closure_reaudit,
        # and Google Claude at 25% remaining is guarded as tight (<35% weekly / <30% 5h).
        r_pref = recommend_route(
            "routine_audit",
            codex_quota=healthy_codex,
            claude_quota=healthy_claude,
            claude_available=True,
            claude_cli_available=True,
            authored_by="gemini",
        )
        self.assertEqual((r_pref["provider"], r_pref["model"]), ("claude_cli", "claude-opus-5-5"))
        low_google = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 25.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 25.0, "reset_expired": False},
        }
        r_low_g = recommend_route(
            "routine_audit",
            codex_quota=healthy_codex,
            claude_quota=low_google,
            claude_available=True,
            claude_cli_available=False,
            authored_by="gemini",
        )
        self.assertFalse(r_low_g["claude_available"])
        self.assertEqual(r_low_g["provider"], "codex")

        from server.quota import AgyQuota, _normalize_agy_cached
        aq = AgyQuota(self.base / "agy-429-test")
        t_now = time.time()
        # Seed a normal two-window cache where weekly reset is 5 days away (P1-B regression).
        aq.data_dir.mkdir(parents=True, exist_ok=True)
        aq.path.write_text(
            json.dumps({
                "available": True,
                "provider": "claude_agy",
                "source": "live_cli",
                "plan_type": "google_subscription",
                "limit_id": "claude_and_gpt",
                "primary": {"window_minutes": 300, "remaining_percent": 40.0, "resets_at": int(t_now + 3600), "reset_state": "scheduled"},
                "secondary": {"window_minutes": 10080, "remaining_percent": 50.0, "resets_at": int(t_now + 5 * 86400), "reset_state": "scheduled"},
                "captured_at": iso(t_now - 60),
            }),
            encoding="utf-8",
        )
        # Non-429 generic text must NOT trigger a 429 block.
        self.assertIsNone(aq.record_rate_limit_error("Your local test mentioned rate limit in a docstring", now=t_now))
        # Short 30-minute 429 blocks at +10m and unblocks cleanly at +31m despite 5-day weekly window!
        rl_short = aq.record_rate_limit_error(
            "RESOURCE_EXHAUSTED (code 429): Third-party quota reached. Resets in 30m.",
            now=t_now,
        )
        self.assertIsNotNone(rl_short)
        self.assertIs(rl_short["ordinary_usage_allowed"], False)
        still_blocked = _normalize_agy_cached(rl_short, t_now + 10 * 60)
        self.assertIs(still_blocked["ordinary_usage_allowed"], False)
        r_after_429 = recommend_route(
            "routine_audit",
            codex_quota=healthy_codex,
            claude_quota=still_blocked,
            claude_available=True,
            claude_cli_available=True,
            authored_by="gemini",
        )
        self.assertEqual(r_after_429["provider"], "claude_cli")
        unblocked = _normalize_agy_cached(rl_short, t_now + 31 * 60)
        self.assertIsNone(unblocked["ordinary_usage_allowed"])

    def test_gemini_agy_phase1_dual_pool_routing_guards_and_lifecycle(self):
        import textwrap
        from server.claude_agy import PROVIDER_GEMINI_AGY, validate_gemini_options
        from server.quota import (
            AgyQuota,
            GeminiAgyQuota,
            parse_agy_usage_json_groups,
            parse_agy_usage_text_groups,
        )
        from server.routing import (
            compute_gemini_weekly_floor,
            gemini_quota_admissible,
            is_audit_tier,
            normalize_authors,
            normalize_task_tier,
            recommend_route,
        )
        from server.server import create_server

        # 1. Per-model effort validation + Phase 1 read-only enforcement + Codex slug guard
        self.assertEqual(
            validate_gemini_options("gemini-4-carbon", "high", "read-only", False),
            ("gemini-4-carbon", "high", "gemini-4-carbon-high"),
        )
        self.assertEqual(
            validate_gemini_options("gemini-4-hydrogen", "xhigh", "read-only", False),
            ("gemini-4-hydrogen", "xhigh", "gemini-4-hydrogen-xhigh"),
        )
        with self.assertRaises(ValueError):
            validate_gemini_options("gemini-4-carbon", "xhigh", "read-only", False)
        with self.assertRaises(ValueError):
            validate_gemini_options("gemini-4-carbon", "high", "workspace-write", False)
        with self.assertRaises(ValueError):
            store_module.validate_options("gemini-4-carbon", "high", "read-only", False, provider="codex")

        # 2. Dual-pool parser (both JSON and text, including weekly-only Gemini bucket) + isolated 429s
        now_ts = time.time()
        stamp = iso(now_ts)
        reset_5h = iso(now_ts + 4 * 3600)
        reset_7d = iso(now_ts + 5 * 86400)
        dual_json = json.dumps({
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.58, "reset_time": reset_7d},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.97, "reset_time": reset_5h},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.0, "reset_time": reset_7d},
                                {"id": "3p-5h", "window": "5h", "disabled": True, "remaining_fraction": 0.57, "reset_time": ""},
                            ],
                        },
                    ]
                },
            }
        })
        groups = parse_agy_usage_json_groups(dual_json, stamp, now_ts)
        self.assertIsNotNone(groups["gemini_agy"])
        self.assertIsNotNone(groups["claude_agy"])
        self.assertEqual(groups["gemini_agy"]["limit_id"], "gemini")
        self.assertEqual(groups["gemini_agy"]["primary"]["remaining_percent"], 97.0)
        self.assertEqual(groups["gemini_agy"]["secondary"]["remaining_percent"], 58.0)

        weekly_only_json = json.dumps({
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.72, "reset_time": reset_7d},
                            ],
                        }
                    ]
                }
            }
        })
        w_groups = parse_agy_usage_json_groups(weekly_only_json, stamp, now_ts)
        self.assertIsNotNone(w_groups["gemini_agy"])
        self.assertEqual(w_groups["gemini_agy"]["primary"]["window_minutes"], 10080)

        dual_text = (
            "Gemini Models\tWeekly Limit Remaining\t58%\t2026-12-12T22:12:20Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t97%\t2026-12-08T03:58:22Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t0%\t2026-12-10T03:48:37Z\n"
        )
        t_groups = parse_agy_usage_text_groups(dual_text, stamp, now_ts)
        self.assertEqual(t_groups["gemini_agy"]["secondary"]["remaining_percent"], 58.0)
        self.assertEqual(t_groups["claude_agy"]["primary"]["remaining_percent"], 0.0)

        # Isolated 429 block: Gemini 429 must NEVER block claude_agy!
        qdir = self.base / "dual-pool-429"
        qdir.mkdir(parents=True, exist_ok=True)
        cq = AgyQuota(qdir)
        gq = GeminiAgyQuota(qdir, sibling=cq)
        cq.sibling = gq
        gq.record_rate_limit_error("RESOURCE_EXHAUSTED (code 429): quota reached. Resets in 20m.", now=now_ts)
        self.assertIs(gq.read_cached()["ordinary_usage_allowed"], False)
        self.assertFalse(cq.read_cached()["available"])

        # 3. Dynamic time-scaled weekly floor & admissibility
        self.assertEqual(compute_gemini_weekly_floor(now_ts + 7 * 86400, now_ts), 35.0)
        self.assertEqual(compute_gemini_weekly_floor(now_ts + 3.5 * 86400, now_ts), 22.5)
        self.assertEqual(compute_gemini_weekly_floor(now_ts + 0.5 * 86400, now_ts), 11.8)
        self.assertEqual(compute_gemini_weekly_floor(None, now_ts), 35.0)

        end_of_week_gem = {
            "available": True,
            "provider": "gemini_agy",
            "primary": {"window_minutes": 300, "remaining_percent": 60.0, "resets_at": int(now_ts + 3600), "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 20.0, "resets_at": int(now_ts + 0.5 * 86400), "reset_expired": False},
            "stale": False,
        }
        # 20% weekly is admissible near end of week (floor ~11.8%), rejected at start of week (floor 35%)!
        self.assertTrue(gemini_quota_admissible(end_of_week_gem, now=now_ts)[0])
        start_of_week_gem = dict(
            end_of_week_gem,
            secondary={"window_minutes": 10080, "remaining_percent": 20.0, "resets_at": int(now_ts + 6.9 * 86400), "reset_expired": False},
        )
        self.assertFalse(gemini_quota_admissible(start_of_week_gem, now=now_ts)[0])
        # Stale check fails when require_fresh=True
        stale_gem = dict(end_of_week_gem, stale=True)
        self.assertFalse(gemini_quota_admissible(stale_gem, now=now_ts, require_fresh=True)[0])

        # 4. 4-engine x 7-tier routing, legacy aliases, family sets, and Carbon priority
        self.assertEqual(normalize_task_tier("db_security_schema"), "critical_review")
        self.assertEqual(normalize_task_tier("final_signoff"), "critical_review")
        self.assertFalse(is_audit_tier("carbon_deep_dive"))
        self.assertTrue(is_audit_tier("critical_review"))
        self.assertEqual(normalize_authors("gemini, claude_cli"), ("claude", "gemini"))

        healthy_gem = {
            "available": True,
            "provider": "gemini_agy",
            "primary": {"window_minutes": 300, "remaining_percent": 95.0, "resets_at": int(now_ts + 4 * 3600), "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 60.0, "resets_at": int(now_ts + 4 * 86400), "reset_expired": False},
            "stale": False,
        }
        tight_codex = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 10.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 5.0, "reset_expired": False},
        }
        exhausted_codex = {
            "available": True,
            "ordinary_usage_allowed": False,
            "primary": {"window_minutes": 300, "remaining_percent": 0.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 0.0, "reset_expired": False},
        }
        # carbon_deep_dive routes to Gemini 4 Carbon when healthy
        r_cd = recommend_route(
            "carbon_deep_dive",
            codex_quota=tight_codex,
            gemini_quota=healthy_gem,
            gemini_available=True,
            claude_available=False,
            claude_cli_available=False,
            now=now_ts,
        )
        self.assertEqual((r_cd["provider"], r_cd["model"], r_cd["sandbox"]), ("gemini_agy", "gemini-4-carbon", "read-only"))
        self.assertFalse(r_cd["requires_independent_review"])

        # Claude-authored code + tight Codex -> Carbon takes over ahead of tight Codex!
        r_relief = recommend_route(
            "routine_audit",
            codex_quota=tight_codex,
            gemini_quota=healthy_gem,
            gemini_available=True,
            claude_available=False,
            claude_cli_available=False,
            authored_by="claude",
            now=now_ts,
        )
        self.assertEqual((r_relief["provider"], r_relief["model"]), ("gemini_agy", "gemini-4-carbon"))
        self.assertTrue(r_relief["independent_reviewer_available"])

        # Gemini-authored code MUST exclude Carbon even when Codex & Claude are unavailable!
        r_no_indep = recommend_route(
            "critical_review",
            codex_quota=exhausted_codex,
            gemini_quota=healthy_gem,
            gemini_available=True,
            claude_available=False,
            claude_cli_available=False,
            authored_by="gemini",
            now=now_ts,
        )
        self.assertFalse(r_no_indep["independent_reviewer_available"])
        self.assertNotEqual(r_no_indep["provider"], "gemini_agy")

        # Mixed authorship ("claude,gemini") excludes both Claude and Gemini
        r_mixed = recommend_route(
            "routine_audit",
            codex_quota=tight_codex,
            gemini_quota=healthy_gem,
            gemini_available=True,
            claude_available=False,
            claude_cli_available=False,
            authored_by="claude,gemini",
            now=now_ts,
        )
        self.assertEqual(r_mixed["provider"], "codex")

        # 5. End-to-end fake agy lifecycle: persisted authored_by block on approve,
        #    live quota delta, concurrency cap, forbidden-tool tripwire, and in-run 5h kill!
        fake_agy = self.base / "fake-agy-gemini.py"
        state_file = self.base / "fake-agy-state.json"
        state_file.write_text(json.dumps({"rem_5h": 0.90, "rem_7d": 0.65, "sleep": 0.0, "forbidden": False}), encoding="utf-8")
        fake_agy.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json, os, sys, time
                state_path = {str(state_file)!r}
                st = json.loads(open(state_path, encoding="utf-8").read())
                if len(sys.argv) >= 2 and sys.argv[1] == "usage":
                    now_s = time.time()
                    from datetime import datetime, timezone
                    r5 = datetime.fromtimestamp(now_s + 4 * 3600, timezone.utc).isoformat()
                    r7 = datetime.fromtimestamp(now_s + 4 * 86400, timezone.utc).isoformat()
                    payload = {{
                        "command": {{
                            "name": "usage",
                            "data": {{
                                "groups": [
                                    {{"name": "Gemini Models", "buckets": [
                                        {{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": st["rem_7d"], "reset_time": r7}},
                                        {{"id": "gemini-5h", "window": "5h", "remaining_fraction": st["rem_5h"], "reset_time": r5}},
                                    ]}},
                                    {{"name": "Claude and GPT models", "buckets": [
                                        {{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.80, "reset_time": r7}},
                                        {{"id": "3p-5h", "window": "5h", "remaining_fraction": 0.85, "reset_time": r5}},
                                    ]}},
                                ]
                            }}
                        }}
                    }}
                    print(json.dumps(payload), flush=True)
                    sys.exit(0)
                model = sys.argv[sys.argv.index("--model") + 1]
                _ = sys.stdin.readline()
                tid = "99999999-8888-7777-6666-555555555555"
                print(json.dumps({{"event": "init", "conversation_id": tid, "init": {{"model": model, "cwd": os.getcwd()}}}}), flush=True)
                if st.get("forbidden"):
                    print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "invoke_subagent"}}}}), flush=True)
                    time.sleep(5)
                if st.get("sleep", 0) > 0:
                    # Drop 5h quota below 15% mid-run so the watcher triggers kill switch!
                    st["rem_5h"] = 0.10
                    open(state_path, "w", encoding="utf-8").write(json.dumps(st))
                    time.sleep(st["sleep"])
                # Simulate 2% 5h draw on normal completion
                st["rem_5h"] = max(0.0, st["rem_5h"] - 0.02)
                open(state_path, "w", encoding="utf-8").write(json.dumps(st))
                print(json.dumps({{"event": "result", "result": {{"conversation_id": tid, "status": "SUCCESS", "response": "Carbon verified OK", "usage": {{"input_tokens": 1200, "cache_read_tokens": 800, "output_tokens": 300}}}}}}), flush=True)
                """
            ),
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

        with patch.dict(
            os.environ,
            {
                "CODEX_MONITOR_AGY_BIN": str(fake_agy),
                "CODEX_MONITOR_GEMINI_POLL_SECONDS": "0.15",
                "CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK": "0",
            },
        ):
            # 5a. Persisted authored_by enforcement blocks switching an audit card onto a same-family provider!
            mcp = create_server(self.store)
            tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
            audit_prop = asyncio.run(tools["propose_codex_dispatch"](
                objective="Audit Gemini code",
                prompt="Please inspect routing logic.",
                work_dir=str(self.work_a),
                task_tier="routine_audit",
                authored_by="gemini",
                provider="codex",
                model="gpt-6.2-astra",
            ))
            audit_id = audit_prop.structuredContent["dispatch_id"]
            with self.assertRaisesRegex(ValueError, "跨家族防自审拦截"):
                self.runner.approve(audit_id, provider="gemini_agy", model="gemini-4-carbon", effort="high", sandbox="read-only")

            # 5b. Normal Carbon deep_dive completes, records quota_delta, and refreshes sibling claude_quota!
            rec_ok = self.store.propose(
                "Carbon deep diagnosis",
                "Trace root cause of stale snapshot.",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
                task_tier="carbon_deep_dive",
                authored_by="gemini",
            )
            self.runner.approve(rec_ok["dispatch_id"])
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                cur = self.store.record(rec_ok["dispatch_id"])
                if cur["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            cur = self.store.record(rec_ok["dispatch_id"])
            self.assertEqual(cur["status"], "completed", cur)
            self.assertEqual(cur["quota_delta"]["used_5h_delta"], 2.0)
            self.assertTrue(self.store.claude_quota.read_cached()["available"])

            # 5c. In-run 5h kill switch terminates runaway Gemini run when 5h drops < 15%!
            state_file.write_text(json.dumps({"rem_5h": 0.40, "rem_7d": 0.65, "sleep": 6.0, "forbidden": False}), encoding="utf-8")
            rec_kill = self.store.propose(
                "Runaway Carbon test",
                "Long loop",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
                task_tier="carbon_deep_dive",
            )
            self.runner.approve(rec_kill["dispatch_id"])
            # Concurrency cap while rec_kill is running: a second Gemini launch must be rejected!
            rec_conc = self.store.propose(
                "Second concurrent Carbon",
                "Should be blocked",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
            )
            with self.assertRaisesRegex(ValueError, "最多运行 1 个 Gemini"):
                self.runner.approve(rec_conc["dispatch_id"])
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                cur_k = self.store.record(rec_kill["dispatch_id"])
                if cur_k["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            cur_k = self.store.record(rec_kill["dispatch_id"])
            self.assertEqual(cur_k["status"], "failed")
            self.assertEqual(cur_k["failure_reason"], "gemini_quota_guard_kill")

            # 5d. Launch-time quota re-check blocks launch when 5h < 25% (now at 10%!)
            with self.assertRaisesRegex(ValueError, "Gemini 额度保护熔断"):
                self.runner.approve(rec_conc["dispatch_id"])

            # 5e. Forbidden-tool tripwire catches invoke_subagent on gemini_agy!
            state_file.write_text(json.dumps({"rem_5h": 0.85, "rem_7d": 0.65, "sleep": 0.0, "forbidden": True}), encoding="utf-8")
            rec_forb = self.store.propose(
                "Forbidden tool Carbon",
                "Try forbidden tool",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
            )
            self.runner.approve(rec_forb["dispatch_id"])
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                cur_f = self.store.record(rec_forb["dispatch_id"])
                if cur_f["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            cur_f = self.store.record(rec_forb["dispatch_id"])
            self.assertEqual(cur_f["status"], "failed")
            self.assertEqual(cur_f["failure_reason"], "forbidden_tool")

    def test_phase1_claude_audit_p0_p1_p2_closure(self):
        import textwrap
        from server.claude_agy import PROVIDER_GEMINI_AGY
        from server.routing import AUDIT_TIERS, _extract_windows, recommend_route, resolve_audit_policy
        from server.runner import _compute_quota_delta
        from server.server import create_server

        now_ts = time.time()
        healthy_gem = {
            "available": True,
            "provider": "gemini_agy",
            "primary": {"window_minutes": 300, "remaining_percent": 95.0, "resets_at": int(now_ts + 4 * 3600), "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 65.0, "resets_at": int(now_ts + 4 * 86400), "reset_expired": False},
            "captured_at": iso(now_ts),
            "stale": False,
        }
        tight_codex = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 10.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 5.0, "reset_expired": False},
        }
        exhausted_codex = {
            "available": True,
            "ordinary_usage_allowed": False,
            "primary": {"window_minutes": 300, "remaining_percent": 0.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 0.0, "reset_expired": False},
        }
        tight_cli = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 5.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 5.0, "reset_expired": False},
        }
        healthy_cli = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 90.0, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 90.0, "reset_expired": False},
        }

        # P0-1: Missing authored_by on ALL 4 review tiers conservatively assumes ("gemini",)
        # so Carbon NEVER self-audits main-chat Neon code even when Codex & Claude are tight!
        for tier in sorted(AUDIT_TIERS):
            r = recommend_route(
                tier,
                codex_quota=tight_codex,
                claude_cli_quota=tight_cli,
                claude_cli_available=True,
                claude_available=False,
                gemini_quota=healthy_gem,
                gemini_available=True,
                authored_by=None,
                now=now_ts,
            )
            self.assertEqual(r["authored_families"], ["gemini"], f"tier={tier}")
            self.assertNotEqual(r["provider"], "gemini_agy", f"tier={tier} must exclude Carbon when authored_by omitted")
            self.assertIn("未显式提供 authored_by", r["advisory"])

        # P1-4: Untiered dispatch with authored_by="gemini" enforces independence and blocks gemini_agy!
        _, eff_a, req_i, _ = resolve_audit_policy(None, "gemini")
        self.assertEqual((eff_a, req_i), (("gemini",), True))
        with self.assertRaisesRegex(ValueError, "跨家族防自审拦截"):
            self.store.propose(
                "Untiered same-family",
                "Inspect code",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
                task_tier=None,
                authored_by="gemini",
            )
        # Legacy record lacking requires_independent_review falls back safely on approve()
        rec_leg = self.store.propose(
            "Legacy audit record",
            "Check code",
            str(self.work_a),
            "gpt-6.2-astra",
            "high",
            "read-only",
            "",
            [],
            None,
            "Gemini 4 Neon",
            provider="codex",
            task_tier="routine_audit",
            authored_by="gemini",
        )
        raw_rec = self.store.record(rec_leg["dispatch_id"])
        raw_rec.pop("requires_independent_review", None)
        self.store.write_record(raw_rec)
        with self.assertRaisesRegex(ValueError, "跨家族防自审拦截"):
            self.runner.approve(rec_leg["dispatch_id"], provider=PROVIDER_GEMINI_AGY, model="gemini-4-carbon", effort="high", sandbox="read-only")

        # P1-5: When no independent reviewer exists, offer_dispatch_prompt returns surface="human_review",
        # explicit same-family override raises ValueError, and propose refuses creating a doomed card.
        mcp = create_server(self.store)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}
        with patch.object(self.store.quota, "read_cached_or_rollout", return_value=exhausted_codex), \
             patch.object(self.store.claude_quota, "read_cached", return_value=exhausted_codex), \
             patch.object(self.store.claude_cli_quota, "read_cached", return_value=exhausted_codex), \
             patch.object(self.store.gemini_quota, "read_cached", return_value=healthy_gem), \
             patch("server.server.agy_available", return_value=True), \
             patch("server.server.claude_cli_available", return_value=False):
            hr = asyncio.run(tools["offer_dispatch_prompt"](
                summary="Review Neon code with all external engines exhausted",
                task_tier="critical_review",
                work_dir=str(self.work_a),
                authored_by="gemini",
            ))
            self.assertEqual(hr.structuredContent["surface"], "human_review")
            self.assertFalse(hr.structuredContent["independent_reviewer_available"])
            with self.assertRaisesRegex(ValueError, "跨家族防自审拦截"):
                asyncio.run(tools["offer_dispatch_prompt"](
                    summary="Force same-family override",
                    task_tier="critical_review",
                    work_dir=str(self.work_a),
                    authored_by="gemini",
                    provider="gemini_agy",
                ))
            with self.assertRaisesRegex(ValueError, "人工复核"):
                asyncio.run(tools["propose_codex_dispatch"](
                    objective="Doomed review",
                    prompt="Inspect code",
                    work_dir=str(self.work_a),
                    task_tier="critical_review",
                    authored_by="gemini",
                ))

        # P2 #7: Disabled buckets are skipped by _extract_windows
        disabled_snap = {
            "available": True,
            "primary": {"window_minutes": 300, "remaining_percent": 57.0, "disabled": True, "reset_expired": False},
            "secondary": {"window_minutes": 10080, "remaining_percent": 0.0, "reset_expired": False},
        }
        r5, r7, _, _ = _extract_windows(disabled_snap)
        self.assertIsNone(r5)
        self.assertEqual(r7, 0.0)

        # P2 #6: Negative or reset-crossing pool deltas are dropped; valid deltas mark includes_concurrent_usage
        self.assertIsNone(_compute_quota_delta(
            {"rem_5h": 20.0, "resets_5h": 1000, "rem_7d": 50.0, "resets_7d": 2000},
            {"rem_5h": 98.0, "resets_5h": 5000, "rem_7d": 55.0, "resets_7d": 2000},
        ))
        valid_delta = _compute_quota_delta(
            {"rem_5h": 90.0, "resets_5h": 1000, "rem_7d": 65.0, "resets_7d": 2000},
            {"rem_5h": 87.5, "resets_5h": 1000, "rem_7d": 65.0, "resets_7d": 2000},
        )
        self.assertEqual(valid_delta, {"used_5h_delta": 2.5, "used_7d_delta": 0.0, "includes_concurrent_usage": True})

        # P2 #10: critical_review on Gemini code with tight Codex prefers healthy official Fable over tight Astra
        r_crit = recommend_route(
            "critical_review",
            codex_quota=tight_codex,
            claude_cli_quota=healthy_cli,
            claude_cli_available=True,
            claude_available=False,
            gemini_quota=healthy_gem,
            gemini_available=True,
            authored_by="gemini",
            now=now_ts,
        )
        self.assertEqual((r_crit["provider"], r_crit["model"]), ("claude_cli", "claude-fable-5-2"))

        # P2 #11: carbon_deep_dive with Gemini below floor + exhausted Codex advises local Neon (no doomed launch)
        low_gem = dict(healthy_gem, primary={"window_minutes": 300, "remaining_percent": 10.0, "resets_at": int(now_ts + 3600), "reset_expired": False})
        r_cd_low = recommend_route(
            "carbon_deep_dive",
            codex_quota=exhausted_codex,
            claude_available=False,
            claude_cli_available=False,
            gemini_quota=low_gem,
            gemini_available=True,
            now=now_ts,
        )
        self.assertFalse(r_cd_low["independent_reviewer_available"])
        self.assertIn("主对话 Neon", r_cd_low["advisory"])

        # P1-2 (lock-free refresh) + P1-3 (2 consecutive failed polls kill) + P2 #14 (skip warning)
        fake_agy = self.base / "fake-agy-audit.py"
        state_file = self.base / "fake-agy-audit-state.json"
        state_file.write_text(json.dumps({"usage_fail": False, "sleep": 4.0}), encoding="utf-8")
        fake_agy.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json, os, sys, time
                st_path = {str(state_file)!r}
                st = json.loads(open(st_path, encoding="utf-8").read())
                if len(sys.argv) >= 2 and sys.argv[1] == "usage":
                    if st.get("usage_fail"):
                        sys.stderr.write("network timeout\\n")
                        sys.exit(1)
                    from datetime import datetime, timezone
                    now_s = time.time()
                    r5 = datetime.fromtimestamp(now_s + 4 * 3600, timezone.utc).isoformat()
                    r7 = datetime.fromtimestamp(now_s + 4 * 86400, timezone.utc).isoformat()
                    print(json.dumps({{"command": {{"data": {{"groups": [
                        {{"name": "Gemini Models", "buckets": [
                            {{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.65, "reset_time": r7}},
                            {{"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.90, "reset_time": r5}},
                        ]}}
                    ]}}}}}}), flush=True)
                    sys.exit(0)
                model = sys.argv[sys.argv.index("--model") + 1]
                _ = sys.stdin.readline()
                tid = "12121212-3434-7565-8787-909090909090"
                print(json.dumps({{"event": "init", "conversation_id": tid, "init": {{"model": model, "cwd": os.getcwd()}}}}), flush=True)
                # Flip usage_fail=True so the dedicated poll thread sees 2 consecutive failures!
                st["usage_fail"] = True
                open(st_path, "w", encoding="utf-8").write(json.dumps(st))
                time.sleep(st.get("sleep", 0.0))
                print(json.dumps({{"event": "result", "result": {{"conversation_id": tid, "status": "SUCCESS", "response": "done"}}}}), flush=True)
                """
            ),
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

        lock_held_during_refresh = []
        orig_refresh = self.store.gemini_quota.refresh_live

        def wrapped_refresh(*a, **kw):
            lock_held_during_refresh.append(self.store.lock.locked())
            return orig_refresh(*a, **kw)

        with patch.dict(
            os.environ,
            {
                "CODEX_MONITOR_AGY_BIN": str(fake_agy),
                "CODEX_MONITOR_GEMINI_POLL_SECONDS": "0.12",
                "CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK": "0",
            },
        ), patch.object(self.store.gemini_quota, "refresh_live", side_effect=wrapped_refresh):
            rec_poll = self.store.propose(
                "Poll failure kill test",
                "Run long task",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
                task_tier="carbon_deep_dive",
            )
            self.runner.approve(rec_poll["dispatch_id"])
            # P1-2: Pre-launch refresh MUST run outside self.store.lock!
            self.assertTrue(len(lock_held_during_refresh) >= 1)
            self.assertFalse(lock_held_during_refresh[0], "refresh_live must NOT run under store lock!")
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                cur_p = self.store.record(rec_poll["dispatch_id"])
                if cur_p["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            cur_p = self.store.record(rec_poll["dispatch_id"])
            self.assertEqual(cur_p["status"], "failed")
            self.assertEqual(cur_p["failure_reason"], "gemini_quota_poll_failed")

        # P2 #14: Skip flag records explicit warning on the dispatch
        state_file.write_text(json.dumps({"usage_fail": False, "sleep": 0.0}), encoding="utf-8")
        with patch.dict(
            os.environ,
            {
                "CODEX_MONITOR_AGY_BIN": str(fake_agy),
                "CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK": "1",
            },
        ):
            rec_skip = self.store.propose(
                "Skip flag warning check",
                "Quick check",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
                task_tier="carbon_deep_dive",
            )
            self.runner.approve(rec_skip["dispatch_id"])
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                cur_s = self.store.record(rec_skip["dispatch_id"])
                if cur_s["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            cur_s = self.store.record(rec_skip["dispatch_id"])
            self.assertEqual(cur_s["status"], "completed")
            self.assertTrue(any("CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK" in w for w in (cur_s.get("warnings") or [])))

        # N1: Active 429 block in GeminiAgyQuota survives subsequent live snapshot saves until blocked_until expires
        from server.quota import GeminiAgyQuota
        gq_n1 = GeminiAgyQuota(self.base / "n1-quota")
        gq_n1.record_rate_limit_error("RESOURCE_EXHAUSTED 429; Resets in 30m", now=now_ts)
        saved_n1 = gq_n1._save_snapshot(
            dict(healthy_gem, captured_at=iso(now_ts + 5), ordinary_usage_allowed=True),
            now_ts + 5,
        )
        self.assertIs(saved_n1["ordinary_usage_allowed"], False)
        self.assertGreater(saved_n1["blocked_until"], now_ts + 5)
        cached_n1 = gq_n1.read_cached()
        self.assertIs(cached_n1["ordinary_usage_allowed"], False)

        # N2: offer_dispatch_prompt with effort/sandbox override (no explicit provider) preserves human_review
        with patch.object(self.store.quota, "read_cached_or_rollout", return_value=exhausted_codex), \
             patch.object(self.store.claude_quota, "read_cached", return_value=exhausted_codex), \
             patch.object(self.store.claude_cli_quota, "read_cached", return_value=exhausted_codex), \
             patch.object(self.store.gemini_quota, "read_cached", return_value=healthy_gem), \
             patch("server.server.agy_available", return_value=True), \
             patch("server.server.claude_cli_available", return_value=False):
            hr_ov = asyncio.run(tools["offer_dispatch_prompt"](
                summary="Override effort only on doomed review",
                task_tier="critical_review",
                work_dir=str(self.work_a),
                authored_by="gemini",
                effort="medium",
            ))
            self.assertEqual(hr_ov.structuredContent["surface"], "human_review")
            self.assertFalse(hr_ov.structuredContent["independent_reviewer_available"])

        # N3: Pre-v2.5 legacy review record with no authored_by AND no requires_independent_review still blocks
        # switching provider to gemini_agy at approve() (orig_tier read before clearing rec["task_tier"])
        rec_old = self.store.propose(
            "Pre-v2.5 legacy review",
            "Inspect code",
            str(self.work_a),
            "gpt-6.2-astra",
            "high",
            "read-only",
            "",
            [],
            None,
            "Gemini 4 Neon",
            provider="codex",
            task_tier="routine_audit",
        )
        raw_old = self.store.record(rec_old["dispatch_id"])
        raw_old.pop("requires_independent_review", None)
        raw_old["authored_by"] = None
        self.store.write_record(raw_old)
        with self.assertRaisesRegex(ValueError, "跨家族防自审拦截"):
            self.runner.approve(rec_old["dispatch_id"], provider=PROVIDER_GEMINI_AGY, model="gemini-4-carbon", effort="high", sandbox="read-only")

        # N4: Starting a fresh 5h window (before resets_5h=None at 100%, after has resets_5h timestamp) keeps 5h delta
        fresh_win_delta = _compute_quota_delta(
            {"rem_5h": 100.0, "resets_5h": None, "rem_7d": 70.0, "resets_7d": 2000},
            {"rem_5h": 97.0, "resets_5h": 1796700000, "rem_7d": 69.0, "resets_7d": 2000},
        )
        self.assertEqual(fresh_win_delta, {"used_5h_delta": 3.0, "used_7d_delta": 1.0, "includes_concurrent_usage": True})

        # N5: If first after-run refresh returns a pre-exit coalesced snapshot, _watch refreshes once more
        stale_after = dict(healthy_gem, captured_at=iso(time.time() - 30.0))
        fresh_after = dict(
            healthy_gem,
            captured_at=iso(time.time() + 1.0),
            primary=dict(healthy_gem["primary"], remaining_percent=91.0, used_percent=9.0),
        )
        refresh_calls = []
        def _fake_refresh_n5(*, force=False):
            refresh_calls.append(force)
            if len(refresh_calls) == 1:
                return dict(healthy_gem, captured_at=iso(time.time()))
            if len(refresh_calls) == 2:
                return stale_after
            return fresh_after

        state_file.write_text(json.dumps({"usage_fail": False, "sleep": 0.0}), encoding="utf-8")
        with patch.dict(
            os.environ,
            {
                "CODEX_MONITOR_AGY_BIN": str(fake_agy),
                "CODEX_MONITOR_SKIP_LIVE_GEMINI_QUOTA_CHECK": "0",
                "CODEX_MONITOR_GEMINI_POLL_SECONDS": "60",
            },
        ), patch.object(self.store.gemini_quota, "refresh_live", side_effect=_fake_refresh_n5), \
           patch.object(self.store.gemini_quota, "read_cached", return_value=dict(healthy_gem, captured_at=iso(time.time()))):
            rec_n5 = self.store.propose(
                "N5 post-exit refresh check",
                "Quick check",
                str(self.work_a),
                "gemini-4-carbon",
                "high",
                "read-only",
                "",
                [],
                None,
                "Gemini 4 Neon",
                provider=PROVIDER_GEMINI_AGY,
                task_tier="carbon_deep_dive",
            )
            self.runner.approve(rec_n5["dispatch_id"])
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                cur_n5 = self.store.record(rec_n5["dispatch_id"])
                if cur_n5["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            cur_n5 = self.store.record(rec_n5["dispatch_id"])
            self.assertEqual(cur_n5["status"], "completed")
            self.assertGreaterEqual(len(refresh_calls), 3)
            self.assertEqual(cur_n5["quota_delta"]["used_5h_delta"], 4.0)


if __name__ == "__main__":
    unittest.main()
