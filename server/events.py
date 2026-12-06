"""Translate Codex JSONL and Agy stream-json into the monitor's execution-step contract."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from .claude_agy import PROVIDER_CLAUDE_AGY, PROVIDER_CODEX

THREAD = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ISO_FRAC = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$")
OUTPUT_LIMIT = 12 * 1024
REPLY_LIMIT = 40 * 1024
MAX_EVENT_LINE_BYTES = 4 * 1024 * 1024
MAX_RESULT_LINE_BYTES = 16 * 1024 * 1024
MAX_STEPS = 400

AGY_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "sed_file",
        "notebook_edit",
    }
)
AGY_WEB_TOOLS = frozenset({"search_web", "read_url_content", "open_browser_url"})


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


def bounded_objects(path, max_line_bytes=MAX_EVENT_LINE_BYTES, max_result_bytes=MAX_RESULT_LINE_BYTES):
    """Yield `(event_dict, line_oversized)` with a hard per-line byte bound.

    Result envelopes receive a larger cap (`max_result_bytes`) so legitimately
    long final replies are not dropped as missing results.
    """
    with path.open("rb") as source:
        while True:
            line = source.readline(max_line_bytes + 1)
            if not line:
                break
            if len(line) > max_line_bytes and not line.endswith(b"\n"):
                is_result = b'"event":"result"' in line[:128] or b'"event": "result"' in line[:128]
                if is_result and max_result_bytes > max_line_bytes:
                    rest = source.readline(max_result_bytes - len(line) + 1)
                    line = line + rest
                    if len(line) <= max_result_bytes and line.endswith(b"\n"):
                        try:
                            value = json.loads(line)
                        except (ValueError, UnicodeError, RecursionError):
                            continue
                        if isinstance(value, dict):
                            yield value, False
                        continue
                # Drain the remainder of the oversized line without buffering it.
                while True:
                    chunk = source.readline(65536)
                    if not chunk or chunk.endswith(b"\n"):
                        break
                yield None, True
                continue
            if len(line) > max_line_bytes:
                yield None, True
                continue
            try:
                value = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if isinstance(value, dict):
                yield value, False


def read_preview_with_flag(path, limit):
    if not path or not path.is_file() or path.is_symlink():
        return "", False
    with path.open("rb") as f:
        raw = f.read(limit + 4)
    truncated = len(raw) > limit
    return clip(raw.decode("utf-8", "replace"), limit), truncated


def read_preview(path, limit):
    return read_preview_with_flag(path, limit)[0]


def _nonneg_int(val):
    return val if type(val) is int and val >= 0 else 0


def _agy_tool_summary(tool_name, params):
    if not isinstance(params, dict):
        return tool_name
    for key in ("Path", "path", "TargetFile", "DirectoryPath", "SearchPath", "Query", "query", "Url", "url"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return f"{tool_name} {clip(val.strip(), 320)}"
    return tool_name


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
                    key: _nonneg_int(raw.get(key))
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
        tool_count=0,
        error_message=error,
        last_message=last_message if outcome == "completed" else "",
        last_message_truncated=last_message_truncated if outcome == "completed" else False,
    )


def normalize_claude_usage(raw_usage):
    """Normalize Anthropic/Agy usage into monitor's Codex-comparable contract.

    Agy/Anthropic `input_tokens` excludes `cache_read_tokens`; we publish
    `input_tokens = raw_input + raw_cache_read` so `cache_hit_rate <= 100%`.
    """
    if not isinstance(raw_usage, dict):
        return None
    raw_input = _nonneg_int(raw_usage.get("input_tokens"))
    raw_cache = _nonneg_int(raw_usage.get("cache_read_tokens"))
    raw_output = _nonneg_int(raw_usage.get("output_tokens"))
    raw_thinking = _nonneg_int(raw_usage.get("thinking_tokens"))
    if raw_input == 0 and raw_cache == 0 and raw_output == 0 and raw_thinking == 0:
        return None
    total_input = raw_input + raw_cache
    return dict(
        input_tokens=total_input,
        cached_input_tokens=raw_cache,
        uncached_input_tokens=raw_input,
        output_tokens=raw_output,
        reasoning_output_tokens=raw_thinking,
        cache_hit_rate=100 * raw_cache / max(1, total_input),
        raw_input_tokens=raw_input,
        raw_cache_read_tokens=raw_cache,
        raw_output_tokens=raw_output,
        raw_thinking_tokens=raw_thinking,
        vendor_total_tokens=_nonneg_int(raw_usage.get("total_tokens")),
    )


def parse_claude_events(path: Path | None, *, include_full_response=False):
    """Parse `agy --output-format stream-json` NDJSON into the monitor contract."""
    steps = {}
    text_buffers = {}
    init_thread = init_model = init_cwd = None
    init_conflict = False
    result_count = 0
    result_status = result_thread = result_error = result_finished_reason = None
    result_response = ""
    result_response_truncated = False
    result_num_turns = None
    result_duration = None
    raw_usage = None
    denied_actions = []
    warnings = []
    oversized_event = False
    last_agent_step_id = None

    def put_step(key, payload):
        if key not in steps and len(steps) >= MAX_STEPS:
            return
        steps[key] = payload

    for index, (event, is_oversized) in enumerate(bounded_objects(path) if path else ()):
        if is_oversized:
            oversized_event = True
            warnings.append("部分事件行超过大小上限已跳过")
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("event")

        if kind == "init":
            cid = event.get("conversation_id")
            init_obj = event.get("init") if isinstance(event.get("init"), dict) else {}
            if not cid and isinstance(init_obj.get("conversation_id"), str):
                cid = init_obj.get("conversation_id")
            if isinstance(cid, str) and THREAD.fullmatch(cid):
                if init_thread and init_thread != cid:
                    init_conflict = True
                init_thread = cid
            if isinstance(init_obj.get("model"), str):
                init_model = clip(init_obj["model"], 160)
            if isinstance(init_obj.get("cwd"), str):
                init_cwd = clip(init_obj["cwd"], 4096)

        elif kind == "step_update":
            su = event.get("step_update")
            if not isinstance(su, dict):
                continue
            step_idx = su.get("step_index")
            ident = f"step-{step_idx}" if type(step_idx) is int else f"step-{index}"
            step_type = su.get("step_type")
            state = str(su.get("state") or "").upper()
            dur_s = su.get("duration_seconds")
            dur_ms = int(round(dur_s * 1000)) if type(dur_s) in (int, float) and dur_s >= 0 else None

            if step_type in ("user_input", "system_message", "checkpoint"):
                continue

            if step_type == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    buf = text_buffers.get(ident, "")
                    if len(buf.encode("utf-8", "replace")) < OUTPUT_LIMIT:
                        buf = clip(buf + delta, OUTPUT_LIMIT)
                    text_buffers[ident] = buf
                text = text_buffers.get(ident, "")
                if text.strip():
                    put_step(ident, dict(id=ident, kind="commentary", text=text))
                    last_agent_step_id = ident
                continue

            if step_type == "tool":
                tool_name = clip(str(su.get("tool_name") or ""), 120)
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                if not tool_name and isinstance(info.get("name"), str):
                    tool_name = clip(info["name"], 120)
                params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
                output = info.get("output") if isinstance(info.get("output"), str) else ""
                err_obj = info.get("error")
                err_msg = ""
                if isinstance(err_obj, dict):
                    err_msg = clip(str(err_obj.get("message") or err_obj.get("type") or ""), 2048)
                elif isinstance(err_obj, str):
                    err_msg = clip(err_obj, 2048)
                is_done = state == "DONE"
                is_error = state == "ERROR"
                step_status = "failed" if is_error else ("completed" if is_done else "in_progress")

                if is_error and err_msg:
                    warn_text = clip(f"{tool_name or 'tool'} 被拒绝或失败：{err_msg.splitlines()[0]}", 320)
                    if warn_text not in warnings and len(warnings) < 12:
                        warnings.append(warn_text)

                if tool_name == "run_command":
                    cmd = params.get("CommandLine") or params.get("command") or ""
                    out_body = err_msg if is_error and not output else output
                    put_step(
                        ident,
                        dict(
                            id=ident,
                            kind="command",
                            command=clip(str(cmd), 4096),
                            output=clip(out_body, OUTPUT_LIMIT),
                            output_truncated=len(out_body.encode("utf-8", "replace")) > OUTPUT_LIMIT,
                            exit_code=0 if is_done else (1 if is_error else None),
                            status=step_status,
                            duration_ms=dur_ms,
                        ),
                    )
                elif tool_name in AGY_WRITE_TOOLS:
                    fpath = (
                        params.get("Path")
                        or params.get("TargetFile")
                        or params.get("path")
                        or params.get("NotebookPath")
                        or ""
                    )
                    if is_error:
                        put_step(
                            ident,
                            dict(
                                id=ident,
                                kind="error",
                                message=clip(f"{tool_name} ({fpath}) 失败：{err_msg or '权限被拒绝'}", 2048),
                            ),
                        )
                    elif is_done:
                        ctype = "add" if tool_name in ("write_file", "write_to_file") else "modify"
                        put_step(
                            ident,
                            dict(
                                id=ident,
                                kind="file_change",
                                path=clip(str(fpath), 4096),
                                change_type=ctype,
                                diff="",
                            ),
                        )
                    else:
                        put_step(
                            ident,
                            dict(
                                id=ident,
                                kind="tool",
                                tool_name=tool_name,
                                summary=_agy_tool_summary(tool_name, params),
                                output="",
                                status="in_progress",
                                duration_ms=dur_ms,
                            ),
                        )
                elif tool_name in AGY_WEB_TOOLS:
                    query = params.get("query") or params.get("Query") or params.get("Url") or params.get("url") or ""
                    put_step(
                        ident,
                        dict(
                            id=ident,
                            kind="web_search",
                            query=clip(str(query), 2048),
                            action_type="open_page" if "url" in tool_name else "search",
                            url=clip(str(params.get("Url") or params.get("url") or ""), 2048) or None,
                            status="completed" if (is_done or is_error) else "in_progress",
                            snippets=[],
                        ),
                    )
                else:
                    out_body = err_msg if is_error and not output else output
                    put_step(
                        ident,
                        dict(
                            id=ident,
                            kind="tool",
                            tool_name=tool_name or "tool",
                            summary=_agy_tool_summary(tool_name or "tool", params),
                            output=clip(out_body, OUTPUT_LIMIT),
                            output_truncated=len(out_body.encode("utf-8", "replace")) > OUTPUT_LIMIT,
                            status=step_status,
                            duration_ms=dur_ms,
                            error=err_msg if is_error else None,
                        ),
                    )

        elif kind == "result":
            res = event.get("result")
            if not isinstance(res, dict):
                continue
            result_count += 1
            rcid = res.get("conversation_id")
            if isinstance(rcid, str) and THREAD.fullmatch(rcid):
                result_thread = rcid
            status_val = res.get("status")
            if isinstance(status_val, str):
                result_status = status_val.upper()
            resp = res.get("response")
            if isinstance(resp, str):
                result_response = resp
                result_response_truncated = len(resp.encode("utf-8", "replace")) > REPLY_LIMIT
            if isinstance(res.get("error"), str) and res["error"].strip():
                result_error = clip(res["error"].strip(), 4096)
            if isinstance(res.get("finished_reason"), str):
                result_finished_reason = clip(res["finished_reason"], 120)
            if type(res.get("num_turns")) is int and res["num_turns"] >= 0:
                result_num_turns = res["num_turns"]
            if type(res.get("duration_seconds")) in (int, float) and res["duration_seconds"] >= 0:
                result_duration = float(res["duration_seconds"])
            if isinstance(res.get("usage"), dict):
                raw_usage = res["usage"]
            raw_denied = res.get("denied_actions")
            if isinstance(raw_denied, list):
                denied_actions = []
                for item in raw_denied[:12]:
                    if isinstance(item, dict):
                        act = clip(str(item.get("action") or ""), 80)
                        disp = clip(str(item.get("display_name") or ""), 80)
                        label = f"{act} ({disp})" if act and disp and act != disp else (act or disp)
                        if label:
                            denied_actions.append(label)
                    elif isinstance(item, str) and item.strip():
                        denied_actions.append(clip(item.strip(), 80))

    thread_mismatch = bool(init_thread and result_thread and init_thread != result_thread)
    thread_id = init_thread or result_thread
    usage = normalize_claude_usage(raw_usage)
    if usage is not None and result_num_turns is not None:
        usage["num_turns"] = result_num_turns

    outcome = None
    failure_reason = None
    error_message = result_error

    if result_count > 1:
        outcome = "failed"
        failure_reason = "multiple_results"
        error_message = error_message or "Agy emitted multiple terminal result envelopes"
    elif init_conflict or thread_mismatch:
        outcome = "failed"
        failure_reason = "thread_identity_mismatch"
        error_message = error_message or "Agy init/result conversation_id mismatch"
    elif result_count == 1:
        if result_status == "SUCCESS":
            if result_response.strip():
                outcome = "completed"
                if last_agent_step_id:
                    steps.pop(last_agent_step_id, None)
            elif denied_actions:
                outcome = "failed"
                failure_reason = "permission_denied_empty_response"
                error_message = (
                    "Claude 执行被权限拦截且未生成最终回复（受限动作："
                    + ", ".join(denied_actions)
                    + "）"
                )
            else:
                outcome = "failed"
                failure_reason = "empty_response"
                error_message = "Claude 返回 SUCCESS 但正文为空"
        else:
            outcome = "failed"
            failure_reason = result_finished_reason or "agy_error"
            error_message = error_message or f"Claude (agy) failed with status {result_status or 'UNKNOWN'}"
    elif oversized_event:
        outcome = "failed"
        failure_reason = "oversized_event"
        error_message = error_message or "Agy stream contained an oversized event line without a valid terminal result"

    if denied_actions:
        denial_warn = "受限动作：" + ", ".join(denied_actions)
        if denial_warn not in warnings:
            warnings.append(denial_warn)

    counts = Counter(step["kind"] for step in steps.values())
    preview_reply = clip(result_response, REPLY_LIMIT) if result_response else ""
    out = dict(
        thread_id=thread_id,
        init_thread_id=init_thread,
        result_thread_id=result_thread,
        init_model=init_model,
        init_cwd=init_cwd,
        outcome=outcome,
        failure_reason=failure_reason,
        result_count=result_count,
        result_status=result_status,
        num_turns=result_num_turns,
        provider_duration_seconds=result_duration,
        denied_actions=denied_actions,
        warnings=warnings[:12],
        oversized_event=oversized_event,
        usage=usage,
        steps=list(steps.values()),
        command_count=counts["command"],
        file_change_count=counts["file_change"],
        web_search_count=counts["web_search"],
        tool_count=counts["tool"],
        error_message=error_message,
        last_message=preview_reply if outcome == "completed" else "",
        last_message_truncated=result_response_truncated if outcome == "completed" else False,
    )
    if include_full_response:
        out["full_response"] = result_response
    return out


def classify_claude_terminal(
    parsed,
    exit_code,
    *,
    expected_model=None,
    expected_thread_id=None,
    stderr_text="",
):
    """Single shared terminal classifier for both live watcher and restart recovery."""
    warnings = list(parsed.get("warnings") or [])
    full_response = parsed.get("full_response") or ""

    if parsed.get("oversized_event") and parsed.get("result_count", 0) != 1:
        return (
            "failed",
            "oversized_event",
            parsed.get("error_message") or "Agy stream contained an oversized terminal event",
            warnings,
            full_response,
        )

    if parsed.get("result_count", 0) > 1:
        return (
            "failed",
            "multiple_results",
            parsed.get("error_message") or "Agy emitted multiple result envelopes",
            warnings,
            full_response,
        )

    if parsed.get("failure_reason") == "thread_identity_mismatch":
        return (
            "failed",
            "thread_identity_mismatch",
            parsed.get("error_message") or "Agy init/result conversation_id mismatch",
            warnings,
            full_response,
        )

    init_model = parsed.get("init_model")
    if expected_model and init_model != expected_model:
        return (
            "failed",
            "model_mismatch",
            f"Agy launched unexpected or missing model {init_model!r} (expected {expected_model!r})",
            warnings,
            full_response,
        )

    observed_tid = parsed.get("thread_id")
    if expected_thread_id and observed_tid and observed_tid != expected_thread_id:
        return (
            "failed",
            "resume_thread_mismatch",
            f"Agy resumed unexpected conversation {observed_tid} (expected {expected_thread_id})",
            warnings,
            full_response,
        )

    if exit_code not in (0, None):
        msg = (
            stderr_text.strip()
            or parsed.get("error_message")
            or f"Claude (agy) exited with code {exit_code}"
        )
        return ("failed", parsed.get("failure_reason") or "nonzero_exit", msg, warnings, full_response)

    if parsed.get("result_count", 0) == 0:
        msg = (
            "Process exited without a recorded Agy result event after restart."
            + (f" {stderr_text.strip()}" if stderr_text.strip() else "")
            if exit_code is None
            else (stderr_text.strip() or "Claude (agy) exited without emitting a terminal result")
        )
        return ("failed", "missing_result", msg, warnings, full_response)

    if parsed.get("outcome") == "completed" and full_response.strip():
        return ("completed", None, None, warnings, full_response)

    reason = parsed.get("failure_reason") or "agy_error"
    msg = parsed.get("error_message") or stderr_text.strip() or "Claude (agy) did not complete cleanly"
    return ("failed", reason, msg, warnings, full_response)


def parse_events_for_provider(path: Path | None, provider=PROVIDER_CODEX, *, include_full_response=False):
    if provider == PROVIDER_CLAUDE_AGY:
        return parse_claude_events(path, include_full_response=include_full_response)
    return parse_events(path)
