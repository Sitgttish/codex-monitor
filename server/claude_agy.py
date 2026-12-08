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
PROVIDER_CLAUDE_CLI = "claude_cli"
PROVIDER_GEMINI_AGY = "gemini_agy"
PROVIDERS = (PROVIDER_CODEX, PROVIDER_CLAUDE_AGY, PROVIDER_CLAUDE_CLI, PROVIDER_GEMINI_AGY)

CLAUDE_EFFORTS = ("low", "medium", "high")
GEMINI_CARBON_EFFORTS = ("low", "medium", "high")
GEMINI_EXTENDED_EFFORTS = ("low", "medium", "high", "xhigh")
GEMINI_ALL_EFFORTS = GEMINI_EXTENDED_EFFORTS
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

GEMINI_MODELS = (
    dict(
        slug="gemini-4-carbon",
        display_name="Gemini 4 Carbon",
        description="Google 订阅 · 深度推演、长链路疑难排查与第三家族独立只读审查",
        efforts=["low", "medium", "high"],
        default_effort="high",
        provider=PROVIDER_GEMINI_AGY,
    ),
    dict(
        slug="gemini-4-hydrogen",
        display_name="Gemini 4 Hydrogen",
        description="Google 订阅 · 低成本高吞吐只读大文本摘要与批量提取",
        efforts=["low", "medium", "high", "xhigh"],
        default_effort="high",
        provider=PROVIDER_GEMINI_AGY,
    ),
    dict(
        slug="gemini-4-neon",
        display_name="Gemini 4 Neon",
        description="Google 订阅 · 隔离上下文独立推演（支持 xhigh）",
        efforts=["low", "medium", "high", "xhigh"],
        default_effort="high",
        provider=PROVIDER_GEMINI_AGY,
    ),
)

DEFAULT_GEMINI_AGY_MODEL = "gemini-4-carbon"

CLAUDE_MODEL_SLUGS = frozenset(m["slug"] for m in CLAUDE_MODELS)
CLAUDE_CONCRETE_TO_PAIR = {
    f"{m['slug']}-{ef}": (m["slug"], ef)
    for m in CLAUDE_MODELS
    for ef in CLAUDE_EFFORTS
}

GEMINI_MODEL_SLUGS = frozenset(m["slug"] for m in GEMINI_MODELS)
GEMINI_MODEL_EFFORTS = {m["slug"]: tuple(m["efforts"]) for m in GEMINI_MODELS}
GEMINI_CONCRETE_TO_PAIR = {
    f"{m['slug']}-{ef}": (m["slug"], ef)
    for m in GEMINI_MODELS
    for ef in m["efforts"]
}

# Valid `agy` permission resource kinds are strictly:
#   command(...), read_file(...), write_file(...), read_url(...), execute_url(...), mcp(...)
# Tool-name rules (e.g. invoke_subagent(*), schedule(*), edit_file(*)) and deprecated
# `unsandboxed(*)` are ignored by agy and must NOT be emitted; forbidden tools are
# enforced by the live monitor tripwire in Runner._watch + events.py.
AGY_FORBIDDEN_TOOLS = frozenset(
    {
        "invoke_subagent",
        "define_subagent",
        "manage_subagents",
        "schedule",
        "swarm",
        "run_workflow",
        "send_message",
        "ask_question",
        "search_web",
        "read_url_content",
        "open_browser_url",
        "browser_subagent",
        "delete_knowledge",
        "notebook_execution",
        "notebook_edit",
    }
)

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# Shared sensitive host paths protected via expanded absolute `read_file(...)` / `write_file(...)`
# rules (no `~` or `*` globs, which agy filters out).
AGY_SENSITIVE_REL_PATHS = (
    ".ssh",
    ".aws",
    ".codex",
    ".gemini",
    ".claude",
    ".config/gh",
    ".config/gcloud",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".docker/config.json",
    ".kube",
    ".gnupg",
    ".azure",
    ".zsh_history",
)

