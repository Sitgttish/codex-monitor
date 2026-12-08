#!/usr/bin/env bash
set -euo pipefail

# Codex Monitor 一键安装 / 环境初始化脚本
# 支持两种用法：
#   1. 已 clone 到 ~/.gemini/config/plugins/codex-monitor：直接运行 ./setup.sh（原地初始化 .venv）
#   2. clone 到其他目录：运行 ./setup.sh 会自动安装/同步到 ~/.gemini/config/plugins/codex-monitor 并初始化 .venv
#      （如只想在当前目录开发测试，可传 --local）

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_TARGET="${HOME}/.gemini/config/plugins/codex-monitor"
LOCAL_ONLY=false
TARGET_DIR=""

canonical_path() {
  local raw="$1"
  if [[ -d "$raw" ]]; then
    (cd -P "$raw" && pwd)
  else
    local parent base
    parent="$(dirname "$raw")"
    base="$(basename "$raw")"
    if [[ -d "$parent" ]]; then
      echo "$(cd -P "$parent" && pwd)/${base}"
    else
      echo "$raw"
    fi
  fi
}

is_codex_monitor_dir() {
  local dir="$1"
  [[ -f "${dir}/plugin.json" && ! -L "${dir}/plugin.json" ]] || return 1
  python3 -c 'import json,sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
    sys.exit(0 if isinstance(data, dict) and data.get("name") == "codex-monitor" else 1)
except Exception:
    sys.exit(1)' "${dir}/plugin.json"
}

usage() {
  cat <<'EOF'
用法: ./setup.sh [--local] [--target <目录>]

选项:
  --local          仅在当前目录初始化 .venv，不复制到 ~/.gemini/config/plugins/codex-monitor
  --target <目录>  自定义安装目标目录（默认：~/.gemini/config/plugins/codex-monitor）
  -h, --help       显示帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --local)
      LOCAL_ONLY=true
      shift
      ;;
    --target)
      [[ $# -ge 2 ]] || { echo "错误：--target 需要指定目录" >&2; exit 1; }
      TARGET_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

# 检查操作系统（当前原生支持 macOS / Linux / WSL2）
OS_NAME="$(uname -s)"
if [[ "$OS_NAME" != "Darwin" && "$OS_NAME" != "Linux" ]]; then
  echo "警告：检测到系统为 ${OS_NAME}。Codex Monitor 当前原生支持 macOS / Linux（Windows 请在 WSL2 内使用）。" >&2
fi

# 决定目标插件目录并规范化路径，防止相对路径/软链绕过检查或误伤无关目录
RAW_TARGET=""
if [[ "$LOCAL_ONLY" == true ]]; then
  INSTALL_DIR="$SCRIPT_DIR"
elif [[ -n "$TARGET_DIR" ]]; then
  RAW_TARGET="${TARGET_DIR%/}"
  if [[ -L "$RAW_TARGET" ]]; then
    echo "错误：拒绝写入软链接目标目录：${TARGET_DIR}" >&2
    exit 1
  fi
  INSTALL_DIR="$(canonical_path "$TARGET_DIR")"
elif [[ "$SCRIPT_DIR" == "${HOME}/.gemini/config/plugins/"* ]]; then
  INSTALL_DIR="$SCRIPT_DIR"
else
  RAW_TARGET="${DEFAULT_TARGET%/}"
  if [[ -L "$RAW_TARGET" ]]; then
    echo "错误：拒绝写入软链接目标目录：${DEFAULT_TARGET}" >&2
    exit 1
  fi
  INSTALL_DIR="$(canonical_path "$DEFAULT_TARGET")"
fi

OWNED_ITEMS=(plugin.json mcp_config.json hooks.json requirements.txt setup.sh README.md LICENSE assets bin rules server ui skills)

# 如需复制到目标目录，仅复制插件自有文件并通过清单精确清理过期旧文件（绝不触碰用户自有文件或软链子目录）
if [[ "$INSTALL_DIR" != "$SCRIPT_DIR" ]]; then
  if [[ -e "$INSTALL_DIR" && ! -d "$INSTALL_DIR" ]]; then
    echo "错误：目标路径不是目录：${INSTALL_DIR}" >&2
    exit 1
  fi
  if [[ -L "$INSTALL_DIR" ]]; then
    echo "错误：拒绝写入软链接目标目录：${INSTALL_DIR}" >&2
    exit 1
  fi
  if [[ -d "$INSTALL_DIR" && -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]] && ! is_codex_monitor_dir "$INSTALL_DIR"; then
    echo "错误：目标目录非空且未识别为 codex-monitor 插件目录，已拒绝写入以防误删无关文件：${INSTALL_DIR}" >&2
    echo "请指定空目录或已有的 codex-monitor 插件目录。" >&2
    exit 1
  fi
  echo "==> 正在安装插件文件到: ${INSTALL_DIR}"
  mkdir -p "$INSTALL_DIR"
  python3 - "$SCRIPT_DIR" "$INSTALL_DIR" "${OWNED_ITEMS[@]}" <<'PYEOF'
import os, shutil, sys, tempfile
from pathlib import Path

src_root = Path(sys.argv[1]).resolve()
dst_root = Path(sys.argv[2]).resolve()
owned = sys.argv[3:]
owned_roots = set(owned)
manifest_path = dst_root / ".codex-monitor-manifest"

if manifest_path.is_symlink():
    raise SystemExit(f"错误：拒绝写入软链接清单文件：{manifest_path}")

def ensure_no_symlink_components(base: Path, rel: Path):
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise SystemExit(f"错误：拒绝操作软链接路径：{cur}")

new_files = set()
for item in owned:
    src = src_root / item
    if not src.exists():
        continue
    if src.is_file():
        rel = Path(item)
        ensure_no_symlink_components(dst_root, rel)
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        new_files.add(rel.as_posix())
    elif src.is_dir():
        ensure_no_symlink_components(dst_root, Path(item))
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", "node_modules", ".git")]
            for fname in filenames:
                if fname == ".DS_Store":
                    continue
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    continue
                rel = fpath.relative_to(src_root)
                ensure_no_symlink_components(dst_root, rel)
                dst = dst_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fpath, dst)
                new_files.add(rel.as_posix())

if manifest_path.is_file():
    old_files = {
        line.strip()
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    for stale in sorted(old_files - new_files, reverse=True):
        rel = Path(stale)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] not in owned_roots:
            continue
        ensure_no_symlink_components(dst_root, rel)
        target = dst_root / rel
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)

