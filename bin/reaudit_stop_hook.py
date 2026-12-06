#!/usr/bin/env python3
"""Antigravity Stop hook for Codex Monitor: hardened two-tier audit/re-audit guard.

Tier 1 (post-audit closure):
  After reading a confirmed `status == "completed"` result from Codex Monitor's
  `get_codex_dispatch_result` (strict server identity + matching dispatch_id),
  any confirmed non-zero substantive code/config mutation in the current turn
  triggers one gentle reminder if the current turn's verified final reply neither
  asks about a follow-up verification dispatch nor explains why it is skipped.
  Tier 1 never runs line diffs.

Tier 2 (first-pass audit when Codex has not been consulted or proposed yet):
  Even if the user never mentioned Codex, substantial logic code mutations in the
  current turn (>= 60 changed lines in >= 1 logic file, OR >= 3 distinct logic
  files with >= 25 total changed lines; excluding docs, handoffs, and pure CSS)
  trigger strictly at most ONCE per conversation (enforced via atomic exclusive
  `O_CREAT | O_EXCL` per-conversation claim + prior-turn audit-offer/opt-out checks).

Fails open (`{}`) on any malformed boundary, missing required Stop fields,
unverified truncated history/closing reply, active/unknown continuation state,
running background tasks, internal timeout deadline, user opt-out, or structured
Dots/AgentBridge/unattended anti-recursion envelopes.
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
import unicodedata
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

EAGER_OFFER_TOOLS = frozenset(
    {
        "mcp_codex-monitor_monitor_offer_dispatch_prompt",
        "mcp_codex_monitor_monitor_offer_dispatch_prompt",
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

UNATTENDED_ORIGINS = frozenset({"dots", "agentbridge", "scheduled", "unattended"})

TIER2_SINGLE_FILE_LINES = 60
TIER2_MULTI_FILE_COUNT = 3
TIER2_MULTI_FILE_LINES = 25

MAX_DIFF_LINES = 400
MAX_JSONL_LINE_BYTES = 8 * 1024 * 1024
DEFAULT_DEADLINE_SECONDS = 3.2

DELTA_RESULT_RE = re.compile(r"\(\+(\d+)/-(\d+)\s+lines?\)")
SAVED_OUTPUT_LINE_RE = re.compile(r"(?:^|\n)The output was large and was saved to:\s*(file://[^\s]+)")
HEADER_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*?)\s*$")

NEGATED_OPT_OUT_RE = re.compile(
    r"(?:"
    r"\b(?:don'?t|do\s+not|never)\s+(?:skip|omit|bypass|drop)\s+(?:the\s+|a\s+|any\s+)?(?:(?:codex|claude)\s+)?(?:re-?audit|audit|review|verification)\b"
    r"|(?:别|不要|切勿|不能)(?:跳过|省略|免去|忽略).{0,6}(?:codex|claude|复审|再审|审计|复核)"
    r")",
    re.IGNORECASE,
)

OPT_OUT_RE = re.compile(
    r"(?:"
    r"(?:不用|不需要|不必|别|不要|跳过|免去|先别|先不用|暂不|不找|不挂).{0,8}(?:复审|再审|审计|二轮|派单|挂单|审批卡|找\s*(?:codex|claude)|调\s*(?:codex|claude)|用\s*(?:codex|claude)|codex|claude)"
    r"|\bskip\s+(?:the\s+|a\s+|any\s+)?(?:(?:codex|claude)\s+)?(?:re-?audit|audit|follow-?up\s+audit|review|verification)\b"
    r"|\bskip\s+(?:codex|claude)\b"
    r"|\bno\s+(?:need\s+(?:for\s+)?)?(?:a\s+|the\s+)?(?:(?:codex|claude)\s+)?(?:re-?audit|audit|follow-?up\s+audit|review)\b"
    r"|\bno\s+(?:codex|claude)\b"
    r"|\b(?:don'?t|do\s+not)\s+(?:ask|call|use|dispatch|run|bother(?:\s+with)?|consult)\s+(?:for\s+)?(?:a\s+|the\s+)?(?:codex|claude)\b"
    r")",
    re.IGNORECASE,
)

SHORT_DECLINE_RE = re.compile(
    r"^\s*(?:不用了?|先不用了?|算了|不了|不必了?|跳过|先跳过|不用挂了?|不用审了?|不挂了?"
    r"|no,?\s*thanks?|no,?\s*thank\s+you|no,?\s*i'?m\s+good|nope|nah|pass|skip(?:\s+it)?|no)\s*[。.!！~～]*\s*$",
    re.IGNORECASE,
)

NEGATED_OFFER_RE = re.compile(
    r"(?:"
    r"(?:不|无需|不用|不必|别|莫)(?:需要|用)?我"
    r"|\b(?:don'?t|do\s+not)\s+(?:need|want)\s+(?:me\s+to|codex\s+to)\b"
    r")",
    re.IGNORECASE,
)

# Audit/review/verification offer evaluated per normalized question sentence ending in '?'.
AUDIT_OFFER_RE = re.compile(
    r"(?:"
    r"(?:要不要|是否|需不需要|可否|想不想|需要我|要我)[^?]{0,40}(?:复审|二轮|再审|闭合核验|首轮审计|代码审计|安全审计|红队评审|代码评审|审计|复核|核验|(?:codex|claude)[^?]{0,28}(?:复审|再审|审计|评审|复核|把关|红队|看一眼|看一下|过一遍|查一下|审一下|核验))"
    r"|(?:(?:codex|claude)[^?]{0,28}(?:复审|再审|审计|评审|复核|把关|红队|看一眼|看一下|过一遍|查一下|审一下|核验|audit|review|verify|verification|check|look)|(?:复审|再审|首轮审计|代码审计|安全审计|闭合核验|红队评审|代码评审)[^?]{0,28}(?:codex|claude))"
    r"|(?:挂一张|开一张|弹一张|挂个单|挂单|弹卡|审批卡|派单卡(?:片)?)[^?]{0,32}(?:复审|再审|审计|核验|红队评审|代码评审|复核)"
    r"|\b(?:would\s+you\s+like|do\s+you\s+want|want\s+me\s+to|shall\s+i|should\s+i|could\s+i(?:\s+ask)?|can\s+i(?:\s+ask)?|whether\s+to|like\s+me\s+to)\b[^?]{0,48}\b(?:(?:codex|claude)[^?]{0,24}(?:audit|re-?audit|review|check|verify|look)|re-?audit|first-?pass\s+audit|verification\s+(?:card|dispatch|audit))\b"
    r"|\b(?:want\s+(?:codex|claude)\s+to|should\s+(?:codex|claude)|ask\s+(?:codex|claude)\s+to)\b[^?]{0,32}\b(?:audit|re-?audit|review|check|verify|take\s+(?:a|another)\s+look|look\s+(?:over|at))\b"
    r"|\b(?:(?:codex|claude)\s+(?:audit|re-?audit|review|verification|check)|re-?audit|first-?pass\s+audit)\b"
    r")[^?]{0,80}\?$",
    re.IGNORECASE,
)

FENCED_CODE_RE = re.compile(r"```[\s\S]*?(?:```|$)")
QUOTED_SPAN_RE = re.compile(r'(?:"[^"\n]{1,200}"|「[^」\n]{1,200}」|『[^』\n]{1,200}』)')
LIST_OR_HEADING_RE = re.compile(r"^\s*(?:[-*+#>]|\d+[.)])\s*")
SENTENCE_END_LINE_RE = re.compile(r"[。！？!?：:]$|\.$")

CLOSING_SKIP_RE = re.compile(
    r"(?:"
    r"(?:无需|不用|不必|跳过|省略|不再|免去|不需要).{0,16}(?:复审|二轮|再审|首轮审计|代码审计|安全审计|codex|claude|派单|挂单)"
    r"|\b(?:no\s+(?:need\s+for\s+)?(?:a\s+)?(?:(?:codex|claude)\s+)?(?:re-?audit|audit|follow-?up\s+audit)|(?:(?:codex|claude)\s+)?(?:re-?audit|audit)\s+is\s+(?:not\s+needed|unnecessary)|skip(?:ping)?\s+(?:the\s+|a\s+)?(?:(?:codex|claude)\s+)?(?:re-?audit|audit)(?:\s+this\s+time)?)\b"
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


def _normalize_quotes(text: str) -> str:
    return (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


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


def _decode_bool(value: Any, *, from_full: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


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


def _decode_args_dict(value: Any, *, from_full: bool) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return {}
        if not from_full and s.startswith('"') and s.endswith('"'):
            try:
                inner = json.loads(s)
                if isinstance(inner, str):
                    parsed = json.loads(inner)
                    if isinstance(parsed, dict):
                        return parsed
            except Exception:
                return {}
    return {}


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


def _is_substantive_code_path(norm_path: str, *, exclude_styles: bool = True) -> bool:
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
        server = _decode_compact_str(args.get("ServerName"), from_full=from_full) or ""
        tool = _decode_compact_str(args.get("ToolName"), from_full=from_full) or ""
        if server in MONITOR_SERVER_NAMES and tool in (
            "get_codex_dispatch_result",
            "propose_codex_dispatch",
            "offer_dispatch_prompt",
        ):
            return (tool, args)
        return ("other_mcp", args)
    if name in EAGER_RESULT_TOOLS:
        return ("get_codex_dispatch_result", args)
    if name in EAGER_PROPOSE_TOOLS:
        return ("propose_codex_dispatch", args)
    if name in EAGER_OFFER_TOOLS:
        return ("offer_dispatch_prompt", args)
    # Reject bare unnamespaced get_codex_dispatch_result / propose_codex_dispatch without server identity.
    if name in ("get_codex_dispatch_result", "propose_codex_dispatch", "offer_dispatch_prompt"):
        return ("unqualified_codex_tool", args)
    return (name, args)


def _extract_requested_dispatch_id(tc: dict[str, Any], *, from_full: bool) -> str:
    args = tc.get("args")
    if not isinstance(args, dict):
        return ""
    if "dispatch_id" in args:
        return _decode_compact_str(args.get("dispatch_id"), from_full=from_full) or ""
    if "Arguments" in args:
        nested = _decode_args_dict(args.get("Arguments"), from_full=from_full)
        val = nested.get("dispatch_id")
        return str(val) if isinstance(val, str) else ""
    return ""


def _extract_edit_path(tool_name: str, args: dict[str, Any], *, from_full: bool) -> str | None:
    """Return complete decoded path, '' if not an edit tool, or None if path preview is truncated."""
    if tool_name not in EDIT_TOOLS:
        return ""
    for key in ("Path", "TargetFile", "AbsolutePath", "path", "target_file"):
        if key in args and args[key] is not None:
            return _decode_compact_str(args[key], from_full=from_full)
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

    # Trim identical prefix and suffix lines first: handles repetitive files accurately and fast.
    start = 0
    min_len = min(len(old_lines), len(new_lines))
    while start < min_len and old_lines[start] == new_lines[start]:
        start += 1
    old_end = len(old_lines)
    new_end = len(new_lines)
    while old_end > start and new_end > start and old_lines[old_end - 1] == new_lines[new_end - 1]:
        old_end -= 1
        new_end -= 1

    old_mid = old_lines[start:old_end]
    new_mid = new_lines[start:new_end]
    if not old_mid:
        return len(new_mid)
    if not new_mid:
        return len(old_mid)

    if len(old_mid) + len(new_mid) <= MAX_DIFF_LINES:
        sm = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False)
        return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")

    # Fast O(N) fallback for large middle regions: max of line multiset diff and adjacent bigram order diff.
    c_old = Counter(old_mid)
    c_new = Counter(new_mid)
    multiset_diff = max(sum((c_new - c_old).values()), sum((c_old - c_new).values()))
    if len(old_mid) >= 2 and len(new_mid) >= 2:
        p_old = Counter(zip(old_mid, old_mid[1:]))
        p_new = Counter(zip(new_mid, new_mid[1:]))
        bigram_diff = max(sum((p_new - p_old).values()), sum((p_old - p_new).values()))
    else:
        bigram_diff = sum(1 for a, b in zip(old_mid, new_mid) if a != b) + abs(len(old_mid) - len(new_mid))
    return max(multiset_diff, bigram_diff)


def _parse_reported_delta(result_content: str) -> int | None:
    if not result_content:
        return None
    m = DELTA_RESULT_RE.search(result_content)
    if not m:
        return None
    return max(int(m.group(1)), int(m.group(2)))


def _is_known_zero_edit(tool_name: str, args: dict[str, Any], result_content: str, *, from_full: bool) -> bool:
    reported = _parse_reported_delta(result_content)
    if reported is not None:
        return reported == 0
    if tool_name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
        raw_batch = args.get("Edits") if "Edits" in args else (args.get("ReplacementChunks") if "ReplacementChunks" in args else args.get("edits"))
        if raw_batch is not None:
            batch = _decode_batch_edits(raw_batch, from_full=from_full)
            if batch is not None:
                return all(
                    ("" if (it.get("Target") if "Target" in it else it.get("TargetContent")) is None else str(it.get("Target") if "Target" in it else it.get("TargetContent")))
                    == ("" if (it.get("Replacement") if "Replacement" in it else it.get("ReplacementContent")) is None else str(it.get("Replacement") if "Replacement" in it else it.get("ReplacementContent")))
                    for it in batch
                )
        old_raw = args.get("Target") if "Target" in args else args.get("TargetContent")
        new_raw = args.get("Replacement") if "Replacement" in args else args.get("ReplacementContent")
        if old_raw is not None or new_raw is not None:
            old_dec = _decode_compact_str(old_raw, from_full=from_full) if old_raw is not None else ""
            new_dec = _decode_compact_str(new_raw, from_full=from_full) if new_raw is not None else ""
            if old_dec is not None and new_dec is not None:
                return old_dec == new_dec
    if tool_name in ("write_file", "write_to_file"):
        if _decode_bool(args.get("Append"), from_full=from_full):
            raw_c = args.get("Content") if "Content" in args else (args.get("CodeContent") if "CodeContent" in args else args.get("content"))
            dec = _decode_compact_str(raw_c, from_full=from_full)
            if dec == "":
                return True
    return False


def _estimate_changed_lines(
    tool_name: str,
    args: dict[str, Any],
    result_content: str,
    *,
    from_full: bool,
    deadline: float,
    early_stop_at: int,
) -> tuple[int | None, bool]:
    """Return (estimated_changed_lines_or_None, timed_out)."""
    reported = _parse_reported_delta(result_content)
    if reported is not None:
        return (reported, False)

    if tool_name in ("write_file", "write_to_file"):
        raw_content = args.get("Content")
        if raw_content is None:
            raw_content = args.get("CodeContent")
        if raw_content is None:
            raw_content = args.get("content")
        decoded = _decode_compact_str(raw_content, from_full=from_full)
        if decoded is None:
            return (None, False)
        is_append = _decode_bool(args.get("Append"), from_full=from_full)
        is_overwrite = _decode_bool(args.get("Overwrite"), from_full=from_full)
        if is_append:
            return (len(decoded.splitlines()) if decoded else 0, False)
        # If Overwrite=True and result doesn't confirm brand-new creation, old file delta is unknown.
        if is_overwrite and "created file" not in result_content.lower():
            return (None, False)
        return (len(decoded.splitlines()) if decoded else 0, False)

    if tool_name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
        raw_batch = args.get("Edits")
        if raw_batch is None:
            raw_batch = args.get("ReplacementChunks")
        if raw_batch is None:
            raw_batch = args.get("edits")
        if raw_batch is not None:
            batch = _decode_batch_edits(raw_batch, from_full=from_full)
            if batch is None:
                return (None, False)
            total = 0
            for item in batch:
                if time.monotonic() > deadline:
                    return (None, True)
                old_val = item.get("Target")
                if old_val is None:
                    old_val = item.get("TargetContent")
                new_val = item.get("Replacement")
                if new_val is None:
                    new_val = item.get("ReplacementContent")
                old_s = "" if old_val is None else str(old_val)
                new_s = "" if new_val is None else str(new_val)
                total += _bounded_diff_lines(old_s, new_s)
                if total >= early_stop_at:
                    return (total, False)
            return (total, False)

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
                return (None, False)
            if time.monotonic() > deadline:
                return (None, True)
            return (_bounded_diff_lines(old_dec, new_dec), False)

    return (None, False)


def _is_unattended_envelope(text: str) -> bool:
    """Parse structured JSON or leading YAML/header envelope only (ignores prose examples)."""
    if not text:
        return False
    cleaned = re.sub(r"^\s*<USER_REQUEST>\s*|\s*</USER_REQUEST>\s*$", "", text.strip())
    if not cleaned:
        return False

    # Case 1: Top-level JSON envelope at start of message.
    if cleaned.startswith("{"):
        try:
            obj, _ = json.JSONDecoder().raw_decode(cleaned)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            src = str(obj.get("source") or obj.get("origin") or "").strip().lower()
            if src in UNATTENDED_ORIGINS:
                return obj.get("allow_codex_escalation") is not True
            return False

    # Case 2: Leading YAML frontmatter or leading key: value header block.
    lines = cleaned.split("\n")
    idx = 0
    in_frontmatter = False
    if lines and lines[0].strip() == "---":
        in_frontmatter = True
        idx = 1

    headers: dict[str, str] = {}
    while idx < len(lines) and idx < 40:
        line = lines[idx]
        idx += 1
        if in_frontmatter and line.strip() == "---":
            break
        if not line.strip():
            if not in_frontmatter:
                break
            continue
        m = HEADER_KV_RE.match(line)
        if not m:
            break
        key = m.group(1).lower()
        val = m.group(2).strip().strip('"').strip("'").lower()
        if key not in headers:
            headers[key] = val

    src = headers.get("source") or headers.get("origin") or ""
    if src in UNATTENDED_ORIGINS:
        return headers.get("allow_codex_escalation") != "true"
    return False


def _is_user_opt_out(text: str, *, after_offer: bool = False) -> bool:
    if not text:
        return False
    cleaned = _normalize_quotes(re.sub(r"</?USER_REQUEST>", "", text)).strip()
    if not cleaned:
        return False
    if NEGATED_OPT_OUT_RE.search(cleaned):
        stripped = NEGATED_OPT_OUT_RE.sub(" ", cleaned)
        return bool(OPT_OUT_RE.search(stripped))
    if OPT_OUT_RE.search(cleaned):
        return True
    if after_offer and SHORT_DECLINE_RE.match(cleaned):
        return True
    return False


def _closing_slice(text: str) -> str:
    if not text:
        return ""
    norm = _normalize_quotes(text)
    return (norm[-900:] if len(norm) > 900 else norm).strip()


def _closing_sentences(text: str) -> list[str]:
    tail = _closing_slice(text)
    if not tail:
        return []
    cleaned = FENCED_CODE_RE.sub("\n", tail)
    raw_lines = [ln for ln in cleaned.splitlines() if not ln.lstrip().startswith(">")]
    joined_lines: list[str] = []
    for raw_ln in raw_lines:
        ln = raw_ln.strip()
        if not ln:
            joined_lines.append("")
            continue
        if (
            joined_lines
            and joined_lines[-1]
            and not SENTENCE_END_LINE_RE.search(joined_lines[-1])
            and not LIST_OR_HEADING_RE.match(ln)
        ):
            joined_lines[-1] = f"{joined_lines[-1]} {ln}"
        else:
            joined_lines.append(ln)

    merged = "\n".join(joined_lines)
    merged = merged.replace("**", "").replace("__", "")
    merged = QUOTED_SPAN_RE.sub(" ", merged)
    merged = merged.replace("？", "?").replace("！", "!")

    sentences: list[str] = []
    for chunk in re.split(r"(?:\n+|。|!|\.(?=\s|$))", merged):
        part = chunk.strip()
        if not part:
            continue
        for sub in re.split(r"(?<=\?)\s*", part):
            s = sub.strip()
            if s:
                sentences.append(s)
    return sentences


def _is_closing_audit_offer(text: str) -> bool:
    for sent in _closing_sentences(text):
        if not sent.endswith("?"):
            continue
        if NEGATED_OFFER_RE.search(sent):
            continue
        if AUDIT_OFFER_RE.search(sent):
            return True
    return False


def _is_closing_skip(text: str) -> bool:
    for sent in _closing_sentences(text):
        candidate = NEGATED_OPT_OUT_RE.sub(" ", sent) if NEGATED_OPT_OUT_RE.search(sent) else sent
        if CLOSING_SKIP_RE.search(candidate):
            return True
    return False


def _parse_header_json(text: str) -> dict[str, Any] | None:
    """Parse the leading dispatch JSON header (skipping Antigravity timestamp lines only)."""
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("Created At:") or s.startswith("Completed At:"):
            continue
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and isinstance(obj.get("status"), str):
                    return obj
            except Exception:
                return None
        return None
    return None


def _extract_dispatch_header_full(result_content: str, transcript_path: Path) -> tuple[str, str, str]:
    """Return (status_lower, dispatch_id, provider) from header first, falling back to saved output wrapper."""
    if not result_content:
        return ("", "", "codex")

    inline_obj = _parse_header_json(result_content)
    if inline_obj is not None:
        return (
            str(inline_obj.get("status") or "").lower(),
            str(inline_obj.get("dispatch_id") or ""),
            str(inline_obj.get("provider") or "codex"),
        )

    m = SAVED_OUTPUT_LINE_RE.search(result_content)
    if m:
        parsed_url = urlparse(m.group(1))
        if parsed_url.scheme == "file" and parsed_url.path:
            out_path = Path(url_unquote(parsed_url.path))
            try:
                allowed_root = (transcript_path.parent.parent / "steps").resolve()
                if not out_path.is_symlink() and out_path.is_file():
                    resolved = out_path.resolve()
                    if str(resolved).startswith(str(allowed_root) + os.sep):
                        with open(resolved, "r", encoding="utf-8", errors="ignore") as fh:
                            head_text = fh.read(8192)
                        saved_obj = _parse_header_json(head_text)
                        if saved_obj is not None:
                            return (
                                str(saved_obj.get("status") or "").lower(),
                                str(saved_obj.get("dispatch_id") or ""),
                                str(saved_obj.get("provider") or "codex"),
                            )
            except Exception:
                return ("", "", "codex")
    return ("", "", "codex")


def _extract_dispatch_header(result_content: str, transcript_path: Path) -> tuple[str, str]:
    status, did, _ = _extract_dispatch_header_full(result_content, transcript_path)
    return (status, did)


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


def _claim_tier2_marker(conversation_id: str) -> bool:
    """Atomically claim the once-per-conversation Tier-2 slot via O_CREAT|O_EXCL."""
    marker = _tier2_marker_path(conversation_id)
    if marker is None:
        return False
    try:
        sdir = marker.parent
        sdir.mkdir(parents=True, exist_ok=True)
        if sdir.is_symlink():
            return False
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(marker), flags, 0o600)
        try:
            os.write(fd, b"1\n")
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def _load_full_steps(
    transcript_path: Path, needed_indices: set[int], deadline: float
) -> tuple[dict[int, dict[str, Any]], set[int], bool]:
    """Stream transcript_full.jsonl for exact unique step_index matches within deadline."""
    if not needed_indices:
        return ({}, set(), False)
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file() or full_path.is_symlink():
        return ({}, set(), False)
    found: dict[int, dict[str, Any]] = {}
    duplicates: set[int] = set()
    try:
        with open(full_path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                if time.monotonic() > deadline:
                    return (found, duplicates, True)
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
        return (found, duplicates, False)
    for dup in duplicates:
        found.pop(dup, None)
    return (found, duplicates, False)


def _sanitize_display_name(path: str) -> str:
    raw = Path(path.replace("\\", "/")).name or path
    chars: list[str] = []
    for ch in raw:
        cat = unicodedata.category(ch)
        if cat.startswith("C") or cat in ("Zl", "Zp"):
            chars.append(" ")
        else:
            chars.append(ch)
    cleaned = re.sub(r"\s+", " ", "".join(chars)).strip()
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
    if os.environ.get("CODEX_MONITOR_CHILD") == "1":
        return {}
    if not isinstance(payload, dict):
        return {}

    # Require explicit normal, idle, non-continuation Stop event (strict fail-open).
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    if payload.get("continuationActive") is not False:
        return {}
    exec_num = payload.get("executionNum")
    if isinstance(exec_num, int) and exec_num > 0:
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

    user_events: list[dict[str, Any]] = []
    system_events: list[dict[str, Any]] = []
    planner_events: list[dict[str, Any]] = []
    current_planner: dict[str, Any] | None = None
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

                if step_type == "SYSTEM_MESSAGE":
                    content = str(step.get("content") or "")
                    system_events.append(
                        {
                            "row": row_pos,
                            "type": "SYSTEM_MESSAGE",
                            "step_index": step_idx if valid_idx else None,
                            "content": content,
                            "content_truncated": "content" in trunc_set,
                        }
                    )
                    continue

                if step_type == "USER_INPUT":
                    current_planner = None
                    content = str(step.get("content") or "")
                    user_events.append(
                        {
                            "row": row_pos,
                            "type": "USER_INPUT",
                            "step_index": step_idx if valid_idx else None,
                            "source": str(step.get("source") or ""),
                            "content": content,
                            "content_truncated": "content" in trunc_set,
                        }
                    )
                    continue

                if step_type == "PLANNER_RESPONSE":
                    has_content = "content" in step and step["content"] is not None
                    content_str = str(step["content"]) if has_content else ""
                    raw_tcs = step.get("tool_calls")
                    compact_tcs = [tc for tc in raw_tcs if isinstance(tc, dict)] if isinstance(raw_tcs, list) else []
                    pe = {
                        "row": row_pos,
                        "type": "PLANNER_RESPONSE",
                        "step_index": step_idx if valid_idx else None,
                        "content": content_str,
                        "content_truncated": "content" in trunc_set,
                        "compact_tcs": compact_tcs,
                        "tool_calls_truncated": "tool_calls" in trunc_set,
                        "generic_results": [],
                    }
                    planner_events.append(pe)
                    current_planner = pe
                    continue

                if step_type == "GENERIC" and current_planner is not None:
                    current_planner["generic_results"].append(
                        {
                            "row": row_pos,
                            "type": "GENERIC",
                            "step_index": step_idx if valid_idx else None,
                            "status": str(step.get("status") or ""),
                            "error": step.get("error"),
                            "content": str(step.get("content") or ""),
                            "content_truncated": "content" in trunc_set,
                        }
                    )
    except Exception:
        return {}

    explicit_users = [u for u in user_events if u["source"] == "USER_EXPLICIT"]
    if not explicit_users:
        return {}
    last_user_row = explicit_users[-1]["row"]

    if any(r >= last_user_row for r in malformed_rows):
        return {}
    has_prior_malformed = bool(malformed_rows)

    # Identify all steps requiring verified recovery from transcript_full.jsonl.
    needed_full: set[int] = set()
    for ev in user_events + system_events:
        if ev["content_truncated"] and ev["step_index"] is not None and ev["step_index"] not in dup_compact_indices:
            needed_full.add(ev["step_index"])
    for pe in planner_events:
        si = pe["step_index"]
        if si is not None and si not in dup_compact_indices:
            if pe["content_truncated"] or pe["tool_calls_truncated"]:
                needed_full.add(si)
        for gr in pe["generic_results"]:
            gsi = gr["step_index"]
            if gr["content_truncated"] and gsi is not None and gsi not in dup_compact_indices:
                needed_full.add(gsi)

    full_steps, dup_full_indices, timed_out = _load_full_steps(transcript_path, needed_full, deadline)
    if timed_out or time.monotonic() > deadline:
        return {}

    def _valid_full_row(ev: dict[str, Any], field: str) -> dict[str, Any] | None:
        si = ev.get("step_index")
        if si is None or si in dup_compact_indices or si in dup_full_indices:
            return None
        row = full_steps.get(si)
        if not isinstance(row, dict):
            return None
        if str(row.get("type") or "") != ev.get("type"):
            return None
        ft = row.get("truncated_fields")
        if isinstance(ft, list) and field in ft:
            return None
        if field not in row:
            return None
        return row

    def _resolved_text(ev: dict[str, Any]) -> tuple[str, bool]:
        if not ev["content_truncated"]:
            return (ev["content"], True)
        row = _valid_full_row(ev, "content")
        if row is not None and isinstance(row.get("content"), str):
            return (row["content"], True)
        return (ev["content"], False)

    def _resolved_tool_calls(pe: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        if not pe["tool_calls_truncated"]:
            return (pe["compact_tcs"], False)
        row = _valid_full_row(pe, "tool_calls")
        if row is not None and isinstance(row.get("tool_calls"), list):
            return ([tc for tc in row["tool_calls"] if isinstance(tc, dict)], True)
        return (pe["compact_tcs"], False)

    # Check anti-recursion on all user/system envelopes AFTER full-text recovery.
    for ev in user_events + system_events:
        resolved_txt, _ = _resolved_text(ev)
        if _is_unattended_envelope(resolved_txt):
            return {}

    # Verify closing reply of the current turn FIRST (cheap brake; fail open if truncated & unrecoverable).
    current_turn_planners = [pe for pe in planner_events if pe["row"] > last_user_row]
    if not current_turn_planners:
        return {}

    def _planner_called_offer(pe: dict[str, Any]) -> bool:
        tcs, from_full = _resolved_tool_calls(pe)
        results = pe["generic_results"]
        for tc_idx, tc in enumerate(tcs):
            tname, _ = _normalize_monitor_tool(tc, from_full=from_full)
            if tname == "offer_dispatch_prompt":
                if tc_idx < len(results) and results[tc_idx]["status"] == "DONE" and not results[tc_idx]["error"]:
                    return True
        return False

    if any(_planner_called_offer(pe) for pe in current_turn_planners):
        return {}
    closing_text, closing_ok = _resolved_text(current_turn_planners[-1])
    if not closing_ok:
        return {}
    if _is_closing_audit_offer(closing_text) or _is_closing_skip(closing_text):
        return {}

    # Scan Codex monitor tool calls with confirmed GENERIC results (strict server & dispatch_id match).
    seen_completed_ids: dict[str, int] = {}
    last_codex_completed_row = -1
    last_completed_provider = "codex"
    last_codex_propose_row = -1
    codex_proposed_or_rejected = False

    for pe in planner_events:
        if time.monotonic() > deadline:
            return {}
        tcs, from_full = _resolved_tool_calls(pe)
        results = pe["generic_results"]
        for tc_idx, tc in enumerate(tcs):
            tname, _ = _normalize_monitor_tool(tc, from_full=from_full)
            if tname not in ("get_codex_dispatch_result", "propose_codex_dispatch"):
                continue
            if tc_idx >= len(results):
                continue
            gr = results[tc_idx]
            if gr["status"] != "DONE" or gr["error"]:
                continue
            if tname == "propose_codex_dispatch":
                last_codex_propose_row = max(last_codex_propose_row, gr["row"])
                codex_proposed_or_rejected = True
            elif tname == "get_codex_dispatch_result":
                r_content, _ = _resolved_text(gr)
                disp_status, resp_id, resp_provider = _extract_dispatch_header_full(r_content, transcript_path)
                req_id = _extract_requested_dispatch_id(tc, from_full=from_full)
                if not req_id or not resp_id or req_id != resp_id:
                    continue
                if disp_status == "completed":
                    # Only advance completion boundary on the FIRST time this completed dispatch is read.
                    if resp_id not in seen_completed_ids:
                        seen_completed_ids[resp_id] = gr["row"]
                        if gr["row"] >= last_codex_completed_row:
                            last_codex_completed_row = gr["row"]
                            last_completed_provider = resp_provider or "codex"
                elif disp_status == "rejected":
                    codex_proposed_or_rejected = True

    # Single-pass O(N) timeline linking each explicit user turn to the immediately preceding assistant reply.
    prior_first_pass_offered = False
    unverifiable_history_for_tier2 = False
    unverifiable_opt_out_after_audit = False
    last_opt_out_row = -1
    any_opt_out = False

    p_cursor = 0
    num_planners = len(planner_events)
    for idx, u in enumerate(explicit_users):
        if time.monotonic() > deadline:
            return {}
        u_row = u["row"]
        prev_last_planner: dict[str, Any] | None = None
        while p_cursor < num_planners and planner_events[p_cursor]["row"] < u_row:
            prev_last_planner = planner_events[p_cursor]
            p_cursor += 1

        prev_offer = False
        prev_offer_uncertain = False
        if idx > 0 and prev_last_planner is not None and prev_last_planner["row"] > explicit_users[idx - 1]["row"]:
            prev_text, prev_ok = _resolved_text(prev_last_planner)
            if _planner_called_offer(prev_last_planner):
                prev_offer = True
                prior_first_pass_offered = True
            elif not prev_ok:
                unverifiable_history_for_tier2 = True
                prev_offer_uncertain = True
            elif _is_closing_audit_offer(prev_text):
                prev_offer = True
                prior_first_pass_offered = True

        u_text, u_ok = _resolved_text(u)
        if not u_ok:
            unverifiable_history_for_tier2 = True
            if last_codex_completed_row >= 0 and u_row > last_codex_completed_row:
                unverifiable_opt_out_after_audit = True
        elif _is_user_opt_out(u_text, after_offer=prev_offer):
            any_opt_out = True
            last_opt_out_row = u_row
        elif prev_offer_uncertain and last_codex_completed_row >= 0 and u_row > last_codex_completed_row:
            if SHORT_DECLINE_RE.match(_normalize_quotes(re.sub(r"</?USER_REQUEST>", "", u_text)).strip()):
                unverifiable_opt_out_after_audit = True

    # Also evaluate lastUserInput contextually against the immediately preceding turn's closing reply.
    if last_user_input:
        last_prev_offer = False
        if len(explicit_users) >= 2:
            prev_u_row = explicit_users[-2]["row"]
            prev_reply = None
            for pe in planner_events:
                if prev_u_row < pe["row"] < last_user_row:
                    prev_reply = pe
                elif pe["row"] >= last_user_row:
                    break
            if prev_reply is not None:
                pt, pok = _resolved_text(prev_reply)
                last_prev_offer = _planner_called_offer(prev_reply) or (pok and _is_closing_audit_offer(pt))
        if _is_user_opt_out(last_user_input, after_offer=last_prev_offer):
            any_opt_out = True
            last_opt_out_row = last_user_row

    cutoff = max(last_user_row, last_codex_completed_row, last_codex_propose_row)

    # ---- TIER 1: Post-Audit Closure (never runs diff) ----
    if last_codex_completed_row >= 0:
        if (
            unverifiable_opt_out_after_audit
            or any(r >= last_codex_completed_row for r in malformed_rows)
            or last_opt_out_row > last_codex_completed_row
        ):
            return {}

        tier1_files: list[str] = []
        seen_t1: set[str] = set()
        for pe in current_turn_planners:
            if pe["row"] <= cutoff:
                continue
            tcs, from_full = _resolved_tool_calls(pe)
            results = pe["generic_results"]
            for tc_idx, tc in enumerate(tcs):
                if tc_idx >= len(results):
                    continue
                gr = results[tc_idx]
                if gr["status"] != "DONE" or gr["error"]:
                    continue
                tname, args = _normalize_monitor_tool(tc, from_full=from_full)
                raw_path = _extract_edit_path(tname, args, from_full=from_full)
                if not raw_path:
                    continue
                norm = _normalize_path(raw_path, workspace_root)
                if not _is_substantive_code_path(norm, exclude_styles=True):
                    continue
                gr_text, _ = _resolved_text(gr)
                if _is_known_zero_edit(tname, args, gr_text, from_full=from_full):
                    continue
                if norm not in seen_t1:
                    seen_t1.add(norm)
                    tier1_files.append(norm)

        if not tier1_files:
            return {}
        shown = _format_shown_files(tier1_files)
        prov_label = "Claude" if last_completed_provider == "claude_agy" else "Codex"
        return {
            "decision": "continue",
            "reason": (
                f"[{prov_label} Re-Audit Guard] You modified code/config files ({shown}) in this turn after reading "
                f"a completed {prov_label} dispatch result, without proposing a follow-up dispatch or offering a verification "
                f"re-audit. Before concluding, call `offer_dispatch_prompt(task_tier='closure_reaudit', ...)` to render "
                f"the non-blocking ✓ / ✕ bar (or add one concise bold closing question), or briefly state why a re-audit "
                "is unnecessary (e.g., trivial/cosmetic edit or already converged)."
            ),
        }

    # ---- TIER 2: First-Pass Audit (strictly at most once per conversation) ----
    if (
        not conversation_id
        or codex_proposed_or_rejected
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
        tcs, from_full = _resolved_tool_calls(pe)
        results = pe["generic_results"]
        for tc_idx, tc in enumerate(tcs):
            if time.monotonic() > deadline:
                return {}
            if tc_idx >= len(results):
                continue
            gr = results[tc_idx]
            if gr["status"] != "DONE" or gr["error"]:
                continue
            tname, args = _normalize_monitor_tool(tc, from_full=from_full)
            raw_path = _extract_edit_path(tname, args, from_full=from_full)
            if not raw_path:
                continue
            norm = _normalize_path(raw_path, workspace_root)
            if not _is_substantive_code_path(norm, exclude_styles=True):
                continue

            remaining_for_single = max(1, TIER2_SINGLE_FILE_LINES - tier2_changed_lines)
            gr_text, _ = _resolved_text(gr)
            delta, diff_timed_out = _estimate_changed_lines(
                tname,
                args,
                gr_text,
                from_full=from_full,
                deadline=deadline,
                early_stop_at=remaining_for_single,
            )
            if diff_timed_out:
                return {}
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

    # Atomically claim the conversation's sole Tier-2 slot; fail open if already claimed or unwritable.
    if not _claim_tier2_marker(conversation_id):
        return {}

    shown = _format_shown_files(tier2_files)
    return {
        "decision": "continue",
        "reason": (
            f"[Codex First-Pass Audit Guard] You made substantial logic code edits in this turn "
            f"({len(seen_t2)} file(s), ~{tier2_changed_lines} changed lines: {shown}) in a conversation "
            "that has not consulted Codex/Claude yet. Before concluding, call `offer_dispatch_prompt(task_tier='routine_audit', ...)` "
            "to render the non-blocking ✓ / ✕ bar (or add one concise bold closing question), or briefly note why "
            "an audit is unnecessary (e.g., purely mechanical refactor)."
        ),
    }


def main() -> int:
    if os.environ.get("CODEX_MONITOR_CHILD") == "1":
        sys.stdout.write("{}")
        sys.stdout.flush()
        return 0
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
