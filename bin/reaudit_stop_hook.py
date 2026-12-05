#!/usr/bin/env python3
"""Antigravity Stop hook for Codex Monitor: two-tier Codex audit/re-audit guard.

Tier 1 (post-audit re-audit):
  After reading a Codex dispatch result in this conversation, any substantive
  code/config edit in the current turn triggers one gentle reminder if the model
  neither proposed a follow-up dispatch nor asked the user about a re-audit.

Tier 2 (first-pass audit when Codex has not been used yet):
  Even if the user never mentioned Codex in this conversation, substantial logic
  code edits in the current turn (>= 60 changed lines across >= 1 logic file, OR
  >= 3 distinct logic files with >= 25 total changed lines, excluding docs and
  pure CSS/styling) trigger at most ONE gentle reminder per conversation so the
  model asks in one closing line whether the user wants a first-pass Codex audit.

Fails open (outputs `{}`) on any error, non-normal termination, active continuation,
running background tasks, user opt-out, or Dots anti-recursion sessions.
Compatible with macOS system Python 3.9+ using stdlib only.
"""

from __future__ import annotations

import difflib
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

TIER2_STYLE_SUFFIXES = frozenset({".css", ".scss", ".sass", ".less"})

TIER2_SINGLE_FILE_LINES = 60
TIER2_MULTI_FILE_COUNT = 3
TIER2_MULTI_FILE_LINES = 25

OPT_OUT_RE = re.compile(
    r"(?:"
    r"(?:不用|不需要|别|不要|跳过|免去|先别|先不用).{0,6}(?:复审|再审|审计|二轮|派单|找\s*codex|调\s*codex|用\s*codex|codex)"
    r"|skip\s+(?:codex|audit|re-?audit|follow-?up\s+audit)"
    r"|no\s+(?:codex|audit|re-?audit|follow-?up\s+audit)"
    r"|don'?t\s+(?:ask|call|use|dispatch)\s+codex"
    r"|do\s+not\s+(?:ask|call|use|dispatch)\s+codex"
    r")",
    re.IGNORECASE,
)

