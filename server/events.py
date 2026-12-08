"""Translate Codex JSONL, Agy stream-json, and Claude Code stream-json into the monitor's execution-step contract."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from .claude_agy import (
    AGY_FORBIDDEN_TOOLS,
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_CODEX,
    PROVIDER_GEMINI_AGY,
)

THREAD = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ISO_FRAC = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$")
BASH_EXIT_CODE_RE = re.compile(r"(?m)^Exit code (\d+)\b")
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
                is_result = (
                    b'"event":"result"' in line[:128]
                    or b'"event": "result"' in line[:128]
                    or b'"type":"result"' in line
                    or b'"type": "result"' in line
                    or b'"duration_api_ms"' in line[:512]
                    or b'"total_cost_usd"' in line[:512]
                )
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
                if not line.endswith(b"\n"):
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
    forbidden_tools = []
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

            if step_type == "subagent":
                tname = clip(str(su.get("tool_name") or "invoke_subagent"), 120)
                if tname not in forbidden_tools and len(forbidden_tools) < 12:
                    forbidden_tools.append(tname)
                put_step(
                    ident,
                    dict(
                        id=ident,
                        kind="error",
                        message=f"违规调用受禁工具：{tname}（已触发监控端熔断）",
                    ),
                )
                continue

            if step_type == "tool":
                tool_name = clip(str(su.get("tool_name") or ""), 120)
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                if not tool_name and isinstance(info.get("name"), str):
                    tool_name = clip(info["name"], 120)
                if tool_name in AGY_FORBIDDEN_TOOLS:
                    if tool_name not in forbidden_tools and len(forbidden_tools) < 12:
                        forbidden_tools.append(tool_name)
                    put_step(
                        ident,
                        dict(
                            id=ident,
                            kind="error",
                            message=f"违规调用受禁工具：{tool_name}（已触发监控端熔断）",
                        ),
                    )
                    continue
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

    if forbidden_tools:
        outcome = "failed"
        failure_reason = "forbidden_tool"
        error_message = (
            "Claude (agy) 违规调用受禁工具并已终止（" + ", ".join(forbidden_tools) + "）"
        )
    elif result_count > 1:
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
        forbidden_tools=forbidden_tools,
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
    provider_label="Claude (agy)",
):
    """Single shared terminal classifier for both live watcher and restart recovery."""
    warnings = list(parsed.get("warnings") or [])
    full_response = parsed.get("full_response") or ""

    if parsed.get("forbidden_tools"):
        tools_label = ", ".join(str(t) for t in parsed["forbidden_tools"][:5])
        return (
            "failed",
            "forbidden_tool",
            parsed.get("error_message") or f"{provider_label} invoked forbidden tool(s): {tools_label}",
            warnings,
            "",
        )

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
            or f"{provider_label} exited with code {exit_code}"
        )
        return ("failed", parsed.get("failure_reason") or "nonzero_exit", msg, warnings, full_response)

    if parsed.get("result_count", 0) == 0:
        msg = (
            "Process exited without a recorded Agy result event after restart."
            + (f" {stderr_text.strip()}" if stderr_text.strip() else "")
            if exit_code is None
            else (stderr_text.strip() or f"{provider_label} exited without emitting a terminal result")
        )
        return ("failed", "missing_result", msg, warnings, full_response)

    if parsed.get("outcome") == "completed" and full_response.strip():
        return ("completed", None, None, warnings, full_response)

    reason = parsed.get("failure_reason") or "agy_error"
    msg = parsed.get("error_message") or stderr_text.strip() or f"{provider_label} did not complete cleanly"
    return ("failed", reason, msg, warnings, full_response)


CLAUDE_CLI_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def _summarize_claude_cli_tool(tool_name, inp):
    if not isinstance(inp, dict):
        return tool_name or "tool"
    for key in ("file_path", "path", "pattern", "query"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return f"{tool_name}: {val.strip()[:140]}"
    return tool_name or "tool"


def _extract_claude_cli_tool_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _normalize_claude_cli_usage(raw):
    if not isinstance(raw, dict):
        return None

    def _int(key):
        val = raw.get(key)
        return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0 else 0

    base_in = _int("input_tokens")
    cache_create = _int("cache_creation_input_tokens")
    cache_read = _int("cache_read_input_tokens")
    uncached_in = base_in + cache_create
    total_in = uncached_in + cache_read
    out_tok = _int("output_tokens")
    details = raw.get("output_tokens_details")
    thinking = 0
    if isinstance(details, dict):
        tv = details.get("thinking_tokens")
        if isinstance(tv, (int, float)) and not isinstance(tv, bool) and tv >= 0:
            thinking = int(tv)
    total_tok = total_in + out_tok
    if total_tok <= 0:
        return None
    hit = round((cache_read / total_in) * 100, 1) if total_in > 0 else 0.0
    return {
        "input_tokens": total_in,
        "uncached_input_tokens": uncached_in,
        "cached_input_tokens": cache_read,
        "output_tokens": out_tok,
        "reasoning_output_tokens": thinking,
        "total_tokens": total_tok,
        "cache_hit_rate": hit,
    }


def _claude_cli_model_matches(observed, expected):
    if not expected:
        return True
    if not isinstance(observed, str) or not observed.strip():
        return False
    obs = observed.strip().lower()
    exp = expected.strip().lower()
    return obs == exp or obs.startswith(exp + "-") or obs.startswith(exp + "[")


def _clip_with_flag(value, limit):
    if not isinstance(value, str):
        return "", False
    raw = value.encode("utf-8", "replace")
    if len(raw) <= limit:
        return value, False
    return clip(value, limit), True


def parse_claude_cli_events(path: Path | None, *, include_full_response=False):
    """Parse official Claude Code CLI (`claude -p --output-format stream-json --verbose`) events."""
    base = parse_events(None)
    base["tool_count"] = 0
    base["denied_actions"] = []
    base["warnings"] = []
    base["init_model"] = None
    base["init_cwd"] = None
    base["init_permission_mode"] = None
    base["result_count"] = 0
    base["result_status"] = None
    base["result_num_turns"] = None
    base["result_conversation_id"] = None
    base["failure_reason"] = None
    base["oversized_lines"] = 0
    base["raw_usage"] = None
    base["full_response"] = ""
    base["rate_limit_snapshot"] = None
    base["rate_limit_snapshots"] = []
    base["total_cost_usd"] = None
    if not path or not path.is_file():
        return base

    init_tid = None
    result_tid = None
    thread_id = None
    outcome = None
    error_message = None
    failure_reason = None
    reply_full = ""
    usage = None
    raw_usage = None
    duration_seconds = None
    steps: list[dict] = []
    tool_steps: dict[str, dict] = {}
    seen_tool_ids: set[str] = set()
    pending_file_writes: dict[str, tuple[str, str]] = {}
    tool_count = 0
    command_count = 0
    file_count = 0
    steps_truncated = False
    bg_bash_warned = False
    seen_files: set[str] = set()
    denied_actions: list[dict] = []
    warnings: list[str] = []
    oversized_lines = 0
    init_model = None
    init_cwd = None
    init_permission_mode = None
    result_count = 0
    result_status = None
    result_num_turns = None
    rate_limit_snapshot = None
    rate_limit_snapshots: list[dict] = []
    total_cost_usd = None

    for row, oversized in bounded_objects(path):
        if oversized:
            oversized_lines += 1
            continue
        if not row:
            continue

        ev_type = row.get("type")
        sid = row.get("session_id")
        if isinstance(sid, str) and THREAD.fullmatch(sid) and not thread_id:
            thread_id = sid

        if ev_type == "system" and row.get("subtype") == "init":
            if isinstance(sid, str) and THREAD.fullmatch(sid):
                init_tid = sid
                thread_id = sid
            if isinstance(row.get("model"), str):
                init_model = row["model"]
            if isinstance(row.get("cwd"), str):
                init_cwd = row["cwd"]
            if isinstance(row.get("permissionMode"), str):
                init_permission_mode = row["permissionMode"]
            continue

        if ev_type == "rate_limit_event":
            info = row.get("rate_limit_info")
            if isinstance(info, dict):
                snap_entry = {
                    "rate_limit_info": info,
                    "written_at": row.get("written_at") if isinstance(row.get("written_at"), str) else None,
                }
                rate_limit_snapshot = snap_entry
                if len(rate_limit_snapshots) < 32:
                    rate_limit_snapshots.append(snap_entry)
            continue

        if ev_type == "assistant":
            msg = row.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        txt = block.get("text")
                        if isinstance(txt, str) and txt.strip():
                            if len(steps) < MAX_STEPS:
                                preview, _ = _clip_with_flag(txt.strip(), 1200)
                                steps.append({"kind": "commentary", "text": preview, "_full_hash": hash(txt.strip())})
                            else:
                                steps_truncated = True
                    elif btype == "tool_use":
                        tool_name = str(block.get("name") or "tool")
                        raw_tid = block.get("id")
                        tool_id = str(raw_tid) if isinstance(raw_tid, str) and raw_tid else f"tool-{tool_count + command_count + 1}"
                        if tool_id in seen_tool_ids:
                            continue
                        seen_tool_ids.add(tool_id)
                        inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                        if tool_name == "Bash":
                            command_count += 1
                            raw_cmd = inp.get("command")
                            raw_desc = inp.get("description")
                            cmd_text = (
                                raw_cmd
                                if isinstance(raw_cmd, str) and raw_cmd.strip()
                                else (
                                    raw_desc.strip()
                                    if isinstance(raw_desc, str) and raw_desc.strip()
                                    else "(unknown command)"
                                )
                            )
                            if inp.get("run_in_background") is True and not bg_bash_warned:
                                bg_bash_warned = True
                                warnings.append("检测到 Bash 使用 run_in_background（后台子进程结果可能未完整捕获）")
                            step_obj = {
                                "kind": "command",
                                "id": tool_id,
                                "command": clip(cmd_text, 4096),
                                "output": "",
                                "output_truncated": False,
                                "exit_code": None,
                                "status": "in_progress",
                                "duration_ms": None,
                            }
                        else:
                            summary = _summarize_claude_cli_tool(tool_name, inp)
                            tool_count += 1
                            step_obj = {
                                "kind": "tool",
                                "id": tool_id,
                                "tool_name": tool_name,
                                "summary": summary,
                                "status": "in_progress",
                                "duration_ms": None,
                                "output": "",
                                "output_truncated": False,
                                "error": None,
                            }
                        if len(steps) < MAX_STEPS:
                            steps.append(step_obj)
                            tool_steps[tool_id] = step_obj
                        else:
                            steps_truncated = True
                        if tool_name in CLAUDE_CLI_WRITE_TOOLS:
                            fp = inp.get("file_path") or inp.get("path")
                            if isinstance(fp, str) and fp.strip():
                                pending_file_writes[tool_id] = (fp.strip(), "add" if tool_name == "Write" else "update")
            continue

        if ev_type == "user":
            msg = row.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = str(block.get("tool_use_id") or "")
                    step_obj = tool_steps.get(tid)
                    is_err = bool(block.get("is_error"))
                    raw_out = _extract_claude_cli_tool_result_text(block.get("content"))
                    out_preview, out_trunc = _clip_with_flag(raw_out, OUTPUT_LIMIT)
                    if step_obj is not None:
                        step_obj["status"] = "failed" if is_err else "completed"
                        if step_obj.get("kind") == "command":
                            if is_err:
                                m_code = BASH_EXIT_CODE_RE.search(raw_out)
                                step_obj["exit_code"] = int(m_code.group(1)) if m_code else None
                            else:
                                step_obj["exit_code"] = 0
                            step_obj["output"] = out_preview or ("command blocked or failed" if is_err else "")
                            step_obj["output_truncated"] = out_trunc
                        elif is_err:
                            step_obj["error"] = out_preview or "tool error"
                        else:
                            step_obj["output"] = out_preview
                            step_obj["output_truncated"] = out_trunc
                    if not is_err and tid in pending_file_writes:
                        clean_fp, ch_type = pending_file_writes.pop(tid)
                        if clean_fp not in seen_files:
                            seen_files.add(clean_fp)
                            file_count += 1
                            if len(steps) < MAX_STEPS:
                                steps.append({"kind": "file_change", "path": clean_fp, "change_type": ch_type})
                    elif is_err:
                        pending_file_writes.pop(tid, None)
            continue

        if ev_type == "result":
            result_count += 1
            if isinstance(sid, str) and THREAD.fullmatch(sid):
                result_tid = sid
                if not thread_id:
                    thread_id = sid
            is_err = bool(row.get("is_error"))
            subtype = row.get("subtype") if isinstance(row.get("subtype"), str) else ""
            result_status = "ERROR" if (is_err or (subtype and subtype != "success")) else "SUCCESS"
            nt = row.get("num_turns")
            if isinstance(nt, int):
                result_num_turns = nt
            dur_ms = row.get("duration_ms")
            if isinstance(dur_ms, (int, float)) and not isinstance(dur_ms, bool) and dur_ms >= 0:
                duration_seconds = round(float(dur_ms) / 1000.0, 2)
            cost = row.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                total_cost_usd = round(float(cost), 6)

            denials = row.get("permission_denials")
            if isinstance(denials, list):
                for item in denials[:20]:
                    if isinstance(item, dict):
                        name = str(item.get("tool_name") or item.get("action") or "blocked").strip()[:80]
                        denied_actions.append({"tool_name": name})
                    elif isinstance(item, str) and item.strip():
                        denied_actions.append({"tool_name": item.strip()[:80]})

            u = row.get("usage")
            if isinstance(u, dict):
                raw_usage = dict(u)
            norm_u = _normalize_claude_cli_usage(u)
            if norm_u:
                usage = norm_u

            res_text = row.get("result")
            if isinstance(res_text, str) and res_text:
                reply_full = res_text

            errs = row.get("errors")
            err_str = ""
            if isinstance(errs, list) and errs:
                err_str = "; ".join(str(e) for e in errs if e)
            elif is_err and isinstance(res_text, str) and res_text.strip():
                err_str = res_text.strip()

            if result_status == "SUCCESS":
                if not reply_full.strip():
                    outcome = "failed"
                    if denied_actions:
                        failure_reason = "permission_denied_empty_response"
                        actions = ", ".join(str(a.get("tool_name") or "blocked") for a in denied_actions[:5])
                        error_message = f"Claude CLI refused action ({actions}) and returned no reply"
                    else:
                        failure_reason = "empty_response"
                        error_message = "Claude CLI returned an empty response"
                else:
                    outcome = "completed"
                    if denied_actions:
                        actions = ", ".join(str(a.get("tool_name") or "blocked") for a in denied_actions[:5])
                        warnings.append(f"执行期间有受限动作被拦截：{actions}")
            else:
                outcome = "failed"
                failure_reason = subtype or "claude_cli_error"
                error_message = clip(err_str or f"Claude CLI failed ({failure_reason})", 4096)
                if len(steps) < MAX_STEPS:
                    steps.append({"kind": "error", "message": error_message})

    if init_tid and result_tid and init_tid != result_tid:
        outcome = "failed"
        failure_reason = "thread_identity_mismatch"
        error_message = f"Claude CLI init session_id ({init_tid}) != result session_id ({result_tid})"
    if oversized_lines:
        warnings.append(f"跳过 {oversized_lines} 行超长原始事件日志（超过 4 MiB 单行上限）")
    if steps_truncated:
        warnings.append(f"执行步骤超过 {MAX_STEPS} 条上限，已截断后续步骤显示")

    # Never leave dangling `in_progress` steps once a terminal result has been recorded.
    if result_count > 0:
        for st in steps:
            if st.get("status") == "in_progress":
                st["status"] = "failed"
                if st.get("kind") == "command":
                    st["exit_code"] = None

    # Deduplicate trailing commentary step if it duplicates the final reply text.
    if outcome == "completed" and reply_full.strip() and steps:
        last_step = steps[-1]
        if last_step.get("kind") == "commentary" and last_step.get("_full_hash") == hash(reply_full.strip()):
            steps.pop()
    for st in steps:
        st.pop("_full_hash", None)

    is_ok = outcome == "completed"
    reply_preview, reply_trunc = _clip_with_flag(reply_full, REPLY_LIMIT) if is_ok else ("", False)
    return {
        "thread_id": thread_id,
        "steps": steps,
        "command_count": command_count,
        "web_search_count": 0,
        "file_change_count": file_count,
        "tool_count": tool_count,
        "final_reply": reply_preview,
        "final_reply_truncated": reply_trunc,
        "last_message": reply_preview,
        "last_message_truncated": reply_trunc,
        "full_response": reply_full if (include_full_response and is_ok) else "",
        "usage": usage,
        "raw_usage": raw_usage,
        "outcome": outcome,
        "error_message": error_message,
        "failure_reason": failure_reason,
        "duration_seconds": duration_seconds,
        "denied_actions": denied_actions,
        "warnings": warnings,
        "init_model": init_model,
        "init_cwd": init_cwd,
        "init_permission_mode": init_permission_mode,
        "result_count": result_count,
        "result_status": result_status,
        "result_num_turns": result_num_turns,
        "result_conversation_id": result_tid,
        "oversized_lines": oversized_lines,
        "rate_limit_snapshot": rate_limit_snapshot,
        "rate_limit_snapshots": rate_limit_snapshots,
        "total_cost_usd": total_cost_usd,
    }


def classify_claude_cli_terminal(
    parsed: dict,
    exit_code: int | None,
    stderr_text: str = "",
    *,
    expected_model: str | None = None,
    expected_thread_id: str | None = None,
) -> tuple[str, str | None, str | None, list[str], str]:
    """Apply strict terminal truth table for official Claude Code CLI dispatches."""
    warnings = list(parsed.get("warnings") or [])
    full_response = parsed.get("full_response") or parsed.get("final_reply") or ""

    if parsed.get("denied_actions"):
        actions = ", ".join(
            str(a.get("tool_name") or a.get("action") or "blocked") for a in parsed["denied_actions"][:5]
        )
        warn_msg = f"执行期间有受限动作被拦截：{actions}"
        if warn_msg not in warnings:
            warnings.append(warn_msg)

    if parsed.get("result_count", 0) > 1:
        return (
            "failed",
            "multiple_results",
            f"Claude CLI emitted {parsed.get('result_count')} result events in a single dispatch",
            warnings,
            "",
        )

    if parsed.get("failure_reason") == "thread_identity_mismatch":
        return (
            "failed",
            "thread_identity_mismatch",
            parsed.get("error_message") or "Claude CLI init/result session_id mismatch",
            warnings,
            "",
        )

    # Check early process crash / missing result BEFORE model_mismatch so CLI flag/auth stderr isn't hidden.
    if exit_code not in (0, None) and parsed.get("result_count", 0) == 0:
        msg = (
            parsed.get("error_message")
            or stderr_text.strip()
            or f"Claude CLI exited with code {exit_code}"
        )
        return ("failed", parsed.get("failure_reason") or "nonzero_exit", msg, warnings, "")

    if parsed.get("result_count", 0) == 0:
        if parsed.get("oversized_lines", 0) > 0:
            return (
                "failed",
                "oversized_event_no_result",
                "Claude CLI event exceeded maximum line size and no valid result was recorded",
                warnings,
                "",
            )
        msg = (
            "Process exited without a recorded Claude CLI result event after restart."
            + (f" {stderr_text.strip()}" if stderr_text.strip() else "")
            if exit_code is None
            else (stderr_text.strip() or "Claude CLI exited without emitting a terminal result")
        )
        return ("failed", "missing_result", msg, warnings, "")

    init_model = parsed.get("init_model")
    if expected_model and not _claude_cli_model_matches(init_model, expected_model):
        return (
            "failed",
            "model_mismatch",
            f"Claude CLI launched unexpected or missing model {init_model!r} (expected {expected_model!r})",
            warnings,
            "",
        )

    observed_tid = parsed.get("thread_id")
    if expected_thread_id and observed_tid and observed_tid != expected_thread_id:
        return (
            "failed",
            "resume_thread_mismatch",
            f"Claude CLI resumed unexpected session {observed_tid} (expected {expected_thread_id})",
            warnings,
            "",
        )

    if exit_code not in (0, None):
        msg = (
            parsed.get("error_message")
            or stderr_text.strip()
            or f"Claude CLI exited with code {exit_code}"
        )
        return ("failed", parsed.get("failure_reason") or "nonzero_exit", msg, warnings, "")

    if parsed.get("outcome") == "completed" and full_response.strip():
        return ("completed", None, None, warnings, full_response)

    reason = parsed.get("failure_reason") or "claude_cli_error"
    msg = parsed.get("error_message") or stderr_text.strip() or "Claude CLI did not complete cleanly"
    return ("failed", reason, msg, warnings, "")


def parse_events_for_provider(path: Path | None, provider=PROVIDER_CODEX, *, include_full_response=False):
    if provider in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY):
        return parse_claude_events(path, include_full_response=include_full_response)
    if provider == PROVIDER_CLAUDE_CLI:
        return parse_claude_cli_events(path, include_full_response=include_full_response)
    return parse_events(path)
