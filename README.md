# Codex Monitor（Antigravity 原生插件）

- **Codex Monitor** 是一款面向 **Antigravity** 的原生插件（MCP App + Skill + Rules + Stop Hook），用于在日常开发中把 **Gemini（Antigravity）**、**OpenAI Codex CLI（GPT-6）** 以及可选的 **Google 订阅 Claude（通过本机 `agy` CLI）** 串成一条可视化、可控额度、零越权的多模型协作流水线：

- **Gemini 负责**：日常对话沟通、前置读代码与排障、撰写高密度英文技术派单、核验结果并用大白话汇报。
- **Codex 负责**：高难度推理、代码审计、复杂重构与架构第二意见。
- **Codex Monitor 负责**：可视化审批卡片、实时进度追踪、0-Token 订阅额度监控，以及架构级防越权保护。

---

## 核心特性

1. **原生双视图入口**
   - **左侧边栏全局视图（`global`）**：多项目全局总览指挥台，一眼扫清所有进行中 / 待审批 / 已完成的派单。
   - **右侧辅助栏（`aux_pane`）**：聚焦当前对话的待审批卡片与实时执行流，顶栏可一键切换 `总览 | 详情`。
2. **人话任务摘要 + 折叠技术指令**
   - 审批卡片顶部置顶展示 2–3 句中文「人话摘要」，不用硬啃长段英文技术 Prompt；完整技术指令收进可展开抽屉，随时核对。
3. **双引擎审批卡一键微调（Codex + 可选 Claude via `agy`）**
   - 支持在统一审批卡与监控台中派单给 **OpenAI Codex（ChatGPT Pro）** 或 **Google 订阅 Claude（Opus 5.5 / Sonnet 5.5，通过本机 `agy` CLI 无头调用）**；未安装 `agy` 时自动优雅降级，Codex 功能 100% 正常可用。
   - Codex 卡片支持切换模型、推理强度（`low`–`ultra`）、沙箱权限（`read-only` / `workspace-write`）与 `⚡ Fast Mode`；Claude 卡片自动锁定 `low / medium / high`、隐藏不适用的 Fast Mode、使用 NDJSON `stdin` 传参，并通过 `--settings` 硬拦截命令/外网/MCP（`read-only` 额外禁写）。
4. **0-Token 双订阅额度 + 分账 Token / 缓存统计**
   - 双层 0-Token 额度引擎：Codex 优先毫秒级读取本地 rollout 尾部 `rate_limits` 元数据并支持 `codex app-server` 实时校准；Claude 通过 `agy usage --json` 按需校准并本地缓存，两套订阅的 Token、缓存命中率与剩余次数粗估完全分账、互不串台。
5. **5 类主动提派单节点 + 双档 Stop Hook 防遗漏守卫（先问后弹卡）**
   - 内置常驻插件规则（`rules/AGENTS.md`）与协作 Skill（`skills/codex-delegate/SKILL.md`），即便对话中未主动提及 Codex，Antigravity 也会在 5 类关键工程节点结束时用**一句话主动询问**（经用户确认后才弹出审批卡，绝不私自扣额度）：
     1. **审计改完后闭合复审（档位 1）**：照 Codex 意见改完代码并跑绿测试后，询问是否复用同目录 `thread_id` 做二轮只读复审；
     2. **首轮大改动代码审计（档位 2）**：完成较大逻辑改动（累计 ≥ 60 行、≥ 3 个逻辑文件且 ≥ 25 行，或跨文件涉及安全权限/核心公式/状态机/同步逻辑）后，询问是否做首轮只读审计；
     3. **大架构 / 高风险开工前**：新建插件/服务或调整核心架构、安全边界前，提议先做只读红队评审；
     4. **连修 2 轮卡壳**：同一 Bug、单测失败或形式化证明连续两轮未解，提议打包现场交给 Codex 会诊；
     5. **大块独立实现**：边界清晰、代码量大的独立模块，提议委托 Codex 实现。
   - 配套零依赖 Stop Hook（`hooks.json` + `bin/reaudit_stop_hook.py`）对档位 1 / 档位 2 提供硬兜底防遗漏，并内置防打扰刹车（复审 0 阻塞即收官、首轮大改动每对话最多问一次、用户说跳过即停、纯问答/文档/纯 CSS 样式与机械小改不触发）。