fd, tmp_name = tempfile.mkstemp(prefix=".tmp-manifest-", dir=dst_root)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(new_files)) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_name, manifest_path)
finally:
    Path(tmp_name).unlink(missing_ok=True)
PYEOF
else
  echo "==> 原地初始化插件目录: ${INSTALL_DIR}"
fi

chmod +x "${INSTALL_DIR}/bin/codex-monitor-server" "${INSTALL_DIR}/bin/wait_dispatch.py" "${INSTALL_DIR}/bin/reaudit_stop_hook.py"

# 寻找 Python 3.10+
find_python() {
  local candidates=(
    "${CODEX_MONITOR_PYTHON:-}"
    "$(command -v python3.13 2>/dev/null || true)"
    "$(command -v python3.12 2>/dev/null || true)"
    "$(command -v python3.11 2>/dev/null || true)"
    "$(command -v python3.10 2>/dev/null || true)"
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3"
    "${HOME}/miniconda3/bin/python3"
    "${HOME}/anaconda3/bin/python3"
    "${HOME}/.local/bin/python3"
    "$(command -v python3 2>/dev/null || true)"
  )
  for py in "${candidates[@]}"; do
    if [[ -n "$py" && -x "$py" ]]; then
      if "$py" -c "import sys; assert sys.version_info >= (3, 10)" >/dev/null 2>&1; then
        echo "$py"
        return 0
      fi
    fi
  done
  return 1
}

VENV_DIR="${INSTALL_DIR}/.venv"

if command -v uv >/dev/null 2>&1; then
  echo "==> 使用 uv 创建并安装 Python 3.10+ 虚拟环境 (.venv)..."
  if ! uv venv --python ">=3.10" "$VENV_DIR"; then
    PYTHON_BIN="$(find_python || true)"
    if [[ -z "$PYTHON_BIN" ]]; then
      echo "错误：未找到 Python 3.10+。请先安装（macOS 可执行：brew install python@3.12）。" >&2
      exit 1
    fi
    uv venv --python "$PYTHON_BIN" "$VENV_DIR"
  fi
  uv pip install --python "${VENV_DIR}/bin/python3" -r "${INSTALL_DIR}/requirements.txt"
