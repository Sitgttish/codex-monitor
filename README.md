# Codex Monitor（Antigravity 原生插件）

- **Codex Monitor（v2.5.0）** 是一款面向 **Antigravity** 的原生插件（MCP App + Skill + Rules + Stop Hook），用于在日常开发中把 **Gemini（Antigravity 主对话）**、**OpenAI Codex CLI（GPT-6）**、**官方 Claude Code CLI（Fable / Opus / Sonnet）**、以及可选的 **Google 订阅 Claude / Gemini（通过本机 `agy` CLI，Phase 1 Gemini 严锁只读）** 串成一条可视化、可控额度、跨家族防自审、零越权的四引擎多模型协作流水线：

- **主对话 Gemini 负责**：日常对话沟通、前置读代码与排障、撰写高密度技术派单、核验结果并用大白话汇报。
- **外部与隔离专家后端负责**：高难度推理、跨家族只读代码审计、深度只读诊断（`carbon_deep_dive`）、复杂重构与架构第二意见。
- **Codex Monitor 负责**：非阻塞 ✓ / ✕ 派单建议条、可视化审批卡片、实时进度追踪、四引擎 0-Token 订阅额度监控（含动态周底线与运行中急停保护），以及架构级防越权与防自审保护。

---

## 核心特性

1. **原生双视图入口**
   - **左侧边栏全局视图（`global`）**：多项目全局总览指挥台，一眼扫清所有进行中 / 待审批 / 已完成的派单。
   - **右侧辅助栏（`aux_pane`）**：聚焦当前对话的待审批卡片与实时执行流，顶栏可一键切换 `总览 | 详情`。
2. **人话任务摘要 + 折叠技术指令**
   - 审批卡片顶部置顶展示 2–3 句中文「人话摘要」，不用硬啃长段英文技术 Prompt；完整技术指令收进可展开抽屉，随时核对。
3. **四引擎 × 七档智能路由与一键微调（Codex + Official Claude CLI + Google Claude / Gemini）**
   - 支持在统一审批卡与监控台中调度 4 大引擎，未安装可选 CLI 时自动优雅降级：
     - **OpenAI Codex（`codex`，ChatGPT Pro）**：`gpt-6.2-astra` / `gpt-6.2-sol`，支持 `low`–`ultra`、沙箱（`read-only` / `workspace-write`）与可选 `⚡ Fast Mode`；
     - **官方 Claude Code CLI（`claude_cli`，Claude Pro/Max）**：`claude-fable-5-2` / `claude-opus-5-5` / `claude-sonnet-5-5`，启用 OS 级沙箱只读/可写隔离并剥离外部 API Key 防误计费；
     - **Google 订阅 Claude（`claude_agy`，via `agy`）**：`claude-opus-5-5` / `claude-sonnet-5-5` 兜底池，独立 429 熔断；
     - **Google 订阅 Gemini（`gemini_agy`，via `agy`，Phase 1 严锁 `read-only`）**：`gemini-4-carbon` / `gemini-4-hydrogen` / `gemini-4-neon`，消耗富余 Google `Gemini Models` 池承接深度只读诊断与符合跨家族原则的外部代码审查；内置动态时间滑坡周底线（`10% + 25% × 距重置剩余比例`）、5h ≥ 25% 准入、独立线程运行中 5h < 15% 急停熔断与单并发上限，保护主对话 Neon 不受影响。
   - **跨家族防自审与人工复核兜底**：审查档自动记录 `authored_by` 家族集合（漏传时保守默认含 `gemini`），审批切引擎时二次拦截同族自审；无可用独立异族引擎时直接渲染无确认按钮的提示条并拒绝建卡。
4. **0-Token 四路订阅额度 + 分账 Token / 缓存统计**
   - 四套额度完全独立监控与缓存：Codex 毫秒级读本地 rollout 元数据并支持 `codex app-server` 校准；官方 Claude CLI 被动解析事件窗 + `claude auth status` 校准；`agy usage --json` 单次调用同时更新 `Gemini Models` 与 `Claude and GPT models` 双池并保持 429 熔断完全隔离。