AUDIT_MENTION_RE = re.compile(
    r"(?:"
    r"复审|再审|首轮审计|代码审计|安全审计|红队评审|二轮|二次审计|闭合核验|闭合审计|挂单|审批卡|弹卡|挂一张|挂个单"
    r"|re-?audit|first-?pass\s+(?:codex\s+)?audit|verification\s+(?:dispatch|card|audit)"
    r"|codex.{0,16}(?:审计|评审|复核|把关|红队|audit|review|check)"
    r"|(?:审计|评审|复核|把关|红队|audit|review).{0,16}codex"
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


def _decode_arg(value: Any) -> Any:
    if isinstance(value, (list, dict, bool, int, float)) or value is None:
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped[0] in ('"', "[", "{"):
            try:
                return json.loads(stripped)
            except Exception:
                return value
    return value


def _is_substantive_code_path(raw_path: str, *, exclude_styles: bool = False) -> bool:
    if not raw_path:
        return False
    norm = raw_path.replace("\\", "/")
    lower = norm.lower()
    if any(part in lower for part in IGNORED_PATH_PARTS):
        return False
    suffix = Path(lower).suffix
    if suffix in IGNORED_SUFFIXES:
        return False
    if exclude_styles and suffix in TIER2_STYLE_SUFFIXES:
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


def _diff_line_count(old_text: Any, new_text: Any) -> int:
    old_lines = str(old_text or "").splitlines()
    new_lines = str(new_text or "").splitlines()
    if not old_lines:
        return len(new_lines)
    if not new_lines:
        return len(old_lines)
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")


def _estimate_changed_lines(tool_name: str, args: dict[str, Any]) -> int:
    if tool_name in ("write_file", "write_to_file"):
        raw_content = args.get("Content")
        if raw_content is None:
            raw_content = args.get("CodeContent")
        if raw_content is None:
            raw_content = args.get("content")
        decoded = _decode_arg(raw_content)
        if isinstance(decoded, str) and decoded:
            return max(1, len(decoded.splitlines()))
        return 1

    if tool_name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
        raw_batch = args.get("Edits")
        if raw_batch is None:
            raw_batch = args.get("ReplacementChunks")
        if raw_batch is None:
            raw_batch = args.get("edits")
        if raw_batch is not None:
            batch = _decode_arg(raw_batch)
            if isinstance(batch, list) and batch:
                total = 0
                for item in batch:
                    if not isinstance(item, dict):
                        continue
                    old_val = item.get("Target")
                    if old_val is None:
                        old_val = item.get("TargetContent")
                    new_val = item.get("Replacement")
                    if new_val is None:
                        new_val = item.get("ReplacementContent")
                    total += _diff_line_count(old_val, new_val)
                return max(1, total)

        old_raw = args.get("Target")
        if old_raw is None:
            old_raw = args.get("TargetContent")
        new_raw = args.get("Replacement")
        if new_raw is None:
            new_raw = args.get("ReplacementContent")
        if old_raw is not None or new_raw is not None:
            old_dec = _decode_arg(old_raw) if old_raw is not None else ""
            new_dec = _decode_arg(new_raw) if new_raw is not None else ""
            return max(1, _diff_line_count(old_dec, new_dec))

    return 1


def _load_full_steps(transcript_path: Path, needed_indices: set[int]) -> dict[int, dict[str, Any]]:
    if not needed_indices:
        return {}
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return {}
    found: dict[int, dict[str, Any]] = {}
    try:
        for line in full_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if not isinstance(row, dict):
                continue
            idx = row.get("step_index")
            if isinstance(idx, int) and idx in needed_indices:
                found[idx] = row
                if len(found) == len(needed_indices):
                    break
    except Exception:
        return found
    return found


def _is_dots_restricted(text: str) -> bool:
    low = text.lower()
    if "source: dots" not in low and '"source": "dots"' not in low:
        return False
    return "allow_codex_escalation: true" not in low and '"allow_codex_escalation": true' not in low


def _format_shown_files(paths: list[str]) -> str:
    unique_names: list[str] = []
    for path in paths:
        name = Path(path.replace("\\", "/")).name or path
        if name not in unique_names:
            unique_names.append(name)
    shown = ", ".join(unique_names[:4])
    if len(unique_names) > 4:
        shown += f" (+{len(unique_names) - 4} more)"
    return shown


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

    parsed_steps: list[tuple[int, dict[str, Any]]] = []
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
        parsed_steps.append((step_idx, step))

    first_user_checked = False
    last_user_step = -1
    user_opted_out_current = False
    user_ever_opted_out = False
    last_codex_result_step = -1
    last_codex_propose_step = -1
    prior_first_pass_offered = False
    last_planner_text = ""
    last_planner_step = -1
    last_planner_truncated = False

    # First pass: locate turn boundary, Codex activity, opt-outs, and truncated edit steps.
    for step_idx, step in parsed_steps:
        step_type = str(step.get("type") or "")
        if step_type == "USER_INPUT":
            content = str(step.get("content") or "")
            if not first_user_checked:
                first_user_checked = True
                if _is_dots_restricted(content):
                    return {}
            if step.get("source") in ("USER_EXPLICIT", None, ""):
                last_user_step = step_idx
                opted = bool(OPT_OUT_RE.search(content))
                user_opted_out_current = opted
                if opted:
                    user_ever_opted_out = True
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
                    tname, _ = _extract_tool_info(tc)
                    if tname == "get_codex_dispatch_result":
                        last_codex_result_step = step_idx
                    elif tname == "propose_codex_dispatch":
                        last_codex_propose_step = step_idx

    if user_opted_out_current:
        return {}

    # Check if an earlier turn (before current user turn) already offered a first-pass Codex audit.
    if last_codex_result_step < 0:
        for step_idx, step in parsed_steps:
            if step_idx >= last_user_step:
                break
            if str(step.get("type") or "") == "PLANNER_RESPONSE":
                txt = str(step.get("content") or "")
                if txt and AUDIT_MENTION_RE.search(txt):
                    prior_first_pass_offered = True
                    break

    # Identify truncated steps we need full data for (closing text or current-turn edit tool_calls).
    cutoff = max(last_user_step, last_codex_result_step, last_codex_propose_step)
    needed_full_steps: set[int] = set()
    if last_planner_truncated and last_planner_step >= 0:
        needed_full_steps.add(last_planner_step)
    for step_idx, step in parsed_steps:
        if step_idx <= cutoff or str(step.get("type") or "") != "PLANNER_RESPONSE":
            continue
        truncated = step.get("truncated_fields") or []
        if isinstance(truncated, list) and "tool_calls" in truncated:
            for tc in step.get("tool_calls") or []:
                if isinstance(tc, dict) and str(tc.get("name") or "") in EDIT_TOOLS:
                    needed_full_steps.add(step_idx)
                    break

    full_steps = _load_full_steps(transcript_path, needed_full_steps)

    # Collect current-turn edits after cutoff (using untruncated tool_calls when available).
    tier1_paths: list[str] = []
    tier2_paths: list[str] = []
    tier2_changed_lines = 0

    for step_idx, step in parsed_steps:
        if step_idx <= cutoff or str(step.get("type") or "") != "PLANNER_RESPONSE":
            continue
        effective_step = full_steps.get(step_idx, step)
        tool_calls = effective_step.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            tname, args = _extract_tool_info(tc)
            edit_path = _extract_edit_path(tname, args)
            if not edit_path:
                continue
            if _is_substantive_code_path(edit_path, exclude_styles=False):
                tier1_paths.append(edit_path)
            if _is_substantive_code_path(edit_path, exclude_styles=True):
                tier2_paths.append(edit_path)
                tier2_changed_lines += _estimate_changed_lines(tname, args)

    closing_text = last_planner_text
    if last_planner_truncated and last_planner_step in full_steps:
        full_content = str(full_steps[last_planner_step].get("content") or "")
        if full_content:
            closing_text = full_content

    if closing_text and AUDIT_MENTION_RE.search(closing_text):
        return {}

    # Tier 1: Post-audit closure (Codex was already consulted earlier in this conversation).
    if last_codex_result_step >= 0:
        if not tier1_paths:
            return {}
        shown = _format_shown_files(tier1_paths)
        return {
            "decision": "continue",
            "reason": (
                f"[Codex Re-Audit Guard] You modified code/config files ({shown}) in this turn after reading "
                "a Codex dispatch result, without proposing a follow-up dispatch or asking the user about a "
                "verification re-audit. Before concluding, add one concise bold closing line asking the user "
                "whether to pop a read-only Codex verification card (ask first, then pop the card once they "
                "confirm), or briefly state why a re-audit is unnecessary (e.g., trivial/cosmetic edit or "
                "already converged)."
            ),
        }

    # Tier 2: First-pass audit guard (Codex has not been consulted or proposed yet in this conversation).
    if last_codex_propose_step >= 0 or user_ever_opted_out or prior_first_pass_offered:
        return {}

    unique_tier2_files = len({p.replace("\\", "/") for p in tier2_paths})
    hit_single_big = unique_tier2_files >= 1 and tier2_changed_lines >= TIER2_SINGLE_FILE_LINES
    hit_multi_coord = unique_tier2_files >= TIER2_MULTI_FILE_COUNT and tier2_changed_lines >= TIER2_MULTI_FILE_LINES

    if not (hit_single_big or hit_multi_coord):
        return {}

    shown = _format_shown_files(tier2_paths)
    return {
        "decision": "continue",
        "reason": (
            f"[Codex First-Pass Audit Guard] You made substantial logic code edits in this turn "
            f"({unique_tier2_files} file(s), ~{tier2_changed_lines} changed lines: {shown}) in a conversation "
            "that has not consulted Codex yet. Before concluding, add one concise bold closing line asking "
            "the user whether to pop a read-only Codex first-pass audit card (ask first, then pop the card "
            "once they confirm), or briefly note why an audit is unnecessary (e.g., purely mechanical refactor)."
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
