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
  [[ -f "${dir}/plugin.json" ]] && grep -Eq '"name"[[:space:]]*:[[:space:]]*"codex-monitor"' "${dir}/plugin.json"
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
if [[ "$LOCAL_ONLY" == true ]]; then
  INSTALL_DIR="$SCRIPT_DIR"
elif [[ -n "$TARGET_DIR" ]]; then
  INSTALL_DIR="$(canonical_path "$TARGET_DIR")"
elif [[ "$SCRIPT_DIR" == "${HOME}/.gemini/config/plugins/"* ]]; then
  INSTALL_DIR="$SCRIPT_DIR"
else
  INSTALL_DIR="$(canonical_path "$DEFAULT_TARGET")"
fi

OWNED_ITEMS=(plugin.json mcp_config.json requirements.txt setup.sh README.md LICENSE assets bin server ui skills)

# 如需复制到目标目录，仅同步插件自有文件，严禁对未知非空目录执行整目录 --delete
if [[ "$INSTALL_DIR" != "$SCRIPT_DIR" ]]; then
  if [[ -e "$INSTALL_DIR" && ! -d "$INSTALL_DIR" ]]; then
    echo "错误：目标路径不是目录：${INSTALL_DIR}" >&2
    exit 1
  fi
  if [[ -d "$INSTALL_DIR" && -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]] && ! is_codex_monitor_dir "$INSTALL_DIR"; then
    echo "错误：目标目录非空且未识别为 codex-monitor 插件目录，已拒绝写入以防误删无关文件：${INSTALL_DIR}" >&2
    echo "请指定空目录或已有的 codex-monitor 插件目录。" >&2
    exit 1
  fi
  echo "==> 正在安装插件文件到: ${INSTALL_DIR}"
  mkdir -p "$INSTALL_DIR"
  for item in "${OWNED_ITEMS[@]}"; do
    if [[ -d "${SCRIPT_DIR}/${item}" ]]; then
      mkdir -p "${INSTALL_DIR}/${item}"
      if command -v rsync >/dev/null 2>&1; then
        rsync -a --delete \
          --exclude '__pycache__/' \
          --exclude '.DS_Store' \
          "${SCRIPT_DIR}/${item}/" "${INSTALL_DIR}/${item}/"
      else
        rm -rf "${INSTALL_DIR:?}/${item}"
        cp -R "${SCRIPT_DIR}/${item}" "${INSTALL_DIR}/${item}"
        find "${INSTALL_DIR}/${item}" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
      fi
    elif [[ -f "${SCRIPT_DIR}/${item}" ]]; then
      cp "${SCRIPT_DIR}/${item}" "${INSTALL_DIR}/${item}"
    fi
  done
else
  echo "==> 原地初始化插件目录: ${INSTALL_DIR}"
fi

chmod +x "${INSTALL_DIR}/bin/codex-monitor-server" "${INSTALL_DIR}/bin/wait_dispatch.py"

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

echo ""
echo "下一步："
echo "  1. 打开 Antigravity（无需重启，插件会自动加载；若之前装过旧版，请在 MCP Servers 中刷新 codex-monitor_monitor）。"
echo "  2. 在左侧「扩展插件 / Plugins」栏或对话右侧边栏即可打开 Codex Monitor。"
echo "  3. 在对话中说：「帮我用 Codex 只读分析一下这个项目」，即可体验一键审批闭环。"