5. **非阻塞 ✓ / ✕ 派单建议条 + 双档 Stop Hook 防遗漏守卫（先问后弹卡）**
   - 内置常驻插件规则（`rules/AGENTS.md`）与协作 Skill（`skills/codex-delegate/SKILL.md`），支持 `offer_dispatch_prompt` 零扣费非阻塞确认条；即便对话中未主动提及外部引擎，Antigravity 也会在关键工程节点结束时主动询问（确认后才弹出审批卡，绝不私自扣额度）：
     1. **审计改完后闭合复审（`closure_reaudit`）**：照审计意见改完代码并跑绿测试后，询问是否复用同目录 `thread_id` 做二轮只读复审；
     2. **首轮大改动代码审计（`routine_audit`）**：完成较大逻辑改动（累计 ≥ 60 行、≥ 3 个逻辑文件且 ≥ 25 行，或跨文件涉及安全权限/核心公式/状态机/同步逻辑）后，询问是否做首轮只读审计；
     3. **高风险开工前评审 / 深度只读诊断（`critical_review` / `carbon_deep_dive`）**：重大架构/安全边界调整前先审，或连修 2 轮卡壳 / 广度跨多文件排障时隔离会诊；
     4. **大块独立实现 / 跨文件重构（`heavy_impl` / `fullstack_refactor`）**：边界清晰、代码量大的独立模块委托外部专家实现。
   - 配套零依赖 Stop Hook（`hooks.json` + `bin/reaudit_stop_hook.py`）对档位 1 / 档位 2 提供硬兜底防遗漏，并内置防打扰刹车（复审 0 阻塞即收官、首轮大改动每对话最多问一次、用户说跳过即停、纯问答/文档/纯 CSS 样式与机械小改不触发）。
6. **架构级安全与隐私隔离**
   - **防模型越权**：模型仅可见只读查询与提单工具（`open_codex_monitor`、`recommend_dispatch_route`、`offer_dispatch_prompt`、`propose_codex_dispatch`、`get_codex_dispatch_result`、`list_codex_dispatches`）；全部审批、取消、偏好设置与升级工具锁死 `visibility: ["app"]`，对模型完全不可见。
   - **严格沙箱白名单**：仅允许 `read-only` 与 `workspace-write`，拒绝 `danger-full-access`；内置实时事件流违规工具熔断器与子会话 `CODEX_MONITOR_CHILD=1` 防递归刹车。
   - **隔离个人对话**：仅索引 `~/.codex/gemini-bridge-logs/` 下的派单记录，不会展示个人聊天记录。
   - **零外链单文件前端**：前端已预编译为单个零外链文件 `ui/app.html`（~539 KB），使用期无需安装 Node.js。

---

## 适用范围

| 环境 | 支持状态 | 说明 |
| :--- | :---: | :--- |
| **Antigravity（桌面端 / IDE）** | ✅ 支持 | 需支持原生 Plugins（`~/.gemini/config/plugins/`）与 MCP Apps |
| **macOS** | ✅ 原生支持 | 主力实测平台，自动发现 `codex` CLI 及 `ChatGPT.app` / `Codex.app` 内置二进制 |
| **Linux** | ✅ 基本支持 | 需具备 `bash`、Python 3.10+ 和 `codex` CLI |
| **Windows** | ⚠️ 暂需 WSL2 | 后端目前依赖 POSIX 文件锁与进程组（`fcntl` / `killpg` / `bash`），暂不支持 Windows 原生环境 |

---

## 前置条件

安装前请确认本机满足以下条件（**使用期不需要 Node.js**）：

1. **已安装 Antigravity**。
2. **已安装并登录 OpenAI Codex CLI**（核心引擎）：
   ```bash
   # 安装 Codex CLI（任选一种：npm / Homebrew / macOS Codex.app 或 ChatGPT.app）
   npm i -g @openai/codex

   # 登录 ChatGPT 订阅账号（凭据保存在 ~/.codex/auth.json）
   codex login
   ```
   > 说明：使用纯 OpenAI API Key 也可正常派单执行，但顶栏的「5h / 7d 订阅剩余额度」进度条可能显示不可用；`⚡ Fast Mode` 取决于账号与模型权限。
