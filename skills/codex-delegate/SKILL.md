---
name: codex-delegate
description: >-
  将高难度推理、代码深度审计、复杂调试、架构第二意见与审计修改后的闭合复审通过 Codex Monitor
  插件委托给本地 OpenAI Codex CLI，经用户可视化一键审批后执行，并由 Antigravity 核验结果、
  用清晰易懂的大白话向用户汇报。不仅在用户点名找 Codex / GPT 时启用，也会在关键工程节点
  （尤其是照 Codex 审计意见改完代码并跑绿测试后）主动询问是否挂单复审。
---

# Codex 专家协作工作流（Antigravity × Codex Monitor）

本 Skill 定义了 **Antigravity（项目经理 / 核验 / 大白话翻译）+ OpenAI Codex（按需调用的深度专家后端）** 的两层协作流程，并与 **Codex Monitor** 可视化审批监控面板配合使用。

## 核心规则（严格遵守）

### 0. 主动派单检查点与「审计—修改—复审」闭环（先问后弹卡）
- **交互偏好（先问一句，同意后再弹审批卡）**：
  - 在下方高价值节点，**不要默默跳过 Codex**，也不要在用户未要求时擅自弹出审批卡；
  - 应在本地改完代码并跑绿测试后，在回复末尾用**醒目的一句话**主动询问是否挂单（注明拟复用同目录原 `thread_id` 或新开线程），等用户回复「挂吧 / 可以 / 好」后立即调用 `propose_codex_dispatch` 弹出内联审批卡并直接结束该轮。
- **5 类主动触发节点（即使首轮未提 Codex 也生效）**：
  1. **首轮审计改完后（档位 1 · 最高优先）**：若本对话读过 Codex 审计/评审结论并据此做了实质代码或配置修改，本地测试跑绿后必须在结尾主动询问是否挂一张只读复审卡做闭合核验；
  2. **首轮大改动完工后（档位 2 · 未提过 Codex 也触发）**：即便用户从头到尾未提 Codex，只要本回合完成了较大逻辑改动（单文件/多文件累计 ≥ 60 行，或 ≥ 3 个逻辑代码文件且 ≥ 25 行，或较小但涉及安全权限/核心公式/状态机/同步逻辑的跨文件联动），测试跑绿后在结尾主动询问是否挂一张只读单做首轮代码审计；
  3. **大改动 / 高风险开工前**：准备新建插件/服务或修改核心架构、安全边界、权限逻辑前，主动提议先让 Codex 做只读红队评审；
  4. **连续两轮卡壳**：同一个 Bug、单测失败或形式化证明连修 2 轮仍未解决，主动提议打包现场交给 Codex 会诊；
  5. **大块独立实现**：边界清晰、代码量大的模块，主动提议交由 Codex 实现。
- **防打扰刹车**：二轮复审返回 0 个阻塞/P0 项即闭合收官（不再提议第三轮）；首轮大改动在整场对话里若已问过一次且用户未接茬，后续普通改动不再反复追问；用户明确说「不用找 Codex / 跳过复审」即停止；纯问答、文档/纯 CSS 样式/文案微调或少量机械小改不触发。

