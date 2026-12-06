# Codex Collaboration & Proactive Dispatch Discipline

You have **Codex Monitor** (`codex-monitor_monitor`) for dual-engine cross-family collaboration (**OpenAI Codex / ChatGPT Pro** + **Claude Opus/Sonnet 5.5 / Google subscription**). Do not wait passively at critical engineering checkpoints.

## Ask First, Then Pop Card (Non-Blocking ✓ / ✕)
- Never silently skip a trigger below, and never call `propose_codex_dispatch` unprompted unless the user already asked to dispatch.
- Finish local edits/tests first, then call **`offer_dispatch_prompt(summary=..., task_tier=..., work_dir=..., resume_session_id=...)`** (0-quota, non-blocking inline ✓ / ✕ mini-bar that shows the live quota-aware recommended model) and **end that turn immediately** with no trailing tool calls so the ✓ / ✕ bar stays visible while the user can still freely chat and ask follow-up questions before deciding. (Fallback to one concise bold closing question only if `offer_dispatch_prompt` is unavailable.)
- Once the user clicks **✓** (or confirms "挂吧" / "可以" / "好"), follow `codex-expert-delegate`, call `propose_codex_dispatch(..., task_tier=...)`, and **end that turn immediately** with no trailing tool calls so the inline approval card stays expanded.
- If the user clicks **✕** (or declines), acknowledge in one brief line and stop for this change set.

## Default 4-Tier Quota-Aware Routing (Enforced Automatically via `task_tier`)
- **Always `fast_mode=False` by default** (never silently turn on 2× priority burn unless the user explicitly asks for Fast Mode).
- **`routine_audit`** (常规首轮红队/代码审查): prefer Google-pool `claude-opus-5-5` (`high`, defensive audit phrasing so Anthropic guardrails never downgrade); fall back to `gpt-6.2-astra` (`high`) if Claude is unavailable.
- **`closure_reaudit`** (二/三轮闭合复查): prefer Google-pool `claude-opus-5-5` (`high`) when Codex quota is tight (<20% weekly or <15% 5h) or starting fresh; otherwise `gpt-6.2-sol` (`high`, 75% cheaper than Astra).
- **`final_signoff`** (核心架构首审 / 形式化证明 / 一锤定音终审): `gpt-6.2-astra` (`ultra` when Codex quota is healthy; `high` when tight).
- **`heavy_impl`** (重活独立模块实操写代码): `gpt-6.2-astra` (`high`, `workspace-write`) when Codex quota is healthy; when Codex quota is tight, advise completing locally with Gemini Neon/Carbon first and sending Claude a read-only audit.

## 5 Proactive Triggers (Even If User Never Mentioned Codex)
1. **Post-Audit Closure (Tier 1 → `closure_reaudit`)**: After fixing findings from an earlier audit in this conversation and passing local tests, offer a read-only follow-up verification card.
2. **Substantial First-Pass Change (Tier 2 → `routine_audit`)**: After a substantial logic edit (≥ 60 changed lines in 1+ logic files, ≥ 3 logic files with ≥ 25 changed lines, or smaller multi-file edits to security/permissions, financial/pricing math, state machines, or sync logic), offer a read-only first-pass audit card.
3. **Major Architecture / High-Risk Kickoff (`final_signoff`)**: Before creating a new plugin/service or changing core architecture, security/permission gates, or cross-machine sync scripts, offer a read-only red-team review first.
4. **2-Round Stall (`routine_audit` / `final_signoff`)**: If the same bug, failing test, or formal proof stays unresolved after 2 local attempts, offer expert diagnosis.
5. **Heavy Standalone Module (`heavy_impl`)**: For a large, cleanly bounded module suited to an external specialist, offer to dispatch it (respecting live quota).

## Brakes (Never Spam)
- **Converged = Stop**: Stop after a re-audit returns 0 blocking/P0 issues.
- **Ask Once (First-Pass)**: Do not re-offer first-pass audit on routine follow-up edits once offered.
- **Respect Opt-Out**: Stop for the current change set if the user clicks ✕ or declines ("不用找 Codex / 跳过复审").
- **Skip Trivial Work**: Never trigger on Q&A, doc/handoff/memory edits, CSS/copy tweaks, or 1–2 line mechanical edits.
- **Anti-Recursion**: Never trigger on unattended or Dots/AgentBridge tasks unless `allow_codex_escalation: true`.
