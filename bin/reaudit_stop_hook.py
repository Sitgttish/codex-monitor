#!/usr/bin/env python3
"""Antigravity Stop hook for Codex Monitor: hardened two-tier audit/re-audit guard.

Tier 1 (post-audit closure):
  After reading a confirmed `status == "completed"` result from Codex Monitor's
  `get_codex_dispatch_result`, any confirmed substantive code/config mutation in
  the current turn (after the latest user input / completed result / proposal)
  triggers one gentle reminder if the current turn's final reply neither asks
  about a follow-up verification dispatch nor explains why it is skipped.
  Tier 1 never runs line diffs.

Tier 2 (first-pass audit when Codex has not been consulted or proposed yet):
  Even if the user never mentioned Codex, substantial logic code mutations in the
  current turn (>= 60 changed lines in >= 1 logic file, OR >= 3 distinct logic
  files with >= 25 total changed lines; excluding docs, handoffs, and pure CSS)
  trigger at most ONCE per conversation (enforced via both an atomic per-
  conversation marker and prior-turn organic offer/opt-out detection).

Fails open (`{}`) on any malformed boundary, missing required Stop fields,
active continuation, running background tasks, internal timeout deadline,
user opt-out, or Dots/AgentBridge/unattended anti-recursion origins.
Compatible with macOS system Python 3.9+ using stdlib only.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import posixpath
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote as url_unquote, urlparse

EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }
)

MONITOR_SERVER_NAMES = frozenset({"codex-monitor_monitor"})

EAGER_RESULT_TOOLS = frozenset(
    {
        "mcp_codex-monitor_monitor_get_codex_dispatch_result",
        "mcp_codex_monitor_monitor_get_codex_dispatch_result",
    }
)

EAGER_PROPOSE_TOOLS = frozenset(
    {
        "mcp_codex-monitor_monitor_propose_codex_dispatch",
        "mcp_codex_monitor_monitor_propose_codex_dispatch",
    }
)

IGNORED_DIR_COMPONENTS = frozenset({"_handoffs", "notify_queue", ".git"})

CONFIG_BASENAMES = frozenset(
    {
        "requirements.txt",
        "constraints.txt",
        "cmakelists.txt",
        "dockerfile",
        "makefile",
        "procfile",
    }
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

STYLE_SUFFIXES = frozenset({".css", ".scss", ".sass", ".less"})

TIER2_SINGLE_FILE_LINES = 60
TIER2_MULTI_FILE_COUNT = 3
TIER2_MULTI_FILE_LINES = 25

MAX_DIFF_LINES = 4000
MAX_JSONL_LINE_BYTES = 8 * 1024 * 1024
MAX_STATE_MARKERS = 500
DEFAULT_DEADLINE_SECONDS = 3.2

DELTA_RESULT_RE = re.compile(r"\(\+(\d+)/-(\d+)\s+lines?\)")
SAVED_OUTPUT_RE = re.compile(r"saved to:\s*(file://[^\s]+)")

NEGATED_OPT_OUT_RE = re.compile(
    r"(?:"
    r"\b(?:don'?t|do\s+not|never)\s+(?:skip|omit|bypass|drop)\s+(?:the\s+|a\s+|any\s+)?(?:codex\s+)?(?:re-?audit|audit|review|verification)\b"
    r"|(?:别|不要|切勿|不能)(?:跳过|省略|免去|忽略).{0,6}(?:codex|复审|再审|审计|复核)"
    r")",
    re.IGNORECASE,
)

OPT_OUT_RE = re.compile(
    r"(?:"
    r"(?:不用|不需要|不必|别|不要|跳过|免去|先别|先不用|暂不|不找|不挂).{0,8}(?:复审|再审|审计|二轮|派单|挂单|审批卡|找\s*codex|调\s*codex|用\s*codex|codex)"
    r"|\bskip\s+(?:the\s+|a\s+|any\s+)?(?:codex\s+)?(?:re-?audit|audit|follow-?up\s+audit|verification)\b"
    r"|\bskip\s+codex\b"
    r"|\bno\s+(?:need\s+(?:for\s+)?)?(?:a\s+|the\s+)?(?:codex\s+)?(?:re-?audit|audit|follow-?up\s+audit)\b"
    r"|\bno\s+codex\b"
    r"|\b(?:don'?t|do\s+not)\s+(?:ask|call|use|dispatch|run|bother(?:\s+with)?|consult)\s+(?:for\s+)?(?:a\s+|the\s+)?codex\b"
    r")",
    re.IGNORECASE,
)

SHORT_DECLINE_RE = re.compile(
    r"^\s*(?:不用了?|先不用了?|算了|不了|不必了?|跳过|先跳过|不用挂了?|不用审了?|不挂了?|no\s+thanks?|nope|nah|pass|skip(?:\s+it)?|no)\s*[。.!！~～]*\s*$",
    re.IGNORECASE,
)

CLOSING_OFFER_RE = re.compile(
    r"(?:"
    r"(?:要不要|是否|需不需要|需要|可以|可否|想不想).{0,32}(?:codex|复审|二轮|再审|闭合核验|首轮审计|代码审计|安全审计|审批卡|挂单|挂一张|挂个单|弹卡)"
    r"|(?:codex.{0,22}(?:复审|再审|审计|评审|复核|把关|红队|看一眼|看一下|过一遍|查一下|审一下|audit|review|check)|(?:复审|再审|首轮审计|代码审计|安全审计|闭合核验|审批卡|挂单|挂一张|弹卡).{0,22}codex).{0,28}[？?]"
    r"|(?:挂一张|挂个单|挂单|弹卡|审批卡).{0,24}(?:复审|审计|核验|评审).{0,16}[？?]"
    r"|\b(?:would\s+you\s+like|do\s+you\s+want|want\s+me\s+to|shall\s+i|should\s+i|whether\s+to|like\s+me\s+to)\b.{0,48}\b(?:codex|re-?audit|first-?pass\s+audit|verification\s+(?:card|dispatch|audit))\b"
    r"|\b(?:codex\s+(?:audit|re-?audit|review|verification|check)|re-?audit|first-?pass\s+audit)\b.{0,32}\?"
    r")",
    re.IGNORECASE | re.DOTALL,
)

CLOSING_SKIP_RE = re.compile(
    r"(?:"
    r"(?:无需|不用|不必|跳过|省略|不再|免去|不需要).{0,16}(?:复审|二轮|再审|首轮审计|代码审计|安全审计|codex|派单|挂单)"
    r"|\b(?:no\s+(?:need\s+for\s+)?(?:a\s+)?(?:codex\s+)?(?:re-?audit|audit|follow-?up\s+audit)|(?:codex\s+)?(?:re-?audit|audit)\s+is\s+(?:not\s+needed|unnecessary)|skipping\s+(?:the\s+)?(?:codex\s+)?(?:re-?audit|audit))\b"
    r")",
    re.IGNORECASE,
)

UNATTENDED_ORIGIN_RE = re.compile(
    r"(?:"
    r"(?:^|\n)\s*(?:source|origin)\s*:\s*(?:dots|agentbridge|scheduled|unattended)\b"
    r'|"(?:source|origin)"\s*:\s*"(?:dots|agentbridge|scheduled|unattended)"'
    r")",
    re.IGNORECASE,
)

EXPLICIT_ESCALATION_RE = re.compile(
    r"(?:"
    r"(?:^|\n)\s*allow_codex_escalation\s*:\s*true\b"
    r'|"allow_codex_escalation"\s*:\s*true\b'
    r")",
    re.IGNORECASE,
)


def _deadline() -> float:
    raw = os.environ.get("CODEX_MONITOR_HOOK_DEADLINE", "").strip()
    try:
        secs = float(raw) if raw else DEFAULT_DEADLINE_SECONDS
    except ValueError:
        secs = DEFAULT_DEADLINE_SECONDS
    return time.monotonic() + max(0.2, secs)


def _unquote_compact(value: Any) -> str:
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


def _decode_compact_str(value: Any, *, from_full: bool) -> str | None:
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    if from_full:
        return value
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
            return decoded if isinstance(decoded, str) else None
        except Exception:
            return None
    # Unterminated JSON string in compact transcript means truncated preview.
    if stripped.startswith('"'):
        return None
    return value


def _decode_batch_edits(value: Any, *, from_full: bool) -> list[dict[str, Any]] | None:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not from_full and isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return [item for item in parsed if isinstance(item, dict)]
            except Exception:
                return None
    return None


def _normalize_path(raw_path: str, base_dir: str) -> str:
    if not raw_path:
        return ""
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return ""
    is_abs = norm.startswith("/") or bool(re.match(r"^[A-Za-z]:/", norm))
    if not is_abs and base_dir:
        base_norm = base_dir.replace("\\", "/").rstrip("/")
        norm = f"{base_norm}/{norm}"
    return posixpath.normpath(norm)


def _is_substantive_code_path(norm_path: str, *, exclude_styles: bool = False) -> bool:
    if not norm_path:
        return False
    lower = norm_path.lower()
    parts = [p for p in lower.split("/") if p]
    if any(p in IGNORED_DIR_COMPONENTS for p in parts):
        return False
    for idx in range(len(parts) - 2):
        if parts[idx] == ".gemini" and parts[idx + 1] == "antigravity" and parts[idx + 2] == "brain":
            return False
    basename = parts[-1] if parts else ""
    if basename in CONFIG_BASENAMES:
        return True
    suffix = Path(basename).suffix
    if suffix in IGNORED_SUFFIXES:
        return False
    if exclude_styles and suffix in STYLE_SUFFIXES:
        return False
    return True


def _normalize_monitor_tool(tc: dict[str, Any], *, from_full: bool) -> tuple[str, dict[str, Any]]:
    name = str(tc.get("name") or "")
    args = tc.get("args")
    if not isinstance(args, dict):
        args = {}
    if name == "call_mcp_tool":
        server_val = args.get("ServerName")
        tool_val = args.get("ToolName")
        server = str(server_val) if from_full and isinstance(server_val, str) else _unquote_compact(server_val)
        tool = str(tool_val) if from_full and isinstance(tool_val, str) else _unquote_compact(tool_val)
        if server in MONITOR_SERVER_NAMES and tool in ("get_codex_dispatch_result", "propose_codex_dispatch"):
            return (tool, args)
        return ("other_mcp", args)
    if name in EAGER_RESULT_TOOLS:
        return ("get_codex_dispatch_result", args)
    if name in EAGER_PROPOSE_TOOLS:
        return ("propose_codex_dispatch", args)
    return (name, args)


def _extract_edit_path(tool_name: str, args: dict[str, Any], *, from_full: bool) -> str:
    if tool_name not in EDIT_TOOLS:
        return ""
    for key in ("Path", "TargetFile", "AbsolutePath", "path", "target_file"):
        if key in args and args[key]:
            raw = args[key]
            return raw if from_full and isinstance(raw, str) else _unquote_compact(raw)
    return ""


def _bounded_diff_lines(old_text: str, new_text: str) -> int:
    if old_text == new_text:
        return 0
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    if not old_lines:
        return len(new_lines)
    if not new_lines:
        return len(old_lines)
    if len(old_lines) + len(new_lines) <= MAX_DIFF_LINES:
        sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")
    # Fast O(N) multiset fallback for very large files; never exceeds timeout.
    c_old = Counter(old_lines)
    c_new = Counter(new_lines)
    added = sum((c_new - c_old).values())
    removed = sum((c_old - c_new).values())
    return max(added, removed)


def _parse_reported_delta(result_content: str) -> int | None:
    if not result_content:
        return None
    m = DELTA_RESULT_RE.search(result_content)
    if not m:
        return None
    return max(int(m.group(1)), int(m.group(2)))


def _estimate_changed_lines(
    tool_name: str, args: dict[str, Any], result_content: str, *, from_full: bool
) -> int | None:
    reported = _parse_reported_delta(result_content)
    if reported is not None:
        return reported

    if tool_name in ("write_file", "write_to_file"):
        raw_content = args.get("Content")
        if raw_content is None:
            raw_content = args.get("CodeContent")
        if raw_content is None:
            raw_content = args.get("content")
        decoded = _decode_compact_str(raw_content, from_full=from_full)
        if decoded is None:
            return None
        if not decoded:
            return 0
        return len(decoded.splitlines())

    if tool_name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
        raw_batch = args.get("Edits")
        if raw_batch is None:
            raw_batch = args.get("ReplacementChunks")
        if raw_batch is None:
            raw_batch = args.get("edits")
        if raw_batch is not None:
            batch = _decode_batch_edits(raw_batch, from_full=from_full)
            if batch is None:
                return None
            total = 0
            for item in batch:
                old_val = item.get("Target")
                if old_val is None:
                    old_val = item.get("TargetContent")
                new_val = item.get("Replacement")
                if new_val is None:
                    new_val = item.get("ReplacementContent")
                old_s = "" if old_val is None else str(old_val)
                new_s = "" if new_val is None else str(new_val)
                total += _bounded_diff_lines(old_s, new_s)
            return total

        old_raw = args.get("Target")
        if old_raw is None:
            old_raw = args.get("TargetContent")
        new_raw = args.get("Replacement")
        if new_raw is None:
            new_raw = args.get("ReplacementContent")
        if old_raw is not None or new_raw is not None:
            old_dec = _decode_compact_str(old_raw, from_full=from_full) if old_raw is not None else ""
            new_dec = _decode_compact_str(new_raw, from_full=from_full) if new_raw is not None else ""
            if old_dec is None or new_dec is None:
                return None
            return _bounded_diff_lines(old_dec, new_dec)

    return None


def _is_unattended_origin(text: str) -> bool:
    if not text or not UNATTENDED_ORIGIN_RE.search(text):
        return False
    return not bool(EXPLICIT_ESCALATION_RE.search(text))


def _is_user_opt_out(text: str, *, after_offer: bool = False) -> bool:
    if not text:
        return False
    cleaned = re.sub(r"</?USER_REQUEST>", "", text).strip()
    if not cleaned:
        return False
    if NEGATED_OPT_OUT_RE.search(cleaned):
        # Strip negated refusal spans before checking affirmative opt-out.
        stripped = NEGATED_OPT_OUT_RE.sub(" ", cleaned)
        if OPT_OUT_RE.search(stripped):
            return True
        return False
    if OPT_OUT_RE.search(cleaned):
        return True
    if after_offer and SHORT_DECLINE_RE.match(cleaned):
        return True
    return False


def _closing_slice(text: str) -> str:
    if not text:
        return ""
    tail = text[-900:] if len(text) > 900 else text
    return tail.strip()


def _is_closing_offer(text: str) -> bool:
    tail = _closing_slice(text)
    return bool(tail and CLOSING_OFFER_RE.search(tail))


def _is_closing_skip(text: str) -> bool:
    tail = _closing_slice(text)
    return bool(tail and CLOSING_SKIP_RE.search(tail))


def _extract_dispatch_status(result_content: str, transcript_path: Path) -> str:
    """Return Codex dispatch status ('completed', 'running', 'rejected', ...) or ''."""
    if not result_content:
        return ""
    candidate_text = result_content
    m = SAVED_OUTPUT_RE.search(result_content)
    if m:
        parsed_url = urlparse(m.group(1))
        if parsed_url.scheme == "file" and parsed_url.path:
            out_path = Path(url_unquote(parsed_url.path))
            try:
                allowed_root = (transcript_path.parent.parent / "steps").resolve()
                if not out_path.is_symlink() and out_path.is_file():
                    resolved = out_path.resolve()
                    # Ensure saved output lives under the same conversation's .system_generated/steps/.
                    if str(resolved).startswith(str(allowed_root) + os.sep):
                        with open(resolved, "r", encoding="utf-8", errors="ignore") as fh:
                            candidate_text = fh.read(8192)
            except Exception:
                return ""

    for line in candidate_text.split("\n"):
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("status"), str):
            return str(obj["status"]).lower()
    return ""


def _state_dir() -> Path:
    custom = os.environ.get("CODEX_MONITOR_HOOK_STATE_DIR", "").strip()
    if custom:
        return Path(custom)
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data) / "hook_state"
    return Path(tempfile.gettempdir()) / "codex-monitor-hook-state"


def _tier2_marker_path(conversation_id: str) -> Path | None:
    if not conversation_id:
        return None
    digest = hashlib.sha256(conversation_id.encode("utf-8", errors="ignore")).hexdigest()[:32]
    return _state_dir() / f"t2-{digest}.marker"


def _has_tier2_marker(conversation_id: str) -> bool:
    marker = _tier2_marker_path(conversation_id)
    if marker is None:
        return False
    try:
        return marker.is_file()
    except Exception:
        return False


def _write_tier2_marker(conversation_id: str) -> None:
    marker = _tier2_marker_path(conversation_id)
    if marker is None:
        return
    try:
        sdir = marker.parent
        sdir.mkdir(parents=True, exist_ok=True)
        # Best-effort prune oldest markers if directory grows large.
        existing = list(sdir.glob("t2-*.marker"))
        if len(existing) >= MAX_STATE_MARKERS:
            existing.sort(key=lambda p: p.stat().st_mtime)
            for stale in existing[: max(1, len(existing) - MAX_STATE_MARKERS + 50)]:
                try:
                    stale.unlink()
                except Exception:
                    pass
        fd, tmp_name = tempfile.mkstemp(prefix=".t2-", dir=str(sdir))
        try:
            os.write(fd, b"1\n")
        finally:
            os.close(fd)
        os.replace(tmp_name, marker)
    except Exception:
        return


def _load_full_steps(
    transcript_path: Path, needed_indices: set[int], deadline: float
) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Stream transcript_full.jsonl for exact unique step_index matches within deadline."""
    if not needed_indices:
        return ({}, set())
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file() or full_path.is_symlink():
        return ({}, set())
    found: dict[int, dict[str, Any]] = {}
    duplicates: set[int] = set()
    try:
        with open(full_path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                if time.monotonic() > deadline:
                    break
                if not raw.strip() or len(raw.encode("utf-8", errors="ignore")) > MAX_JSONL_LINE_BYTES:
                    continue
                try:
                    row = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                idx = row.get("step_index")
                if isinstance(idx, int) and idx in needed_indices:
                    if idx in found:
                        duplicates.add(idx)
                    else:
                        found[idx] = row
    except Exception:
        return (found, duplicates)
    for dup in duplicates:
        found.pop(dup, None)
    return (found, duplicates)


def _sanitize_display_name(path: str) -> str:
    raw = Path(path.replace("\\", "/")).name or path
    cleaned = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]+", " ", raw).strip()
    if len(cleaned) > 48:
        cleaned = cleaned[:45] + "..."
    return cleaned or "file"