3. **Python 3.10 及以上版本**（仅 MCP 服务端本体需要，用于创建插件独立的 `.venv` 虚拟环境，不会污染全局 Python）：
   - 官方 `mcp>=1.26.0` SDK 硬性要求 Python 3.10+，推荐用 Homebrew 安装 `brew install python@3.12`（或 `uv` / `miniconda`），`setup.sh` 会自动建好 `.venv`。
   - **关于 macOS 系统自带的 Python 3.9**：后台等待脚本 `bin/wait_dispatch.py` 与 Stop Hook `bin/reaudit_stop_hook.py`（及其依赖的后端核心模块）均已专门**向下兼容 Python 3.9**，无需修改系统自带 `/usr/bin/python3` 即可在终端/沙箱直接运行。
4. **（强烈推荐）安装并登录 Antigravity 官方 CLI `agy`**：
   - 无需购买任何额外订阅，直接复用你当前的 Antigravity（Google）账号，即可在插件中免费解锁 **Google 订阅 Gemini（Carbon / Hydrogen / Neon，深度只读诊断与跨族审查）** 与 **Google 订阅 Claude（Opus / Sonnet 5.5）**，并开启自动省额路由，替 Codex 分担消耗：
   ```bash
   # macOS / Linux 官方一键安装 agy CLI
   curl -fsSL https://antigravity.google/cli/install.sh | bash

   # 首次运行完成 Google 账号浏览器授权（登录成功后退出即可，或执行 agy usage 查看双池剩余额度）
   agy
   ```
   > **优雅降级说明**：若暂不安装 `agy`，或本机未安装可选的官方 Anthropic Claude Code CLI（`claude`），插件会自动隐藏未就绪的引擎并 100% 回退至纯 Codex 模式，绝不会报错。

---

## 快速安装

### 🤖 方式一：复制一段 Prompt 让 Antigravity 一键自动安装（最推荐）

直接把下面这段话原封不动粘贴到 **Antigravity** 对话框里发送即可，Agent 会自动完成拉取、建虚拟环境、装依赖、检查 Codex CLI、并主动协助配置 `agy` CLI 多引擎联动：

