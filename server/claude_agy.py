"""Google Antigravity CLI (agy) adapter for Claude dispatches.

Pure stdlib, Python 3.9+ compatible, and zero subprocess calls at import time.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

PROVIDER_CODEX = "codex"
PROVIDER_CLAUDE_AGY = "claude_agy"
PROVIDERS = (PROVIDER_CODEX, PROVIDER_CLAUDE_AGY)

CLAUDE_EFFORTS = ("low", "medium", "high")
SANDBOXES = ("read-only", "workspace-write")
MAX_CLAUDE_PROMPT_BYTES = 512 * 1024

CLAUDE_MODELS = (
    dict(
        slug="claude-opus-5-5",
        display_name="Claude Opus 5.5",
        description="Google 订阅 · 深度架构、复杂推理与高严谨审查",
        efforts=["low", "medium", "high"],
        default_effort="high",
        provider=PROVIDER_CLAUDE_AGY,
    ),
    dict(
        slug="claude-sonnet-5-5",
        display_name="Claude Sonnet 5.5",
        description="Google 订阅 · 高速日常代码审查、分析与开发",
        efforts=["low", "medium", "high"],
        default_effort="high",
        provider=PROVIDER_CLAUDE_AGY,
    ),
)

CLAUDE_MODEL_SLUGS = frozenset(m["slug"] for m in CLAUDE_MODELS)
CLAUDE_CONCRETE_TO_PAIR = {
    f"{m['slug']}-{ef}": (m["slug"], ef)
    for m in CLAUDE_MODELS
    for ef in CLAUDE_EFFORTS
}

SHARED_ORCHESTRATION_AND_NET_DENY = (
    "command(*)",
    "run_command(*)",
    "unsandboxed(*)",
    "mcp(*)",
    "call_mcp_tool(*)",
    "read_resource(*)",
    "list_resources(*)",
    "read_url(*)",
    "execute_url(*)",
    "search_web(*)",
    "invoke_subagent(*)",
    "define_subagent(*)",
    "run_workflow(*)",
    "swarm(*)",
    "schedule(*)",
    "send_message(*)",
    "manage_task(*)",
    "manage_subagents(*)",
    "ask_question(*)",
    "delete_knowledge(*)",
    "notebook_execution(*)",
)

READ_ONLY_DENY_RULES = (
    "write_file(*)",
    "edit_file(*)",
    "write_to_file(*)",
    "replace_file_content(*)",
    "multi_replace_file_content(*)",
    "sed_file(*)",
    "notebook_edit(*)",
    *SHARED_ORCHESTRATION_AND_NET_DENY,
)

WORKSPACE_WRITE_DENY_RULES = (
    "notebook_edit(*)",
    "write_file(~/.gemini/*)",
    "write_file(~/.codex/*)",
    "write_file(~/.ssh/*)",
    "edit_file(~/.gemini/*)",
    "edit_file(~/.codex/*)",
    "edit_file(~/.ssh/*)",
    *SHARED_ORCHESTRATION_AND_NET_DENY,
)


def normalize_provider(value, *, default=PROVIDER_CODEX):
    if value is None:
        return default
    if not isinstance(value, str) or value not in PROVIDERS:
        raise ValueError(f"Unsupported provider: {value!r}")
    return value


def is_claude_model_slug(model):
    return isinstance(model, str) and (model in CLAUDE_MODEL_SLUGS or model in CLAUDE_CONCRETE_TO_PAIR)


def provider_display_name(provider):
    return "Claude" if provider == PROVIDER_CLAUDE_AGY else "Codex"


def claude_models_catalog():
    return [dict(m, efforts=list(m["efforts"])) for m in CLAUDE_MODELS]


def validate_claude_options(model, effort, sandbox, fast_mode=False):
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Claude dispatch requires an explicit Claude model (claude-opus-5-5 or claude-sonnet-5-5)")
    if effort not in CLAUDE_EFFORTS:
        raise ValueError(f"Unsupported Claude effort: {effort} (expected one of {', '.join(CLAUDE_EFFORTS)})")
    if sandbox not in SANDBOXES:
        raise ValueError(f"Unsupported sandbox: {sandbox}")
    if type(fast_mode) is not bool:
        raise ValueError("Invalid fast_mode flag")
    if fast_mode:
        raise ValueError("Fast Mode is only supported for Codex, not Claude (agy)")

    if model in CLAUDE_MODEL_SLUGS:
        logical_model = model
    elif model in CLAUDE_CONCRETE_TO_PAIR:
        logical_model, embedded_effort = CLAUDE_CONCRETE_TO_PAIR[model]
        if embedded_effort != effort:
            raise ValueError(
                f"Conflicting Claude model slug {model!r} and effort {effort!r}; "
                f"use logical model {logical_model!r} with effort {effort!r}"
            )
    else:
        raise ValueError(
            f"Unsupported Claude model: {model!r} (expected one of {', '.join(sorted(CLAUDE_MODEL_SLUGS))})"
        )

    resolved_model = f"{logical_model}-{effort}"
    return logical_model, effort, resolved_model


def validate_claude_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Prompt cannot be empty")
    raw = prompt.encode("utf-8")
    if len(raw) > MAX_CLAUDE_PROMPT_BYTES:
        raise ValueError(
            f"Claude prompt exceeds maximum size of {MAX_CLAUDE_PROMPT_BYTES} UTF-8 bytes ({len(raw)} bytes)"
        )


def agy_executable():
    override = os.getenv("CODEX_MONITOR_AGY_BIN")
    candidates = (
        [override]
        if override
        else [
            shutil.which("agy"),
            str(Path.home() / ".local/bin/agy"),
            "/opt/homebrew/bin/agy",
            "/usr/local/bin/agy",
        ]
    )
    for value in candidates:
        if value and Path(value).is_file() and os.access(value, os.X_OK):
            return str(Path(value).resolve())
    raise FileNotFoundError("Antigravity CLI (agy) executable unavailable")


def agy_available():
    try:
        agy_executable()
        return True
    except FileNotFoundError:
        return False


def build_child_env(tmp_dir=None, agy_bin=None):
    """Build a minimal allowlisted environment for child `agy` processes.

    Excludes host ANTIGRAVITY_*, AGY_*, PLUGIN_*, CODEX_*, API keys, and
    loader/shell injection variables, and sets CODEX_MONITOR_CHILD=1 as a
    defense-in-depth recursion brake.
    """
    home_override = os.getenv("CODEX_MONITOR_AGY_HOME")
    home_dir = str(Path(home_override).expanduser().resolve()) if home_override else str(Path.home())

    path_parts = [
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
        "/opt/homebrew/bin",
        str(Path(home_dir) / ".local/bin"),
    ]
    if agy_bin:
        bin_parent = str(Path(agy_bin).resolve().parent)
        if bin_parent not in path_parts:
            path_parts.insert(0, bin_parent)

    env = {
        "PATH": ":".join(dict.fromkeys(p for p in path_parts if p)),
        "HOME": home_dir,
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TERM": "dumb",
        "TMPDIR": str(tmp_dir) if tmp_dir else tempfile.gettempdir(),
        "CODEX_MONITOR_CHILD": "1",
    }
    for key in ("USER", "LOGNAME"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def build_settings(sandbox):
    if sandbox == "read-only":
        return {
            "agentMode": "",
            "toolPermission": "request-review",
            "useG1Credits": False,
            "enableTerminalSandbox": True,
            "permissions": {"deny": list(READ_ONLY_DENY_RULES)},
        }
    if sandbox == "workspace-write":
        return {
            "agentMode": "accept-edits",
            "toolPermission": "request-review",
            "useG1Credits": False,
            "enableTerminalSandbox": True,
            "permissions": {"deny": list(WORKSPACE_WRITE_DENY_RULES)},
        }
    raise ValueError(f"Unsupported sandbox: {sandbox}")


def build_launch_args(agy_bin, resolved_model, sandbox, settings_path, resume_session_id=None):
    args = [
        str(agy_bin),
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--sandbox",
        "--disable-slash-commands",
        "--settings",
        str(settings_path),
        "--model",
        resolved_model,
    ]
    if sandbox == "workspace-write":
        args += ["--mode", "accept-edits"]
    if resume_session_id:
        args += ["--resume", resume_session_id]
    return args


def encode_stdin_prompt(prompt):
    """Encode exactly one NDJSON user message followed by a single newline."""
    return (
        json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    ).encode("utf-8")