### 1. 额度闸门：严禁未经批准私自触发 Codex
- **永远不要**在未获得用户明确放行的情况下直接执行 `codex` 命令。
- 当用户要求咨询 Codex 或委托子任务时，走 **Codex Monitor 可视化审批闭环**：
  1. **先做好前期调研**：在自己这边先把相关文件读完、本地测试跑完、问题边界理清，再提炼高密度简报（避免把大段探索交给 Codex 浪费订阅额度）。
  2. **发起待审批派单**：调用 `propose_codex_dispatch(...)`，传入：
     - `objective`：简短任务标题
     - `human_summary`：**必填**，用 2–3 句大白话写清楚这次派单请 Codex 做什么、为什么做、预期交付什么（会在 Codex Monitor 总览和审批卡片顶部醒目展示）
     - `source_conversation`：简短对话标签，方便在全局总览里区分不同对话的进度
     - `prompt`：完整、高密度的技术指令（见规则 2）
     - `work_dir`：目标项目根目录的绝对路径
     - `provider`（可选，支持 `"auto"` 配合 `task_tier` 自动选型，或显式指定）：
       - `"codex"`：本机 OpenAI Codex（ChatGPT Pro，`gpt-6.2-astra` / `gpt-6.2-sol`，`effort: low..ultra`，默认 `fast_mode: false`）
       - `"claude_cli"`：本机官方 Claude Code CLI（Claude Pro/Max，`claude-fable-5-2` / `claude-opus-5-5` / `claude-sonnet-5-5`，`fast_mode: false`，**发往 Claude 的技术 `prompt` 须纯英文**）
       - `"claude_agy"`：Google 订阅 Claude 兜底池（通过本机 `agy` CLI，`claude-opus-5-5` / `claude-sonnet-5-5`，`effort: low..high`，`fast_mode: false`，技术 `prompt` 须纯英文）
       - `"gemini_agy"`：Google 订阅 Gemini（通过本机 `agy` CLI，`gemini-4-carbon` / `gemini-4-hydrogen` / `gemini-4-neon`，**Phase 1 严锁 `read-only`**、`fast_mode: false`，用于 `carbon_deep_dive` 深度只读诊断或非 Gemini 代码的跨家族审查）
     - `task_tier` / `authored_by`（推荐传入）：
       - 支持 7 档路由：`carbon_deep_dive`、`routine_audit`、`closure_reaudit`、`critical_review`（兼容 `db_security_schema` / `final_signoff`）、`fullstack_refactor`、`frontend_visual_debug`、`heavy_impl`
       - 审查档务必传入 `authored_by`（`gemini` / `codex` / `claude` 或逗号集合），系统强制跨家族防自审；先用 `offer_dispatch_prompt` 渲染非阻塞 ✓ / ✕ 条，用户确认后再调用 `propose_codex_dispatch`
     - `model` / `effort` / `sandbox` / `fast_mode`：
       - `sandbox` **默认必须为 `read-only`**；仅当用户明确要求让 Codex 直接修改代码时才选用 `workspace-write`，严禁使用 `danger-full-access`
       - `effort` 常规用 `high`，极复杂推导/审计可选 `xhigh` / `max`
       - `fast_mode` 默认 `false`；用户明确要求提速时设为 `true`（用户也可在审批卡片上直接切换）
     - 可选：`context_summary`、`context_files`、`resume_session_id`（需追问同一 Codex 会话且**已核验原工作目录完全一致**时传入；`codex exec resume` 锁定原目录沙箱，切换目录或无法核验原目录时请省略 `resume_session_id` 改开新线程）
     > `propose_codex_dispatch` 只会落盘生成待审批卡片，并在**聊天正文中直接渲染内联审批卡**，**绝对不会**启动 Codex。
  3. **让内联审批卡保持展开（不要在同一轮紧跟多余工具调用）**：
     - 调完 `propose_codex_dispatch` 后**直接结束本轮回复等待用户操作**，不要在同一轮顺手再调 `open_codex_monitor` 或 `run_command`，以免 Antigravity 把多步工具调用折叠导致内联审批卡被收起。
  4. **收到批准通知后启动后台等待并拉取完整结果**：
     - 用户点击「同意并派发给 Codex」后，面板会自动通知本对话；立即将等待脚本作为后台任务启动（兼容 macOS 系统自带 Python 3.9，待审批阶段默认不计入执行超时）：
       ```bash
       python3 ~/.gemini/config/plugins/codex-monitor/bin/wait_dispatch.py <dispatch_id>
       ```
       （如果插件安装在当前工作区的 `.agents/plugins/codex-monitor/`，请改用对应路径；切勿重复启动第二个等待脚本；若退出码为 `124` 表示超时而非终态，需检查任务状态。）
     - 脚本以退出码 `0` 结束后，立即调用 `get_codex_dispatch_result(dispatch_id)` 读取结果、Token 用量和产物路径；若 `final_reply_truncated` 为 `true`，务必再读取完整的 `output_file` 原文，防止漏掉 40 KiB 之后的结论。

### 2. 一次讲透的高密度简报（保护订阅额度）
写给 Codex 的 `prompt` 应简洁精准、一步到位，包含：
1. 明确的问题陈述与目标；
2. 已核实的事实、精确文件路径/代码片段、报错日志或复现步骤；
3. 硬约束与已经尝试过但无效的方案；
4. 明确要求 Codex：*聚焦最高技术准确度、严谨度与完整度，省去客套寒暄，由主助手负责向用户转述。*

### 3. 先核验，再用大白话汇报
拿到 `get_codex_dispatch_result` 的结果后：
- 如果 Codex 给出了代码修改建议、命令或断言，**先在本地核验或交叉检查**（无法当场验证的要明确标出）。
- 使用与用户一致的语言，按以下结构清晰呈现：
  1. **一句话结论**
  2. **大白话解释**（把晦涩技术细节讲人话）
  3. **注意点与潜在风险**
  4. **下一步建议**
  5. **原始档案链接**：附上可点击的 `output_file` 链接与 `thread_id`，方便随时查阅原文或继续追问（`resume_session_id`）。
