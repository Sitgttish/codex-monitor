"""Official Claude Code CLI (`claude -p`) backend adapter for Codex Monitor.

Pure-stdlib, Python 3.9+ compatible, zero subprocesses at import time.
Invokes the local Anthropic Claude Code CLI (`~/.local/bin/claude`) using the
user's authenticated Claude Pro/Max OAuth subscription with `--restricted`
project-settings isolation, OS-level `sandbox` enforcement (`failIfUnavailable`,
no unsandboxed fallback, no network, sensitive-path `denyRead`, and read-only
`work_dir` `denyWrite`), `disableAllHooks: true`, strict tool allowlists,
minimal fixed-PATH allowlisted env (`LANG=en_US.UTF-8`), and stdin prompt piping.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROVIDER_CLAUDE_CLI = "claude_cli"

CLAUDE_CLI_EFFORTS: Tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
CLAUDE_CLI_SANDBOXES: Tuple[str, ...] = ("read-only", "workspace-write")
CLAUDE_CLI_MAX_PROMPT_BYTES = 500 * 1024  # 500 KiB hard cap

CLAUDE_CLI_READ_ONLY_TOOLS = "Read,Grep,Glob,Bash"
CLAUDE_CLI_WORKSPACE_WRITE_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

# Verified against official Claude Code CLI v2.1.337 on Claude Pro/Max.
CLAUDE_CLI_MODELS: Dict[str, Dict[str, object]] = {
    "claude-fable-5-2": {
        "slug": "claude-fable-5-2",
        "display_name": "Claude Fable 5.2",
        "description": "Anthropic 旗舰 · 长程多文件重构、前端视觉调试与跨族终审",
        "efforts": list(CLAUDE_CLI_EFFORTS),
        "default_effort": "high",
    },
    "claude-opus-5-5": {
        "slug": "claude-opus-5-5",
        "display_name": "Claude Opus 5.5",
        "description": "Anthropic 高精度深度推理与架构审计（官方 CLI）",
        "efforts": list(CLAUDE_CLI_EFFORTS),
        "default_effort": "high",
    },
    "claude-sonnet-5-5": {
        "slug": "claude-sonnet-5-5",
        "display_name": "Claude Sonnet 5.5",
        "description": "Anthropic 高速高性价比 · 快速审校与迭代（官方 CLI）",
        "efforts": list(CLAUDE_CLI_EFFORTS),
        "default_effort": "high",
    },
}

DEFAULT_CLAUDE_CLI_MODEL = "claude-fable-5-2"

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# Sensitive host directories denied via monitor-owned --settings in addition to --restricted.
CLAUDE_CLI_SENSITIVE_DENY_RULES: Tuple[str, ...] = (
    "Read(~/.ssh/**)",
    "Edit(~/.ssh/**)",
    "Write(~/.ssh/**)",
    "Read(~/.aws/**)",
    "Edit(~/.aws/**)",
    "Write(~/.aws/**)",
    "Read(~/.codex/**)",
    "Edit(~/.codex/**)",
    "Write(~/.codex/**)",
    "Read(~/.gemini/**)",
    "Edit(~/.gemini/**)",
    "Write(~/.gemini/**)",
    "Read(~/.claude/**)",
    "Edit(~/.claude/**)",
    "Write(~/.claude/**)",
    "Read(~/.config/gh/**)",
    "Read(~/.config/gcloud/**)",
    "Read(~/.netrc)",
    "Read(~/.git-credentials)",
    "Read(~/.npmrc)",
    "Read(~/.pypirc)",
    "Read(~/.docker/config.json)",
    "Read(~/.kube/**)",
    "Read(~/.gnupg/**)",
    "Read(~/.azure/**)",
    "Read(~/.zsh_history)",
)

CLAUDE_CLI_GEMINI_GRANULAR_DENY_RULES: Tuple[str, ...] = (
    "Read(~/.gemini/antigravity/**)",
    "Edit(~/.gemini/antigravity/**)",
    "Write(~/.gemini/antigravity/**)",
    "Read(~/.gemini/antigravity-cli/**)",
    "Edit(~/.gemini/antigravity-cli/**)",
    "Write(~/.gemini/antigravity-cli/**)",
    "Read(~/.gemini/config/config.json)",
    "Edit(~/.gemini/config/config.json)",
    "Write(~/.gemini/config/config.json)",
    "Read(~/.gemini/config/mcp_config.json)",
    "Edit(~/.gemini/config/mcp_config.json)",
    "Write(~/.gemini/config/mcp_config.json)",
    "Read(~/.gemini/config/hooks.json)",
    "Edit(~/.gemini/config/hooks.json)",
    "Write(~/.gemini/config/hooks.json)",
    "Read(~/.gemini/sandbox/**)",
    "Edit(~/.gemini/sandbox/**)",
    "Write(~/.gemini/sandbox/**)",
    "Read(~/.gemini/*.json)",
    "Edit(~/.gemini/*.json)",
    "Write(~/.gemini/*.json)",
)

# OS-level sandbox filesystem protection (Seatbelt on macOS / bubblewrap on Linux)
# so even sandboxed Bash test/build commands cannot read credentials or escape cwd.
# `~/.gemini` ALWAYS remains in `denyRead`; when `work_dir` is a plugin under
# `~/.gemini/config/plugins`, `allowRead` selectively permits ONLY `resolved_work_dir`.
CLAUDE_CLI_SANDBOX_SENSITIVE_PATHS: Tuple[str, ...] = (
    "~/.ssh",
    "~/.aws",
    "~/.codex",
    "~/.gemini",
    "~/.claude",
    "~/.config/gh",
    "~/.config/gcloud",
    "~/.netrc",
    "~/.git-credentials",
    "~/.npmrc",
    "~/.pypirc",
    "~/.docker/config.json",
    "~/.kube",
    "~/.gnupg",
    "~/.azure",
    "~/.zsh_history",
)

CLAUDE_CLI_SANDBOX_GEMINI_GRANULAR_PATHS: Tuple[str, ...] = (
    "~/.gemini/antigravity",
    "~/.gemini/antigravity-cli",
    "~/.gemini/config/config.json",
    "~/.gemini/config/mcp_config.json",
    "~/.gemini/config/hooks.json",
    "~/.gemini/sandbox",
)

# Best-effort defense-in-depth Bash deny rules layered on top of OS Seatbelt/bubblewrap
# isolation (the primary security boundary is network.allowedDomains=[] + denyRead + denyWrite).
CLAUDE_CLI_SHARED_BASH_DENY_RULES: Tuple[str, ...] = (
    "Bash(git push)",
    "Bash(git push *)",
    "Bash(sudo)",
    "Bash(sudo *)",
    "Bash(curl *)",
    "Bash(wget *)",
    "Bash(ssh *)",
    "Bash(scp *)",
    "Bash(rsync *)",
    "Bash(rm -rf /*)",
    "Bash(rm -rf ~*)",
)

CLAUDE_CLI_READ_ONLY_BASH_DENY_RULES: Tuple[str, ...] = (
    "Bash(rm *)",
    "Bash(git add *)",
    "Bash(git commit *)",
    "Bash(git reset *)",
    "Bash(git checkout *)",
    "Bash(git clean *)",
    "Bash(git stash *)",
)

# Minimal environment allowlist for child `claude` processes.
# Never forward host PATH, Antigravity internal tokens, or API keys
# (ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY) so Claude Code always
# uses the user's OAuth subscription and never bills an API key accidentally.
_CLAUDE_CLI_ENV_ALLOWLIST: Tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def _is_exec(path: Optional[str]) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def contains_cjk(text: str) -> bool:
    return isinstance(text, str) and bool(_CJK_RE.search(text))


def claude_cli_executable() -> Optional[str]:
    """Locate the official `claude` binary without spawning any subprocess."""
    override = os.environ.get("CODEX_MONITOR_CLAUDE_BIN")
    if override is not None:
        cleaned = override.strip()
        return cleaned if _is_exec(cleaned) else None

    found = shutil.which("claude")
    if _is_exec(found):
        return found

    for candidate in (
        str(Path.home() / ".local/bin/claude"),
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ):
        if _is_exec(candidate):
            return candidate
    return None


def claude_cli_available() -> bool:
    return claude_cli_executable() is not None


def claude_cli_models_catalog() -> List[Dict[str, object]]:
    return [
        {
            "slug": str(spec["slug"]),
            "display_name": str(spec["display_name"]),
            "description": str(spec["description"]),
            "efforts": list(spec["efforts"]),  # type: ignore[arg-type]
            "default_effort": str(spec["default_effort"]),
            "provider": PROVIDER_CLAUDE_CLI,
        }
        for spec in CLAUDE_CLI_MODELS.values()
    ]


def claude_cli_provider_info() -> Dict[str, object]:
    return {
        "id": PROVIDER_CLAUDE_CLI,
        "label": "Claude Code (官方 CLI)",
        "subscription_label": "Claude 订阅",
        "available": claude_cli_available(),
        "supports_fast_mode": False,
        "efforts": list(CLAUDE_CLI_EFFORTS),
        "sandboxes": list(CLAUDE_CLI_SANDBOXES),
        "default_model": DEFAULT_CLAUDE_CLI_MODEL,
        "default_effort": "high",
    }


def _is_under_dir(path_str: Optional[str], parent: Path) -> bool:
    if not path_str:
        return False
    try:
        resolved = Path(path_str).expanduser().resolve()
        base = parent.expanduser().resolve()
        return resolved == base or base in resolved.parents
    except OSError:
        return False


def build_claude_cli_settings(
    sandbox: str = "read-only",
    work_dir: Optional[str] = None,
    log_dir: Optional[str] = None,
) -> Dict[str, object]:
    """Build monitor-owned settings JSON passed via `--settings` alongside `--restricted`.

    Enables Claude Code's native OS-level sandbox (`sandbox.enabled`,
    `failIfUnavailable`, `allowUnsandboxedCommands: false`, zero network) so
    unit tests and builds run safely with equal parity to Codex while blocking
    credential reads, outbound network, `.git` mutations in `workspace-write`,
    and all writes to `work_dir` in `read-only` mode.

    `~/.gemini` always stays in `sandbox.filesystem.denyRead`. When `work_dir`
    is an Antigravity plugin under `~/.gemini/config/plugins`, `allowRead`
    selectively permits only `resolved_work_dir` so `~/.gemini/antigravity-cli`,
    `~/.gemini/config/config.json`, and sibling plugins stay unreadable.
    """
    if sandbox not in CLAUDE_CLI_SANDBOXES:
        raise ValueError(f"Unsupported sandbox {sandbox!r} for claude_cli")
    if not work_dir or not isinstance(work_dir, str) or not work_dir.strip():
        raise ValueError("build_claude_cli_settings requires an explicit work_dir (fail-closed)")

    try:
        resolved_wd_path = Path(work_dir).expanduser().resolve()
    except OSError as exc:
        raise ValueError(f"Invalid work_dir for claude_cli settings: {work_dir!r}") from exc
    resolved_wd = str(resolved_wd_path)

    plugins_root = Path.home() / ".gemini" / "config" / "plugins"
    under_plugins = _is_under_dir(resolved_wd, plugins_root)
    if under_plugins:
        deny = [r for r in CLAUDE_CLI_SENSITIVE_DENY_RULES if "~/.gemini/**" not in r]
        deny.extend(CLAUDE_CLI_GEMINI_GRANULAR_DENY_RULES)
        sb_allow_read: List[str] = [resolved_wd]
    else:
        deny = list(CLAUDE_CLI_SENSITIVE_DENY_RULES)
        sb_allow_read = []

    sb_deny_read = list(CLAUDE_CLI_SANDBOX_SENSITIVE_PATHS)
    if log_dir:
        try:
            resolved_ld = str(Path(log_dir).expanduser().resolve())
            if resolved_ld not in sb_deny_read:
                sb_deny_read.append(resolved_ld)
        except OSError:
            pass

    deny.extend(CLAUDE_CLI_SHARED_BASH_DENY_RULES)
    if sandbox == "workspace-write" and under_plugins:
        # Seatbelt write allowlist already restricts writes to cwd and /tmp.
        # Keep `~/.gemini` in `denyRead` (with `allowRead: [resolved_wd]`), but
        # replace broad `~/.gemini` in `denyWrite` with granular sensitive paths so
        # `npm run build` / `.pytest_cache` can write inside the plugin `work_dir`.
        sb_deny_write = [p for p in sb_deny_read if p != "~/.gemini"]
        for gp in CLAUDE_CLI_SANDBOX_GEMINI_GRANULAR_PATHS:
            if gp not in sb_deny_write:
                sb_deny_write.append(gp)
    else:
        sb_deny_write = list(sb_deny_read)
    if sandbox == "read-only":
        deny.extend(CLAUDE_CLI_READ_ONLY_BASH_DENY_RULES)
        if resolved_wd not in sb_deny_write:
            sb_deny_write.insert(0, resolved_wd)
        allow = ["Read(./**)", "Grep(./**)", "Glob(./**)", "Bash"]
    else:
        git_dir = str(resolved_wd_path / ".git")
        if git_dir not in sb_deny_write:
            sb_deny_write.insert(0, git_dir)
        deny.extend(["Edit(.git/**)", "Write(.git/**)"])
        # Prevent a sandboxed child from rewriting monitor's own hooks/launcher
        # whether `work_dir` is the plugin root itself or an ancestor directory.
        if resolved_wd_path == _PLUGIN_ROOT or _is_under_dir(str(_PLUGIN_ROOT), resolved_wd_path):
            rel_prefix = ""
            if resolved_wd_path != _PLUGIN_ROOT:
                try:
                    rel_prefix = str(_PLUGIN_ROOT.relative_to(resolved_wd_path)).strip("/") + "/"
                except ValueError:
                    rel_prefix = ""
            for rel in ("hooks.json", "mcp_config.json", "plugin.json", "bin"):
                target_path = str(_PLUGIN_ROOT / rel)
                if target_path not in sb_deny_write:
                    sb_deny_write.append(target_path)
                rule_rel = f"{rel_prefix}{rel}"
                if rel == "bin":
                    deny.extend([f"Edit({rule_rel}/**)", f"Write({rule_rel}/**)"])
                else:
                    deny.extend([f"Edit({rule_rel})", f"Write({rule_rel})"])
        allow = ["Read(./**)", "Grep(./**)", "Glob(./**)", "Edit(./**)", "Write(./**)", "Bash"]

    filesystem_cfg: Dict[str, object] = {
        "denyRead": sb_deny_read,
        "denyWrite": sb_deny_write,
    }
    if sb_allow_read:
        filesystem_cfg["allowRead"] = sb_allow_read

    return {
        "disableAllHooks": True,
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "excludedCommands": [],
            "filesystem": filesystem_cfg,
            "network": {
                "allowedDomains": [],
                "allowLocalBinding": False,
                "allowAllUnixSockets": False,
            },
        },
        "permissions": {
            "allow": allow,
            "deny": deny,
            "additionalDirectories": [],
        },
    }


def validate_claude_cli_options(
    model: str,
    effort: str,
    sandbox: str,
    fast_mode: bool = False,
) -> Tuple[str, str, str, str]:
    """Validate and resolve official Claude CLI options.

    Returns `(model_slug, resolved_model, effort, sandbox)`.
    """
    if not isinstance(model, str):
        raise ValueError("Unsupported Claude CLI model: must be a string")
    model_slug = model.strip()
    spec = CLAUDE_CLI_MODELS.get(model_slug)
    if spec is None:
        allowed = ", ".join(CLAUDE_CLI_MODELS.keys())
        raise ValueError(
            f"Unsupported Claude CLI model {model!r}; allowed models: {allowed}"
        )

    if not isinstance(effort, str):
        raise ValueError("Unsupported Claude CLI effort: must be a string")
    eff = effort.strip().lower()
    allowed_efforts = spec["efforts"]
    if eff not in allowed_efforts:  # type: ignore[operator]
        raise ValueError(
            f"Unsupported effort {effort!r} for {model_slug}; allowed: {', '.join(allowed_efforts)}"  # type: ignore[arg-type]
        )

    if sandbox not in CLAUDE_CLI_SANDBOXES:
        raise ValueError(
            f"Unsupported sandbox {sandbox!r} for claude_cli; allowed: {', '.join(CLAUDE_CLI_SANDBOXES)}"
        )

    if not isinstance(fast_mode, bool):
        raise ValueError("fast_mode must be a boolean")
    if fast_mode:
        raise ValueError("Fast Mode is not supported for Claude CLI (claude_cli) dispatches")

    return model_slug, model_slug, eff, sandbox


def build_claude_cli_launch_args(
    *,
    model: str,
    effort: str,
    sandbox: str,
    settings_file: Optional[Path] = None,
    resume_session_id: Optional[str] = None,
) -> List[str]:
    """Build exact argv for `claude -p` (prompt is passed via stdin, never argv).

    Uses `--restricted` to ignore project/local/user settings files, block hooks
    and WebFetch, and confine file tools to the working directory, while
    explicitly enabling OS-sandboxed `Bash` via `--tools` alongside monitor-owned
    `--settings` (`sandbox.enabled`, `failIfUnavailable`, zero network,
    `disableAllHooks: true`, and sensitive path `denyRead`/`denyWrite`).
    """
    exe = claude_cli_executable()
    if not exe:
        raise FileNotFoundError(
            "Official Claude CLI (`claude`) not found. Install Claude Code CLI or set CODEX_MONITOR_CLAUDE_BIN."
        )

    model_slug, _, eff, sb = validate_claude_cli_options(model, effort, sandbox, False)
    if resume_session_id is not None:
        if not isinstance(resume_session_id, str) or not _UUID_RE.fullmatch(resume_session_id):
            raise ValueError(f"Invalid Claude CLI resume_session_id: {resume_session_id!r}")

    args = [
        exe,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--restricted",
        "--strict-mcp-config",
        "--permission-prompts",
        "none",
        "--no-chrome",
        "--disable-slash-commands",
        "--model",
        model_slug,
        "--effort",
        eff,
    ]
    if settings_file is not None:
        args.extend(["--settings", str(settings_file)])
    if sb == "workspace-write":
        args.extend(["--permission-mode", "acceptEdits", "--tools", CLAUDE_CLI_WORKSPACE_WRITE_TOOLS])
    else:
        args.extend(["--permission-mode", "dontAsk", "--tools", CLAUDE_CLI_READ_ONLY_TOOLS])
    if resume_session_id:
        args.extend(["--resume", resume_session_id])
    return args


def build_claude_cli_env(
    base_env: Optional[Dict[str, str]] = None,
    *,
    claude_bin: Optional[str] = None,
    sandbox: str = "read-only",
) -> Dict[str, str]:
    """Construct a minimal allowlisted environment with fixed safe PATH and en_US locale."""
    src = os.environ if base_env is None else base_env
    clean: Dict[str, str] = {}
    for key in _CLAUDE_CLI_ENV_ALLOWLIST:
        val = src.get(key)
        if val is not None:
            clean[key] = val

    home = clean.get("HOME") or str(Path.home())
    clean["HOME"] = home
    path_parts: List[str] = []
    if claude_bin:
        bin_dir = str(Path(claude_bin).resolve().parent)
        if bin_dir not in path_parts:
            path_parts.append(bin_dir)
    for fixed in (str(Path(home) / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if fixed not in path_parts:
            path_parts.append(fixed)
    clean["PATH"] = os.pathsep.join(path_parts)
    # Keep locale strictly en_US.UTF-8 for official Claude CLI calls.
    # Intentionally omit TZ so macOS native system timezone is used without artificial overrides.
    clean["LANG"] = "en_US.UTF-8"
    clean["LC_ALL"] = "en_US.UTF-8"
    clean["TERM"] = "dumb"
    clean["NO_COLOR"] = "1"
    clean["DISABLE_AUTOUPDATER"] = "1"
    clean["CODEX_MONITOR_CHILD"] = "1"
    if sandbox == "read-only":
        clean["PYTHONDONTWRITEBYTECODE"] = "1"
    return clean