```text
请帮我安装 Antigravity 原生插件 Codex Monitor（仓库：https://github.com/Sitgttish/codex-monitor）：

1. 先检查当前系统是否为 macOS / Linux（若是原生 Windows，请直接告诉我目前需要 WSL2 并停止，不要强行安装）。
2. 检查 ~/.gemini/config/plugins/codex-monitor：
   - 若不存在，克隆 https://github.com/Sitgttish/codex-monitor.git 到 ~/.gemini/config/plugins/codex-monitor；
   - 若已是该仓库，则先 git pull 更新到最新。
3. 在 ~/.gemini/config/plugins/codex-monitor 下执行 ./setup.sh，自动创建隔离的 Python 3.10+ .venv 并安装 mcp 与 psutil（不要污染系统全局 Python；如缺少 Python 3.10+，请协助安装或提示我最简安装命令）。
4. 重要：不要手动修改 ~/.gemini/config/config.json 或全局 mcp_config.json——Antigravity 会自动发现 ~/.gemini/config/plugins/codex-monitor/ 下的插件与内置 Skill。
5. 检查并协助安装 / 登录 OpenAI Codex CLI（核心引擎）：
   - 检查本机是否已安装 codex CLI（若未安装，询问我后可帮我执行 `npm i -g @openai/codex`）；
   - 执行 `codex login status`（或检查 `~/.codex/auth.json`）确认登录状态：若尚未登录，经我同意后请直接在沙箱外运行 `codex login` 自动帮我拉起浏览器完成 ChatGPT 网页登录（切勿私自发起付费 Codex 对话调用）。
6. 主动检查并协助安装 / 登录 Antigravity 官方 CLI（agy）：
   - 检查本机是否已安装 agy（检查 PATH 与 `~/.local/bin/agy`）；
   - 若尚未安装 agy：请主动向我推荐并询问是否现在帮我执行官方安装脚本 `curl -fsSL https://antigravity.google/cli/install.sh | bash`（向我说明装好后可零额外成本复用当前 Antigravity Google 账号，解锁 Gemini 4 Carbon 深度诊断 + Google 订阅 Claude 跨家族互审与自动省额路由；经我同意后直接安装）；
   - 安装就绪后，执行一次 0-Token 的 `~/.local/bin/agy usage`（或 `agy usage`，切勿带 `-p` 发起对话）检测登录状态：
     * 若提示未登录（`Please sign in`）：注意 `agy` 首次登录是交互式 TUI 菜单（需真实 TTY 按回车选 `1. Google OAuth`），**切勿在无 TTY 的后台命令工具里直接裸跑 `agy` 以免卡死**；在 macOS 上请经我同意后执行 `osascript -e 'tell application "Terminal" to activate' -e 'tell application "Terminal" to do script "~/.local/bin/agy"'` 自动帮我弹出系统终端窗口拉起登录（Linux 则提示我在内置终端面板运行 `agy`），告诉我只需按一下回车并在浏览器点击 Google 授权，等我回复「登好了」后再跑一次 `agy usage` 验证额度就绪。
   - 顺带静默检查可选的官方 Claude Code CLI（`claude`）是否存在，有则在汇报中说明已就绪，没有无需催装。