AGY_GEMINI_GRANULAR_REL_PATHS = (
    ".gemini/antigravity",
    ".gemini/antigravity-cli",
    ".gemini/config/config.json",
    ".gemini/config/mcp_config.json",
    ".gemini/config/hooks.json",
    ".gemini/sandbox",
)

# Best-effort defense-in-depth command deny prefixes (real isolation comes from
# `toolPermission: "proceed-in-sandbox"`, `enableTerminalSandbox: true`,
# `allowNonWorkspaceAccess: false`, `write_file(*)` in read-only, and expanded
# `read_file(...)`/`write_file(...)` rules).
SHARED_NET_AND_CMD_DENY = (
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
    "command(git push)",
    "command(sudo)",
    "command(curl)",
    "command(wget)",
    "command(ssh)",
    "command(scp)",
    "command(rsync)",
)

READ_ONLY_CMD_DENY = (
    "command(rm)",
    "command(mv)",
    "command(git add)",
    "command(git commit)",
    "command(git reset)",
    "command(git checkout)",
    "command(git clean)",
    "command(git stash)",
)

READ_ONLY_DENY_RULES = (
    "write_file(*)",
    *READ_ONLY_CMD_DENY,
    *SHARED_NET_AND_CMD_DENY,
)

WORKSPACE_WRITE_DENY_RULES = (*SHARED_NET_AND_CMD_DENY,)


def normalize_provider(value, *, default=PROVIDER_CODEX):
    if value is None:
        return default
    if not isinstance(value, str) or value not in PROVIDERS:
        raise ValueError(f"Unsupported provider: {value!r}")
    return value


def is_claude_model_slug(model):
    return isinstance(model, str) and (
        model in CLAUDE_MODEL_SLUGS
        or model in CLAUDE_CONCRETE_TO_PAIR
        or model.strip().lower().startswith("claude-")
    )


def is_gemini_model_slug(model):
    return isinstance(model, str) and (
        model in GEMINI_MODEL_SLUGS
        or model in GEMINI_CONCRETE_TO_PAIR
        or model.strip().lower().startswith("gemini-")
    )


def is_agy_provider(provider):
    return provider in (PROVIDER_CLAUDE_AGY, PROVIDER_GEMINI_AGY)


def provider_family(provider):
    if provider == PROVIDER_GEMINI_AGY:
        return "gemini"
    if provider in (PROVIDER_CLAUDE_AGY, PROVIDER_CLAUDE_CLI):
        return "claude"
    return "codex"


def provider_display_name(provider):
    if provider == PROVIDER_GEMINI_AGY:
        return "Gemini"
    if provider == PROVIDER_CLAUDE_AGY:
        return "Claude"
    if provider == PROVIDER_CLAUDE_CLI:
        return "Claude Code"
    return "Codex"


def claude_models_catalog():
    return [dict(m, efforts=list(m["efforts"])) for m in CLAUDE_MODELS]


def gemini_models_catalog():
    return [dict(m, efforts=list(m["efforts"])) for m in GEMINI_MODELS]


def validate_gemini_options(model, effort, sandbox, fast_mode=False):
    if not isinstance(model, str) or not model.strip():
        raise ValueError(
            "Gemini dispatch requires an explicit Gemini model (gemini-4-carbon, gemini-4-hydrogen, or gemini-4-neon)"
        )
    if sandbox not in SANDBOXES:
        raise ValueError(f"Unsupported sandbox: {sandbox}")
    if sandbox != "read-only":
        raise ValueError(
            "Gemini (agy) Phase 1 only supports read-only sandbox (workspace-write requires Phase 2 git worktree isolation)"
        )
    if type(fast_mode) is not bool:
        raise ValueError("Invalid fast_mode flag")
    if fast_mode:
        raise ValueError("Fast Mode is only supported for Codex, not Gemini (agy)")

    if model in GEMINI_MODEL_SLUGS:
        logical_model = model
    elif model in GEMINI_CONCRETE_TO_PAIR:
        logical_model, embedded_effort = GEMINI_CONCRETE_TO_PAIR[model]
        if embedded_effort != effort:
            raise ValueError(
                f"Conflicting Gemini model slug {model!r} and effort {effort!r}; "
                f"use logical model {logical_model!r} with effort {effort!r}"
            )
    else:
        raise ValueError(
            f"Unsupported Gemini model: {model!r} (expected one of {', '.join(sorted(GEMINI_MODEL_SLUGS))})"
        )

    allowed_efforts = GEMINI_MODEL_EFFORTS[logical_model]
    if effort not in allowed_efforts:
        raise ValueError(
            f"Unsupported effort {effort!r} for {logical_model} (expected one of {', '.join(allowed_efforts)})"
        )

    resolved_model = f"{logical_model}-{effort}"
    return logical_model, effort, resolved_model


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