else
  PYTHON_BIN="$(find_python || true)"
  if [[ -z "$PYTHON_BIN" ]]; then
    echo "错误：未找到 Python 3.10+（macOS 系统自带的 /usr/bin/python3 通常是 3.9，无法运行）。" >&2
    echo "请先安装 Python 3.10+，例如：" >&2
    echo "  macOS:  brew install python@3.12" >&2
    echo "  Ubuntu: sudo apt install python3.12 python3.12-venv" >&2
    echo "安装后重新运行 ./setup.sh 即可。" >&2
    exit 1
  fi
  PY_VER="$("$PYTHON_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
  echo "==> 使用 ${PYTHON_BIN} (Python ${PY_VER}) 创建虚拟环境 (.venv)..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
  "${VENV_DIR}/bin/python3" -m pip install --upgrade pip >/dev/null
  "${VENV_DIR}/bin/python3" -m pip install -r "${INSTALL_DIR}/requirements.txt"
fi

# 校验 Python 依赖并实际构造 FastMCP 服务（验证装饰器与资源注册兼容）
echo "==> 校验 Python 依赖与 MCP 服务注册..."
"${VENV_DIR}/bin/python3" -c "import sys; sys.path.insert(0, sys.argv[1]); import mcp, psutil; from server.server import create_server; create_server(); print('OK: mcp + psutil + FastMCP 注册就绪')" "${INSTALL_DIR}"

# 检查 Codex CLI 与登录状态（仅提示，不阻断安装）
CODEX_BIN=""
for candidate in \
  "${CODEX_MONITOR_CODEX_BIN:-}" \
  "$(command -v codex 2>/dev/null || true)" \
  "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex" \
  "/Applications/Codex.app/Contents/Resources/codex"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    CODEX_BIN="$candidate"
    break
  fi
done

echo ""
echo "========================================================"
echo "  Codex Monitor 安装完成！"
echo "  插件目录: ${INSTALL_DIR}"
echo "========================================================"

if [[ -n "$CODEX_BIN" ]]; then
  echo "[✓] 检测到 Codex CLI: ${CODEX_BIN}"
else
  echo "[!] 暂未检测到 codex CLI，请先安装并登录："
  echo "    npm i -g @openai/codex && codex login"
  echo "    （macOS 也可直接安装 Codex.app / ChatGPT.app）"
fi

if [[ ! -f "${HOME}/.codex/auth.json" ]]; then
  echo "[!] 未检测到 ~/.codex/auth.json，使用前请先在终端运行: codex login"
else
  echo "[✓] 检测到 Codex 登录凭据 (~/.codex/auth.json)"
fi

AGY_BIN=""
for candidate in \
  "${CODEX_MONITOR_AGY_BIN:-}" \
  "$(command -v agy 2>/dev/null || true)" \
  "${HOME}/.local/bin/agy" \
  "/opt/homebrew/bin/agy" \
  "/usr/local/bin/agy"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    AGY_BIN="$candidate"
    break
  fi
done

if [[ -n "$AGY_BIN" ]]; then
  echo "[✓] 检测到 Antigravity CLI (Google 订阅 Gemini Carbon + Claude 多引擎就绪): ${AGY_BIN}"
else
  echo "[!] 强烈推荐安装 Antigravity 官方 CLI (agy)，零额外成本解锁 Google 订阅 Gemini Carbon + Claude 跨族协同："
  echo "    curl -fsSL https://antigravity.google/cli/install.sh | bash"
  echo "    （安装后在终端运行一次 agy 完成 Google 登录即可；未安装时插件会自动回退为纯 Codex 模式）"
fi

CLAUDE_BIN=""
for candidate in \
  "${CODEX_MONITOR_CLAUDE_BIN:-}" \
  "$(command -v claude 2>/dev/null || true)" \
  "${HOME}/.local/bin/claude" \
  "/opt/homebrew/bin/claude" \
  "/usr/local/bin/claude"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    CLAUDE_BIN="$candidate"
    break
  fi
done

if [[ -n "$CLAUDE_BIN" ]]; then
  echo "[✓] 检测到可选官方 Claude Code CLI (claude_cli 引擎就绪): ${CLAUDE_BIN}"
else
  echo "[i] 未检测到官方 Claude Code CLI（可选：如有 Anthropic 订阅可安装 claude，未安装时自动跳过）"
fi

echo ""
echo "下一步："
echo "  1. 打开 Antigravity（无需重启，插件会自动加载；若之前装过旧版，请在 MCP Servers 中刷新 codex-monitor_monitor）。"
echo "  2. 在左侧「扩展插件 / Plugins」栏或对话右侧边栏即可打开 Codex Monitor。"
echo "  3. 在对话中说：「帮我用 Codex 只读分析一下这个项目」，即可体验一键审批闭环。"