7. 安装完成后验证插件已生效（如果是更新旧版，提醒我在 MCP Servers 中刷新 codex-monitor_monitor），给我一个 [Codex Monitor](customization://codex-monitor) 管理入口链接并简短汇报各引擎就绪状态。
```

---

### 方式二：终端命令行安装（手动克隆到插件目录）

```bash
git clone https://github.com/Sitgttish/codex-monitor.git ~/.gemini/config/plugins/codex-monitor
cd ~/.gemini/config/plugins/codex-monitor
./setup.sh
```

`setup.sh` 会自动完成：
- 查找本机 Python 3.10+（优先使用 `uv`，否则使用标准 `venv`）；
- 在插件目录内创建隔离的 `.venv` 并安装 `mcp` 与 `psutil`；
- 检查 `codex` CLI 及登录状态。

安装完成后 **无需重启 Antigravity**，插件会自动加载生效：
- 左侧边栏「插件 / Extensions」中会出现 **Codex Monitor**；
- 内置的 `codex-delegate` Skill、主动提派单规则（`rules/AGENTS.md`）与双档防遗漏守卫（`hooks.json`）会在下一轮对话自动生效。

### 方式三：先克隆到任意目录再安装

```bash
git clone https://github.com/Sitgttish/codex-monitor.git
cd codex-monitor
./setup.sh
```

脚本检测到当前不在 `~/.gemini/config/plugins/` 下时，会自动把插件文件安装到 `~/.gemini/config/plugins/codex-monitor` 并初始化 `.venv`（如仅想在当前仓库目录本地开发测试，可运行 `./setup.sh --local`）。

### 如何更新到最新版本

如果使用方式一或方式二安装，后续更新只需两步（或直接把上面的 Prompt 再发给 Antigravity 一次）：

```bash
cd ~/.gemini/config/plugins/codex-monitor
git pull && ./setup.sh
```

然后在 Antigravity 的 **MCP Servers** 设置中刷新 `codex-monitor_monitor` 服务即可生效。

---

## 使用方式

1. **发起一次 Codex 协作**：在 Antigravity 对话里直接说，例如：
   - *「帮我让 Codex 只读审计一下这个模块有没有并发漏洞」*
   - *「把这个复杂问题整理好发给 Codex 给个第二意见」*
2. **在聊天流中一键审批**：Antigravity 会先做好前置排查，调用 `propose_codex_dispatch` 直接在聊天正文中渲染**内联审批卡片**（无需切去右侧栏；右侧栏与左侧全局监控台也会实时同步）。
3. **核对并点击「同意并派发给 Codex」**：可按需切换模型、推理强度、沙箱或 `⚡ Fast Mode`，确认后点击同意。
4. **自动等待与大白话汇报**：Codex 在后台执行期间，你可以在内联卡片或右侧完整监控台实时看到执行步骤与命令；完成后 Antigravity 会自动拉取结果、本地核验并用大白话向你汇报。

---

## 目录结构

```text
codex-monitor/
├── plugin.json                # Antigravity 插件清单
├── mcp_config.json            # MCP Server 启动配置（使用 ${PLUGIN_ROOT} / ${PLUGIN_DATA}）
├── hooks.json                 # Stop Hook 清单（双档防遗漏审计/复审守卫）
├── requirements.txt           # Python 依赖（mcp, psutil）
├── setup.sh                   # 一键安装与 .venv 初始化脚本
├── assets/logo.svg            # 插件矢量图标
├── bin/
│   ├── codex-monitor-server   # MCP Server 启动器（优先使用插件自带 .venv）
│   ├── reaudit_stop_hook.py   # 双档主动审计/复审 Stop Hook（纯标准库，兼容 Python 3.9+）
│   └── wait_dispatch.py       # 后台等待脚本（审批阶段不误超时，兼容 macOS 系统 Python 3.9）
├── rules/
│   └── AGENTS.md              # 内置常驻协作规则（5 类主动提派单节点 + 防打扰刹车）
├── server/                    # FastMCP 后端（事件解析、进程管理、文件锁、0-Token 额度引擎）
├── ui/app.html                # 预编译好的零外链单文件前端（开箱即用）
├── ui-src/                    # TypeScript 前端源码（修改界面时才需要 Node.js）
├── skills/codex-delegate/     # 内置通用协作 Skill（教 Antigravity 走审批与汇报闭环）
└── tests/                     # Python + Node 自动化测试套件
```

---

## 常见问题排查

- **提示 `Python 3.10+ with the 'mcp' package was not found`**
  - 请进入插件目录重新执行 `./setup.sh`，确认 `.venv/bin/python3` 已生成。
  - 若本机同时装有多个 Python，可手动指定：`CODEX_MONITOR_PYTHON=/opt/homebrew/bin/python3.12 ./setup.sh`。
- **提示 `Codex CLI executable unavailable`**
  - 确认终端里能直接运行 `codex --version`。如果安装在非标准路径，可设置环境变量 `CODEX_MONITOR_CODEX_BIN=/path/to/codex`。
- **提示 `Antigravity CLI (agy) executable unavailable` 或未显示 Google 订阅 Gemini / Claude 额度**
  - 运行官方一键脚本安装：`curl -fsSL https://antigravity.google/cli/install.sh | bash`（默认装在 `~/.local/bin/agy`），随后在终端运行一次 `agy` 完成 Google 账号登录，并在面板点击「刷新 Gemini / 刷新 Claude」校准；非标准路径可设 `CODEX_MONITOR_AGY_BIN=/path/to/agy`。
- **顶部额度条显示不可用**
  - 先确保已用 `codex login` 登录 ChatGPT 订阅账号并至少执行过一次任务，或在面板点击「刷新额度」触发 `codex app-server` 实时校准。
- **更新代码后界面还是旧版**
  - 正在运行的 MCP Server 进程不会自动替换旧代码，请在 Antigravity 的 **MCP Servers** 页面重启 `codex-monitor_monitor`。

---

## 开发与测试

```bash
# 运行完整自动化测试（需要 .venv 和 Node.js）
./setup.sh --local
.venv/bin/python3 -m unittest tests/test_codex_monitor.py -v

# 修改前端 ui-src/ 后重新编译单文件 ui/app.html（需要 Node.js 20+）
cd ui-src
npm ci
npm run build
```

---

## 许可证

本项目采用 [MIT License](LICENSE) 开源。
