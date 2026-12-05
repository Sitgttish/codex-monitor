#!/usr/bin/env python3
"""Antigravity Stop hook for Codex Monitor: catches forgotten post-audit re-audits.

Fails open (outputs `{}`) on any error, non-normal termination, active continuation,
running background tasks, user opt-out, Dots anti-recursion sessions, or turns that
did not make substantive code/config edits after reading a Codex dispatch result.
Compatible with macOS system Python 3.9+ using stdlib only.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }
)

IGNORED_PATH_PARTS = (
    "/_handoffs/",
    "/notify_queue/",
    "/.gemini/antigravity/brain/",
    "/.git/",
)

IGNORED_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".ico",
        ".log",
        ".csv",
    }
)

OPT_OUT_RE = re.compile(
    r"(?:"
    r"(?:不用|不需要|别|不要|跳过|免去|先别|先不用).{0,6}(?:复审|再审|二轮|派单|找\s*codex|调\s*codex|用\s*codex|codex)"
    r"|skip\s+(?:codex|re-?audit|follow-?up\s+audit)"
    r"|no\s+(?:codex|re-?audit|follow-?up\s+audit)"
    r"|don'?t\s+(?:ask|call|use|dispatch)\s+codex"
    r"|do\s+not\s+(?:ask|call|use|dispatch)\s+codex"
    r")",
    re.IGNORECASE,
)

FOLLOWUP_MENTION_RE = re.compile(
    r"(?:"
    r"复审|再审|二轮|二次审计|闭合核验|闭合审计|挂单|审批卡|弹卡|挂一张|挂个单"
    r"|re-?audit|verification\s+(?:dispatch|card|audit)"
    r"|follow-?up.{0,24}(?:codex|audit|review|dispatch|card)"
    r"|propose_codex_dispatch"
    r"|(?:无需|不用|跳过|省略|不再).{0,12}(?:复审|审计|codex|派单)"
    r")",
    re.IGNORECASE,
)


def _unquote(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        return str(value)
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded
        except Exception:
            pass
    return text


def _is_substantive_code_path(raw_path: str) -> bool:
    if not raw_path:
        return False
    norm = raw_path.replace("\\", "/")
    lower = norm.lower()
    if any(part in lower for part in IGNORED_PATH_PARTS):
        return False
    suffix = Path(lower).suffix
    if suffix in IGNORED_SUFFIXES:
        return False
    return True


def _extract_tool_info(tc: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    name = str(tc.get("name") or "")
    args = tc.get("args")
    if not isinstance(args, dict):
        args = {}
    if name == "call_mcp_tool":
        mcp_tool = _unquote(args.get("ToolName", ""))
        return (mcp_tool, args)
    return (name, args)


def _extract_edit_path(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name not in EDIT_TOOLS:
        return ""
    for key in ("Path", "TargetFile", "AbsolutePath", "path", "target_file"):
        if key in args and args[key]:
            return _unquote(args[key])
    return ""


def _read_full_content(transcript_path: Path, step_index: int) -> str:
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return ""
    try:
        for line in full_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("step_index") == step_index:
                return str(row.get("content") or "")
    except Exception:
        return ""
    return ""


def _is_dots_restricted(text: str) -> bool:
    low = text.lower()
    if "source: dots" not in low and '"source": "dots"' not in low:
        return False
    return "allow_codex_escalation: true" not in low and '"allow_codex_escalation": true' not in low


def evaluate_stop_event(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}

    term_reason = payload.get("terminationReason")
    if term_reason and term_reason != "NO_TOOL_CALL":
        return {}
    if payload.get("continuationActive"):
        return {}
    if payload.get("fullyIdle") is False:
        return {}

    last_user_input = str(payload.get("lastUserInput") or "")
    if last_user_input and OPT_OUT_RE.search(last_user_input):
        return {}

    transcript_raw = str(payload.get("transcriptPath") or "").strip()
    if not transcript_raw:
        return {}
    transcript_path = Path(transcript_raw)
    if not transcript_path.is_file():
        return {}

    try:
        lines = transcript_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return {}

    first_user_checked = False
    last_user_step = -1
    user_opted_out = False
    last_codex_result_step = -1
    last_codex_propose_step = -1
    edits: list[tuple[int, str]] = []
    last_planner_text = ""
    last_planner_step = -1
    last_planner_truncated = False

    for line_no, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            step = json.loads(raw)
        except Exception:
            continue
        if not isinstance(step, dict):
            continue

        step_idx = step.get("step_index")
        if not isinstance(step_idx, int):
            step_idx = line_no
        step_type = str(step.get("type") or "")

        if step_type == "USER_INPUT":
            content = str(step.get("content") or "")
            if not first_user_checked:
                first_user_checked = True
                if _is_dots_restricted(content):
                    return {}
            if step.get("source") in ("USER_EXPLICIT", None, ""):
                last_user_step = step_idx
                user_opted_out = bool(OPT_OUT_RE.search(content))
            continue

        if step_type == "PLANNER_RESPONSE":
            if "content" in step and step["content"] is not None:
                last_planner_text = str(step["content"])
                last_planner_step = step_idx
                truncated = step.get("truncated_fields") or []
                last_planner_truncated = isinstance(truncated, list) and "content" in truncated

            tool_calls = step.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname, args = _extract_tool_info(tc)
                    if tname == "get_codex_dispatch_result":
                        last_codex_result_step = step_idx
                    elif tname == "propose_codex_dispatch":
                        last_codex_propose_step = step_idx
                    else:
                        edit_path = _extract_edit_path(tname, args)
                        if _is_substantive_code_path(edit_path):
                            edits.append((step_idx, edit_path))

    if user_opted_out or last_codex_result_step < 0:
        return {}

    cutoff = max(last_user_step, last_codex_result_step, last_codex_propose_step)
    pending_edits = [path for (s, path) in edits if s > cutoff]
    if not pending_edits:
        return {}

    closing_text = last_planner_text
    if last_planner_truncated and last_planner_step >= 0:
        full_text = _read_full_content(transcript_path, last_planner_step)
        if full_text:
            closing_text = full_text

    if closing_text and FOLLOWUP_MENTION_RE.search(closing_text):
        return {}

    unique_names: list[str] = []
    for path in pending_edits:
        name = Path(path.replace("\\", "/")).name or path
        if name not in unique_names:
            unique_names.append(name)
    shown = ", ".join(unique_names[:4])
    if len(unique_names) > 4:
        shown += f" (+{len(unique_names) - 4} more)"

    return {
        "decision": "continue",
        "reason": (
            f"[Codex Re-Audit Guard] You modified code/config files ({shown}) in this turn after reading "
            "a Codex dispatch result, without proposing a follow-up dispatch or asking the user about a "
            "verification re-audit. Before concluding, add one concise closing line asking the user "
            "whether to pop a read-only Codex verification card (ask first, then pop the card once they "
            "confirm), or briefly state why a re-audit is unnecessary (e.g., trivial/cosmetic edit or "
            "already converged)."
        ),
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = evaluate_stop_event(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