6. **架构级安全与隐私隔离**
   - **防模型越权**：模型仅可见 4 个只读/提单工具（`open_codex_monitor`、`propose_codex_dispatch`、`get_codex_dispatch_result`、`list_codex_dispatches`）；全部 10 个审批、取消、偏好设置工具锁死 `visibility: ["app"]`，对模型完全不可见。
   - **严格沙箱白名单**：仅允许 `read-only` 与 `workspace-write`，拒绝 `danger-full-access`。
   - **隔离个人对话**：仅索引 `~/.codex/gemini-bridge-logs/` 下的 Gemini 派单记录，不会展示你的个人 Codex 聊天记录。
   - **零外链单文件前端**：前端已预编译为单个零外链文件 `ui/app.html`（~510 KB），使用期无需安装 Node.js。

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

安装前请确认本机满足以下 3 项（**不需要 Node.js**）：

1. **已安装 Antigravity**。
2. **已安装并登录 OpenAI Codex CLI**：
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

---

## 快速安装

### 🤖 方式一：复制一段 Prompt 让 Antigravity 一键自动安装（最推荐）

直接把下面这段话原封不动粘贴到 **Antigravity** 对话框里发送即可，Agent 会自动完成拉取、建虚拟环境、装依赖、检查 Codex CLI 和验证插件：

```text
请帮我安装 Antigravity 原生插件 Codex Monitor（仓库：https://github.com/Sitgttish/codex-monitor）：

1. 先检查当前系统是否为 macOS / Linux（若是原生 Windows，请直接告诉我目前需要 WSL2 并停止，不要强行安装）。
2. 检查 ~/.gemini/config/plugins/codex-monitor：
   - 若不存在，克隆 https://github.com/Sitgttish/codex-monitor.git 到 ~/.gemini/config/plugins/codex-monitor；
   - 若已是该仓库，则先 git pull 更新到最新。
3. 在 ~/.gemini/config/plugins/codex-monitor 下执行 ./setup.sh，自动创建隔离的 Python 3.10+ .venv 并安装 mcp 与 psutil（不要污染系统全局 Python；如缺少 Python 3.10+，请协助安装或提示我最简安装命令）。
4. 重要：不要手动修改 ~/.gemini/config/config.json 或全局 mcp_config.json——Antigravity 会自动发现 ~/.gemini/config/plugins/codex-monitor/ 下的插件与内置 Skill。
5. 检查本机是否已安装 codex CLI 以及是否存在 ~/.codex/auth.json（未安装或未登录时提示我执行 npm i -g @openai/codex 与 codex login，不要私自发起 Codex 调用）。
6. 安装完成后验证插件已生效（如果是更新旧版，提醒我在 MCP Servers 中刷新 codex-monitor_monitor），给我一个 [Codex Monitor](customization://codex-monitor) 管理入口链接并简短汇报结果。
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
- **顶部额度条显示不可用**
  - 先确保已用 `codex login` 登录 ChatGPT 订阅账号并至少执行过一次任务，或在面板点击「刷新额度」触发 `codex app-server` 实时校准。
- **更新代码后界面还是旧版**
  - 正在运行的 MCP Server 进程不会自动替换旧代码，请在 Antigravity 的 **MCP Servers** 页面重启 `codex-monitor_monitor`。

---

## 开发与测试

```bash
# 运行完整自动化测试（需要 .venv 和 Node.js）
./setup.sh --local
.venv/bin/python3 -m unittest discover -s tests -v

# 修改前端 ui-src/ 后重新编译单文件 ui/app.html（需要 Node.js 20+）
cd ui-src
npm ci
npm run build
```

---

## 许可证

本项目采用 [MIT License](LICENSE) 开源。
