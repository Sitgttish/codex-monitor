"""Translate Codex JSONL into the monitor's execution-step contract."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

THREAD = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ISO_FRAC = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$")
OUTPUT_LIMIT = 12 * 1024
REPLY_LIMIT = 40 * 1024


def parse_iso_timestamp(value, *, require_tz=False, max_len=64):
    if not isinstance(value, str) or len(value) > max_len:
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    match = ISO_FRAC.match(text)
    if match:
        frac = (match.group(2) + "000000")[:6]
        text = f"{match.group(1)}.{frac}{match.group(3)}"
    try:
        stamp = datetime.fromisoformat(text)
        if require_tz and stamp.tzinfo is None:
            return None
        return stamp.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def clip(value, limit):
    if not isinstance(value, str):
        return ""
    raw = value.encode("utf-8", "replace")
    if len(raw) <= limit:
        return value
    return raw[: max(0, limit - 3)].decode("utf-8", "ignore") + "…"


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=True))


def objects(path):
    with path.open("rb") as source:
        for line in source:
            try:
                value = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue  # A live writer may be between writes.
            if isinstance(value, dict):
                yield value


def read_preview_with_flag(path, limit):
    if not path or not path.is_file() or path.is_symlink():
        return "", False
    with path.open("rb") as f:
        raw = f.read(limit + 4)
    truncated = len(raw) > limit
    return clip(raw.decode("utf-8", "replace"), limit), truncated


def read_preview(path, limit):
    return read_preview_with_flag(path, limit)[0]


def parse_events(path: Path | None):
    steps = {}
    thread = usage = outcome = error = None
    last_message = last_message_id = None
    last_message_truncated = False
    last_kind = None
    for index, event in enumerate(objects(path) if path else ()):
        kind = event.get("type")
        last_kind = kind
        if kind == "thread.started":
            candidate = event.get("thread_id")
            if isinstance(candidate, str) and THREAD.fullmatch(candidate):
                thread = candidate
        elif kind == "turn.completed":
            outcome = "completed"
            raw = event.get("usage")
            if isinstance(raw, dict):
                usage = {
                    key: val if type(val := raw.get(key)) is int and val >= 0 else 0
                    for key in (
                        "input_tokens",
                        "cached_input_tokens",
                        "output_tokens",
                        "reasoning_output_tokens",
                    )
                }
                usage["cache_hit_rate"] = 100 * usage["cached_input_tokens"] / max(1, usage["input_tokens"])
        elif kind in ("turn.failed", "error"):
            details = event.get("error")
            message = details.get("message") if isinstance(details, dict) else details
            error = clip(message or event.get("message") or "Codex reported an error", 4096)
            steps[f"error-{index}"] = dict(id=f"error-{index}", kind="error", message=error)
            if kind == "turn.failed":
                outcome = "failed"
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            ident = clip(str(item.get("id", index)), 160)
            item_type = item.get("type")
            done = kind == "item.completed"
            if item_type == "command_execution":
                previous = steps.get(ident, {})
                command = item.get("command", previous.get("command"))
                output = item.get("aggregated_output", previous.get("output", ""))
                code = item.get("exit_code")
                status = "failed" if item.get("status") == "failed" or code not in (0, None) else "completed"
                steps[ident] = dict(
                    id=ident,
                    kind="command",
                    command=clip(command, 4096),
                    output=clip(output, OUTPUT_LIMIT),
                    output_truncated=(
                        isinstance(output, str) and len(output.encode("utf-8", "replace")) > OUTPUT_LIMIT
                    )
                    or ("aggregated_output" not in item and previous.get("output_truncated", False)),
                    exit_code=code if type(code) is int else None,
                    status=status if done else "in_progress",
                    duration_ms=item.get("duration_ms") if type(item.get("duration_ms")) is int else None,
                )
            elif item_type in ("agent_message", "reasoning"):
                message = item.get("text") or item.get("summary")
                if isinstance(message, list):
                    message = "\n".join(
                        v.get("text", "")
                        for v in message
                        if isinstance(v, dict) and isinstance(v.get("text"), str)
                    )
                steps[ident] = dict(
                    id=ident,
                    kind="reasoning" if item_type == "reasoning" else "commentary",
                    text=clip(message, OUTPUT_LIMIT),
                )
                if item_type == "agent_message" and done:
                    raw_msg = message if isinstance(message, str) else ""
                    last_message_truncated = len(raw_msg.encode("utf-8", "replace")) > REPLY_LIMIT
                    last_message, last_message_id = clip(raw_msg, REPLY_LIMIT), ident
            elif item_type == "web_search":
                action = item.get("action")
                action = action if isinstance(action, dict) else {}
                queries = action.get("queries")
                query = item.get("query") or action.get("query")
                if not query and isinstance(queries, list):
                    query = " · ".join(q for q in queries if isinstance(q, str))
                results = item.get("results")
                steps[ident] = dict(
                    id=ident,
                    kind="web_search",
                    query=clip(query, 2048),
                    action_type=clip(action.get("type") or "search", 64),
                    url=clip(action.get("url"), 2048) or None,
                    status="completed" if done else "in_progress",
                    snippets=[
                        dict(domain=clip(r.get("domain"), 256), snippet=clip(r.get("snippet"), 500))
                        for r in (results[:5] if isinstance(results, list) else [])
                        if isinstance(r, dict)
                    ],
                )
            elif item_type in ("file_change", "patch", "edit", "apply_patch"):
                changes = item.get("changes", [item])
                if isinstance(changes, dict):
                    changes = [
                        dict(change if isinstance(change, dict) else {}, path=path)
                        for path, change in changes.items()
                    ]
                for n, change in enumerate(changes if isinstance(changes, list) else []):
                    if not isinstance(change, dict):
                        continue
                    change_type = {
                        "add": "add",
                        "create": "add",
                        "delete": "delete",
                        "update": "modify",
                        "modify": "modify",
                        "edit": "modify",
                    }.get(
                        str(change.get("kind") or change.get("change_type") or change.get("type")), "unknown"
                    )
                    key = f"{ident}/{n}"
                    steps[key] = dict(
                        id=key,
                        kind="file_change",
                        path=clip(change.get("path"), 4096),
                        change_type=change_type,
                        diff=clip(change.get("diff"), 4096),
                    )
            elif item_type == "error":
                error = clip(item.get("message"), 4096)
                steps[ident] = dict(id=ident, kind="error", message=error)
    if last_kind == "error" and not outcome:
        outcome = "failed"
    if outcome == "completed" and last_message_id:
        steps.pop(last_message_id, None)
    counts = Counter(step["kind"] for step in steps.values())
    return dict(
        thread_id=thread,
        outcome=outcome,
        usage=usage,
        steps=list(steps.values()),
        command_count=counts["command"],
        file_change_count=counts["file_change"],
        web_search_count=counts["web_search"],
        error_message=error,
        last_message=last_message if outcome == "completed" else "",
        last_message_truncated=last_message_truncated if outcome == "completed" else False,
    )