def _format_shown_files(paths: list[str]) -> str:
    unique_names: list[str] = []
    for path in paths:
        name = _sanitize_display_name(path)
        if name not in unique_names:
            unique_names.append(name)
    shown = ", ".join(unique_names[:4])
    if len(unique_names) > 4:
        shown += f" (+{len(unique_names) - 4} more)"
    return shown


def evaluate_stop_event(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}

    # Require explicit normal, idle, non-continuation Stop event (strict fail-open).
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    if payload.get("continuationActive"):
        return {}
    if payload.get("fullyIdle") is not True:
        return {}

    last_user_input = str(payload.get("lastUserInput") or "")
    if last_user_input and _is_user_opt_out(last_user_input, after_offer=False):
        return {}

    transcript_raw = str(payload.get("transcriptPath") or "").strip()
    if not transcript_raw:
        return {}
    transcript_path = Path(transcript_raw)
    if not transcript_path.is_file() or transcript_path.is_symlink():
        return {}

    conversation_id = str(payload.get("conversationId") or "").strip()
    workspace_root = str(payload.get("cwd") or "").strip()
    if not workspace_root:
        ws = payload.get("workspacePaths")
        if isinstance(ws, list) and ws and isinstance(ws[0], str):
            workspace_root = ws[0]

    deadline = _deadline()

    # Stream compact transcript once, capturing lightweight chronological records.
    user_events: list[dict[str, Any]] = []
    planner_events: list[dict[str, Any]] = []
    # Pending tool calls from the latest PLANNER_RESPONSE awaiting paired GENERIC results:
    pending_tcs: list[dict[str, Any]] = []
    pending_tc_cursor = 0
    seen_step_indices: set[int] = set()
    dup_compact_indices: set[int] = set()
    malformed_rows: list[int] = []

    try:
        with open(transcript_path, "r", encoding="utf-8", errors="ignore") as fh:
            for row_pos, raw in enumerate(fh):
                if time.monotonic() > deadline:
                    return {}
                if not raw.strip():
                    continue
                if len(raw.encode("utf-8", errors="ignore")) > MAX_JSONL_LINE_BYTES:
                    malformed_rows.append(row_pos)
                    continue
                try:
                    step = json.loads(raw)
                except Exception:
                    malformed_rows.append(row_pos)
                    continue
                if not isinstance(step, dict):
                    malformed_rows.append(row_pos)
                    continue

                step_idx = step.get("step_index")
                valid_idx = isinstance(step_idx, int)
                if valid_idx:
                    if step_idx in seen_step_indices:
                        dup_compact_indices.add(step_idx)
                    else:
                        seen_step_indices.add(step_idx)

                step_type = str(step.get("type") or "")
                truncated_fields = step.get("truncated_fields")
                trunc_set = set(truncated_fields) if isinstance(truncated_fields, list) else set()

                if step_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    content = str(step.get("content") or "")
                    if _is_unattended_origin(content):
                        return {}
                    if step_type == "USER_INPUT":
                        pending_tcs = []
                        pending_tc_cursor = 0
                        user_events.append(
                            {
                                "row": row_pos,
                                "step_index": step_idx if valid_idx else None,
                                "source": str(step.get("source") or ""),
                                "content": content,
                                "content_truncated": "content" in trunc_set,
                            }
                        )
                    continue

                if step_type == "PLANNER_RESPONSE":
                    pending_tcs = []
                    pending_tc_cursor = 0
                    has_content = "content" in step and step["content"] is not None
                    content_str = str(step["content"]) if has_content else ""
                    raw_tcs = step.get("tool_calls")
                    tc_entries: list[dict[str, Any]] = []
                    if isinstance(raw_tcs, list):
                        for tc_idx, tc in enumerate(raw_tcs):
                            if not isinstance(tc, dict):
                                continue
                            entry = {
                                "planner_row": row_pos,
                                "planner_step_index": step_idx if valid_idx else None,
                                "tc_idx": tc_idx,
                                "tc": tc,
                                "tc_truncated": "tool_calls" in trunc_set,
                                "result_row": None,
                                "result_step_index": None,
                                "result_status": None,
                                "result_error": None,
                                "result_content": "",
                                "result_truncated": False,
                            }
                            tc_entries.append(entry)
                    pending_tcs = tc_entries
                    planner_events.append(
                        {
                            "row": row_pos,
                            "step_index": step_idx if valid_idx else None,
                            "content": content_str,
                            "content_truncated": "content" in trunc_set,
                            "tool_calls": tc_entries,
                            "tool_calls_truncated": "tool_calls" in trunc_set,
                        }
                    )
                    continue

                if step_type == "GENERIC" and pending_tc_cursor < len(pending_tcs):
                    target = pending_tcs[pending_tc_cursor]
                    pending_tc_cursor += 1
                    target["result_row"] = row_pos
                    target["result_step_index"] = step_idx if valid_idx else None
                    target["result_status"] = str(step.get("status") or "")
                    target["result_error"] = step.get("error")
                    target["result_content"] = str(step.get("content") or "")
                    target["result_truncated"] = "content" in trunc_set
    except Exception:
        return {}

    # Require an explicit user turn (never fire on system/injected-only transcripts).
    explicit_users = [u for u in user_events if u["source"] == "USER_EXPLICIT"]
    if not explicit_users:
        return {}
    last_user = explicit_users[-1]
    last_user_row = last_user["row"]

    # Fail open if any malformed JSON row could obscure turn boundaries, offers, or results.
    if any(r >= last_user_row for r in malformed_rows):
        return {}
    has_prior_malformed = bool(malformed_rows)

    # Determine which historical/current steps need full lookup from transcript_full.jsonl.
    needed_full: set[int] = set()
    for u in explicit_users:
        if u["content_truncated"] and u["step_index"] is not None and u["step_index"] not in dup_compact_indices:
            needed_full.add(u["step_index"])
    for pe in planner_events:
        if pe["content_truncated"] and pe["step_index"] is not None and pe["step_index"] not in dup_compact_indices:
            needed_full.add(pe["step_index"])
        if pe["row"] > last_user_row and pe["tool_calls_truncated"]:
            if pe["step_index"] is not None and pe["step_index"] not in dup_compact_indices:
                needed_full.add(pe["step_index"])
        for tce in pe["tool_calls"]:
            tname, _ = _normalize_monitor_tool(tce["tc"], from_full=False)
            if tname == "get_codex_dispatch_result" and tce["result_truncated"]:
                rsi = tce["result_step_index"]
                if rsi is not None and rsi not in dup_compact_indices:
                    needed_full.add(rsi)

    full_steps, dup_full_indices = _load_full_steps(transcript_path, needed_full, deadline)
    if time.monotonic() > deadline:
        return {}

    def _resolved_text(ev: dict[str, Any]) -> tuple[str, bool]:
        if not ev["content_truncated"]:
            return (ev["content"], True)
        si = ev["step_index"]
        if si is not None and si in full_steps and si not in dup_full_indices:
            return (str(full_steps[si].get("content") or ""), True)
        return (ev["content"], False)

    # Check current-turn closing text FIRST (cheap brake: if already asked/explained skip -> allow stop!).
    current_turn_planners = [pe for pe in planner_events if pe["row"] > last_user_row]
    if not current_turn_planners:
        return {}
    last_turn_planner = current_turn_planners[-1]
    closing_text, _ = _resolved_text(last_turn_planner)
    if _is_closing_offer(closing_text) or _is_closing_skip(closing_text):
        return {}

    # Scan Codex monitor tool calls with confirmed GENERIC results across the conversation.
    last_codex_completed_row = -1
    last_codex_propose_row = -1
    codex_proposed_or_rejected = False

    for pe in planner_events:
        for tce in pe["tool_calls"]:
            tname, _ = _normalize_monitor_tool(tce["tc"], from_full=False)
            if tname not in ("get_codex_dispatch_result", "propose_codex_dispatch"):
                continue
            # Require a confirmed DONE result with no error.
            if tce["result_row"] is None or tce["result_status"] != "DONE" or tce["result_error"]:
                continue
            if tname == "propose_codex_dispatch":
                last_codex_propose_row = max(last_codex_propose_row, tce["result_row"])
                codex_proposed_or_rejected = True
            elif tname == "get_codex_dispatch_result":
                r_content = tce["result_content"]
                if tce["result_truncated"]:
                    rsi = tce["result_step_index"]
                    if rsi is not None and rsi in full_steps and rsi not in dup_full_indices:
                        r_content = str(full_steps[rsi].get("content") or "")
                dispatch_status = _extract_dispatch_status(r_content, transcript_path)
                if dispatch_status == "completed":
                    last_codex_completed_row = max(last_codex_completed_row, tce["result_row"])
                elif dispatch_status == "rejected":
                    codex_proposed_or_rejected = True

    # Evaluate user opt-outs (including contextual short declines right after an offer) & prior offers.
    prior_first_pass_offered = False
    unverifiable_history_for_tier2 = False
    last_opt_out_row = -1
    any_opt_out = False

    # Build chronological timeline of explicit user turns and final planner replies per turn.
    for idx, u in enumerate(explicit_users):
        u_row = u["row"]
        prev_offer = False
        if idx > 0:
            prev_u_row = explicit_users[idx - 1]["row"]
            between = [pe for pe in planner_events if prev_u_row < pe["row"] < u_row]
            if between:
                prev_text, prev_ok = _resolved_text(between[-1])
                if not prev_ok:
                    unverifiable_history_for_tier2 = True
                if _is_closing_offer(prev_text):
                    prev_offer = True
                    prior_first_pass_offered = True
        u_text, u_ok = _resolved_text(u)
        if not u_ok:
            unverifiable_history_for_tier2 = True
        if _is_user_opt_out(u_text, after_offer=prev_offer):
            any_opt_out = True
            last_opt_out_row = u_row

    # Also check lastUserInput with contextual awareness if it matches a short decline right after an offer.
    if last_user_input:
        last_prev_offer = False
        if len(explicit_users) >= 2:
            prev_u_row = explicit_users[-2]["row"]
            between = [pe for pe in planner_events if prev_u_row < pe["row"] < last_user_row]
            if between:
                prev_text, _ = _resolved_text(between[-1])
                last_prev_offer = _is_closing_offer(prev_text)
        if _is_user_opt_out(last_user_input, after_offer=last_prev_offer):
            any_opt_out = True
            last_opt_out_row = last_user_row

    # Decide Tier 1 vs Tier 2 BEFORE any diff calculation!
    cutoff = max(last_user_row, last_codex_completed_row, last_codex_propose_row)

    # ---- TIER 1: Post-Audit Closure (never runs diff) ----
    if last_codex_completed_row >= 0:
        if any(r >= last_codex_completed_row for r in malformed_rows):
            return {}
        # Retain Tier-1 opt-out for the declined change set (any opt-out after the latest completed audit).
        if last_opt_out_row > last_codex_completed_row:
            return {}

        tier1_files: list[str] = []
        seen_t1: set[str] = set()
        for pe in current_turn_planners:
            if pe["row"] <= cutoff:
                continue
            full_tcs = None
            if pe["tool_calls_truncated"] and pe["step_index"] in full_steps and pe["step_index"] not in dup_full_indices:
                raw_full = full_steps[pe["step_index"]].get("tool_calls")
                if isinstance(raw_full, list):
                    full_tcs = raw_full

            for tce in pe["tool_calls"]:
                if tce["result_row"] is None or tce["result_status"] != "DONE" or tce["result_error"]:
                    continue
                use_full = full_tcs is not None and tce["tc_idx"] < len(full_tcs) and isinstance(full_tcs[tce["tc_idx"]], dict)
                tc_obj = full_tcs[tce["tc_idx"]] if use_full else tce["tc"]
                tname, args = _normalize_monitor_tool(tc_obj, from_full=use_full)
                raw_path = _extract_edit_path(tname, args, from_full=use_full)
                if not raw_path:
                    continue
                norm = _normalize_path(raw_path, workspace_root)
                if not _is_substantive_code_path(norm, exclude_styles=True):
                    continue
                # Respect explicit zero-line delta if reported.
                reported = _parse_reported_delta(tce["result_content"])
                if reported == 0:
                    continue
                if norm not in seen_t1:
                    seen_t1.add(norm)
                    tier1_files.append(norm)

        if not tier1_files:
            return {}
        shown = _format_shown_files(tier1_files)
        return {
            "decision": "continue",
            "reason": (
                f"[Codex Re-Audit Guard] You modified code/config files ({shown}) in this turn after reading "
                "a completed Codex dispatch result, without proposing a follow-up dispatch or asking the user "
                "about a verification re-audit. Before concluding, add one concise bold closing line asking "
                "the user whether to pop a read-only Codex verification card (ask first, then pop the card "
                "once they confirm), or briefly state why a re-audit is unnecessary (e.g., trivial/cosmetic "
                "edit or already converged)."
            ),
        }

    # ---- TIER 2: First-Pass Audit (at most once per conversation) ----
    if (
        codex_proposed_or_rejected
        or any_opt_out
        or prior_first_pass_offered
        or unverifiable_history_for_tier2
        or has_prior_malformed
        or _has_tier2_marker(conversation_id)
    ):
        return {}

    tier2_files: list[str] = []
    seen_t2: set[str] = set()
    tier2_changed_lines = 0
    threshold_reached = False

    for pe in current_turn_planners:
        if time.monotonic() > deadline:
            return {}
        if pe["row"] <= cutoff:
            continue
        full_tcs = None
        if pe["tool_calls_truncated"] and pe["step_index"] in full_steps and pe["step_index"] not in dup_full_indices:
            raw_full = full_steps[pe["step_index"]].get("tool_calls")
            if isinstance(raw_full, list):
                full_tcs = raw_full

        for tce in pe["tool_calls"]:
            if time.monotonic() > deadline:
                return {}
            if tce["result_row"] is None or tce["result_status"] != "DONE" or tce["result_error"]:
                continue
            use_full = full_tcs is not None and tce["tc_idx"] < len(full_tcs) and isinstance(full_tcs[tce["tc_idx"]], dict)
            tc_obj = full_tcs[tce["tc_idx"]] if use_full else tce["tc"]
            tname, args = _normalize_monitor_tool(tc_obj, from_full=use_full)
            raw_path = _extract_edit_path(tname, args, from_full=use_full)
            if not raw_path:
                continue
            norm = _normalize_path(raw_path, workspace_root)
            if not _is_substantive_code_path(norm, exclude_styles=True):
                continue

            delta = _estimate_changed_lines(tname, args, tce["result_content"], from_full=use_full)
            if delta is None or delta <= 0:
                continue
            tier2_changed_lines += delta
            if norm not in seen_t2:
                seen_t2.add(norm)
                tier2_files.append(norm)

            if (len(seen_t2) >= 1 and tier2_changed_lines >= TIER2_SINGLE_FILE_LINES) or (
                len(seen_t2) >= TIER2_MULTI_FILE_COUNT and tier2_changed_lines >= TIER2_MULTI_FILE_LINES
            ):
                threshold_reached = True
                break
        if threshold_reached:
            break

    if not threshold_reached:
        return {}

    _write_tier2_marker(conversation_id)
    shown = _format_shown_files(tier2_files)
    return {
        "decision": "continue",
        "reason": (
            f"[Codex First-Pass Audit Guard] You made substantial logic code edits in this turn "
            f"({len(seen_t2)} file(s), ~{tier2_changed_lines} changed lines: {shown}) in a conversation "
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