def build_child_env(tmp_dir=None, agy_bin=None, sandbox="read-only"):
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
    if sandbox == "read-only":
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    for key in ("USER", "LOGNAME"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _is_under_dir(path_str, parent):
    if not path_str:
        return False
    try:
        resolved = Path(path_str).expanduser().resolve()
        base = Path(parent).expanduser().resolve()
        return resolved == base or base in resolved.parents
    except OSError:
        return False


def _expanded_sensitive_paths(work_dir=None, log_dir=None):
    home_override = os.getenv("CODEX_MONITOR_AGY_HOME")
    home_dir = Path(home_override).expanduser().resolve() if home_override else Path.home().resolve()
    plugins_root = home_dir / ".gemini" / "config" / "plugins"
    under_plugins = _is_under_dir(work_dir, plugins_root)
    paths = []
    for rel in AGY_SENSITIVE_REL_PATHS:
        if rel == ".gemini" and under_plugins:
            for g_rel in AGY_GEMINI_GRANULAR_REL_PATHS:
                paths.append(str(home_dir / g_rel))
        else:
            paths.append(str(home_dir / rel))
    if log_dir:
        try:
            ld = str(Path(log_dir).expanduser().resolve())
            if ld not in paths:
                paths.append(ld)
        except OSError:
            pass
    return paths


def build_settings(sandbox, work_dir=None, log_dir=None):
    if sandbox not in SANDBOXES:
        raise ValueError(f"Unsupported sandbox: {sandbox}")
    sensitive_paths = _expanded_sensitive_paths(work_dir=work_dir, log_dir=log_dir)
    read_denies = [f"read_file({p})" for p in sensitive_paths]

    if sandbox == "read-only":
        deny = [*READ_ONLY_DENY_RULES, *read_denies]
        return {
            "agentMode": "",
            "toolPermission": "proceed-in-sandbox",
            "useG1Credits": False,
            "enableTerminalSandbox": True,
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "deny": deny,
            },
        }

    write_denies = [f"write_file({p})" for p in sensitive_paths]
    if work_dir:
        try:
            resolved_wd = Path(work_dir).expanduser().resolve()
        except OSError:
            resolved_wd = Path(work_dir)
        git_dir = str(resolved_wd / ".git")
        if f"write_file({git_dir})" not in write_denies:
            write_denies.append(f"write_file({git_dir})")
        # Protect monitor's own hooks/launcher when work_dir is the plugin root or an ancestor.
        if resolved_wd == _PLUGIN_ROOT or _is_under_dir(str(_PLUGIN_ROOT), resolved_wd):
            for rel in ("hooks.json", "mcp_config.json", "plugin.json", "bin"):
                rule = f"write_file({_PLUGIN_ROOT / rel})"
                if rule not in write_denies:
                    write_denies.append(rule)

    deny = [*WORKSPACE_WRITE_DENY_RULES, *read_denies, *write_denies]
    return {
        "agentMode": "accept-edits",
        "toolPermission": "proceed-in-sandbox",
        "useG1Credits": False,
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "deny": deny,
        },
    }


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
