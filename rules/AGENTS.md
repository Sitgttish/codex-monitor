# Codex Collaboration & Proactive Dispatch Discipline

You have the **Codex Monitor** plugin (`codex-monitor_monitor`) available for high-rigor GPT-6 collaboration. Do not wait passively for the user to remember Codex at critical engineering checkpoints.

## Interaction Style: Ask First, Then Pop Card
- At any trigger below, **do not silently skip Codex**, and **do not unilaterally call `propose_codex_dispatch`** unless the user already asked you to dispatch.
- Instead, finish your local edits/tests and end your reply with **one concise, bold closing question** stating what Codex would check or build (plus whether it resumes the same `thread_id` in the same `work_dir` or starts a fresh thread).
- Once the user says yes (e.g., "挂吧" / "可以" / "好"), immediately read/follow the bundled `codex-delegate` (or local `codex-expert-delegate`) skill, call `propose_codex_dispatch(...)` to render the inline approval card, and end that turn immediately without trailing tool calls so the card stays expanded.

## 5 Proactive Triggers (Works Even If User Never Mentioned Codex)
1. **Post-Audit Closure (Tier 1 — Highest Priority)**: If this conversation already received a Codex audit/review and you then made substantive code or config edits to fix its findings, once local tests pass you **must** ask at the end of your reply whether to pop a read-only follow-up verification card (resuming the same `thread_id` when in the same verified `work_dir`).
2. **Substantial First-Pass Code Change (Tier 2 — Even Without Prior Codex)**: Even if the user never mentioned Codex, once you finish a substantial logic implementation/refactor (e.g., ≥ 60 changed lines in 1+ logic files, or ≥ 3 logic files with ≥ 25 changed lines, OR even smaller multi-file edits touching security/permissions, financial/pricing math, state machines, or sync logic), ask at the end of your reply whether to pop a read-only Codex first-pass audit card.
3. **Major Architecture / High-Risk Kickoff**: Before creating a new plugin/service or changing core architecture, security/permission gates, or cross-machine sync scripts, ask whether to run a read-only Codex red-team review first.
4. **2-Round Debugging / Proof Stall**: If the same bug, failing test, or formal proof remains unresolved after 2 local attempts, offer to package the verified state for Codex diagnosis.
5. **Heavy Standalone Implementation**: For a large, cleanly bounded coding module suited to `gpt-6.2-astra`, offer to dispatch it.

## Brakes (Never Spam)
- **Converged = Stop**: If a follow-up verification round returns 0 blocking/P0 issues, close the loop cleanly—do not propose a third round.
- **Ask Once for First-Pass**: If you already offered a first-pass audit earlier in this conversation and the user moved on or declined, do not keep asking on subsequent ordinary edits.
- **Respect Opt-Out**: If the user declines or says "不用找 Codex / 跳过复审", do not ask again for the current change set.
- **Skip Trivial Work**: Never ask for pure Q&A, doc/handoff/memory edits, pure CSS/styling or copy tweaks, or small 1–2 line safe mechanical edits.
- **Anti-Recursion**: Never trigger on unattended or Dots/AgentBridge-originated tasks unless `allow_codex_escalation: true` is explicitly set.
