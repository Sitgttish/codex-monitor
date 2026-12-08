# Multi-Engine Collaboration & Proactive 4-Engine Dispatch Discipline

> If Codex Monitor MCP tools are unavailable (you are a dispatched child session or `CODEX_MONITOR_CHILD=1`), ignore this file completely.

You have **Codex Monitor** (`codex-monitor_monitor`) for 4-engine cross-family collaboration:
- **OpenAI Codex (`codex`)**: ChatGPT Pro (`gpt-6.2-astra`, `gpt-6.2-sol`)
- **Official Claude Code CLI (`claude_cli`)**: Claude Pro/Max via local `claude -p` (`claude-fable-5-2`, `claude-opus-5-5`, `claude-sonnet-5-5`)
- **Google Claude (`claude_agy`)**: Google 3p pool via `agy` (`claude-opus-5-5`, `claude-sonnet-5-5`, small fallback pool)
- **Google Gemini (`gemini_agy`, Phase 1 read-only)**: Google Gemini pool via `agy` (`gemini-4-carbon`, `gemini-4-hydrogen`, `gemini-4-neon`)

**Local default**: Main chat (e.g., `Gemini 4 Neon High`) handles conversation, PM, translation, routine coding, screenshot UI tweaks, tests, and study guides locally without dispatching. Only dispatch when a trigger below fires or the user asks.

## Ask First, Then Pop Card (Non-Blocking ✓ / ✕)
- Never silently skip a trigger below, and never call `propose_codex_dispatch` unprompted unless the user explicitly asked to dispatch.
- Finish local edits/tests first, then call **`offer_dispatch_prompt(summary=..., task_tier=..., work_dir=..., resume_session_id=..., authored_by=..., provider=..., model=...)`** (0-quota inline ✓ / ✕ bar; pass explicit `provider`/`model` whenever pinning a specific engine) and **end that turn immediately** with no trailing tool calls.
- Once confirmed (user clicks **✓** or says "挂吧"/"可以"/"好"), follow `codex-delegate`, call `propose_codex_dispatch(..., task_tier=..., authored_by=...)`, and **end that turn immediately** so the approval card stays expanded.
- If the user clicks **✕** or declines, acknowledge in one brief line and stop for this change set.

## 4-Engine × 7-Tier Routing + Cross-Family Anti-Self-Audit
- **Always `fast_mode=False` by default** (never enable 2× burn unless explicitly requested).
- **English-only outbound prompts for Claude (`claude_cli` & `claude_agy`)**: Write outbound technical `prompt` strictly in English (request English reply); keep Chinese in `human_summary`/`objective` and translate replies into plain Chinese.
- **Never self-audit**: Always pass `authored_by` matching the model family(ies) that authored the code under review (`gemini`, `codex`, `claude`, or comma-separated set like `codex,gemini`) on review tiers. Neon, Carbon, and Hydrogen all belong to family `gemini` and never cross-audit each other. When Codex or Claude is tight and Google Gemini pool passes its dynamic guard (time-scaled weekly floor `10% + 25% × (time_to_reset/7d)`, 5h ≥ 25%, in-run kill at 5h < 15%), healthy `gemini-4-carbon` automatically takes eligible non-Gemini review slots to relieve external quota pressure.
- **`carbon_deep_dive`** (read-only diagnosis/analysis, **NOT an audit**; never satisfies review gates): `gemini_agy / gemini-4-carbon` (`high`, `read-only`). Offer ONLY when: (a) **Stall**: same bug/failing test unresolved after 2 genuine local attempts (prefer Carbon when Codex/Claude tight); (b) **Breadth**: answering requires reading ≥ 8 unread workspace files or ~100k+ tokens not in this chat; or (c) **Irreversible pre-impl design**: schema, public API, data migration, or sync protocol with ≥ 2 viable options before coding. Never offer for first attempts, already-read files, UI/CSS/copy tweaks, or routine dev. Once per problem; if Carbon's diagnosis fails, escalate cross-family instead of re-offering Carbon.
- **`routine_audit`** (first-pass read-only audit): Official `claude_cli / claude-opus-5-5` → healthy `gemini-4-carbon` (when external tight & non-Gemini code) → `claude_agy / claude-opus-5-5` → `gpt-6.2-astra` (`claude`-authored → `gpt-6.2-astra` / healthy `gemini-4-carbon`).
- **`closure_reaudit`** (follow-up read-only verification): Resume eligible healthy reviewer; else `claude_cli / claude-opus-5-5` → healthy `gemini-4-carbon` → `claude_agy / claude-opus-5-5` → `gpt-6.2-sol` (`claude`-authored → `gpt-6.2-sol` / healthy `gemini-4-carbon`).
- **`critical_review`** (merges `db_security_schema` + `final_signoff`, legacy slugs accepted; read-only): `gpt-6.2-astra` (`ultra` when healthy, `high` when tight) → healthy `gemini-4-carbon` (when Codex tight & non-Gemini code) → `claude_cli / claude-fable-5-2` → `claude_agy / claude-opus-5-5` (`codex`-authored → Fable / Carbon / Google Opus). If no independent family is available, advise human review.
- **`fullstack_refactor`** (multi-file `workspace-write`): `claude_cli / claude-fable-5-2` → `claude_agy / claude-opus-5-5` → `gpt-6.2-astra` (if external pools tight, advise local Neon + cross-family audit).
- **`frontend_visual_debug`** (complex UI/interaction read-only): `claude_cli / claude-fable-5-2` → `claude_agy / claude-opus-5-5` → healthy `gemini-4-carbon` → `gpt-6.2-astra` (`claude`-authored → Astra / Carbon).
- **`heavy_impl`** (bounded module `workspace-write`): `gpt-6.2-astra` (`high`); when Codex tight, advise local Neon (or `claude-fable-5-2`) + cross-family read-only audit.

## Proactive Triggers & Brakes
1. **Post-Audit Closure (`closure_reaudit`)**: After fixing findings from an earlier audit and passing local tests, offer a read-only follow-up check.
2. **Substantial First-Pass Change (`routine_audit`)**: After substantial logic edits (≥ 60 changed lines in 1+ logic files, ≥ 3 logic files with ≥ 25 lines, or security/pricing/state-machine/sync edits), offer a read-only first-pass audit.
3. **High-Risk Kickoff or Deep Diagnosis (`critical_review` / `carbon_deep_dive`)**: Before major architecture/DB/RLS/sync changes, or when hitting `carbon_deep_dive` conditions (a)/(b)/(c), offer read-only diagnosis or review.
4. **Heavy Standalone Module / Full-Stack Refactor (`heavy_impl` / `fullstack_refactor`)**: For a large cleanly bounded module or cross-file refactor suited to an external specialist, offer dispatch respecting live quota.
- **Brakes**: Stop after a re-audit returns 0 blocking/P0 issues; ask at most once per change set for first-pass audits; respect opt-out immediately; skip Q&A, docs/handoffs, CSS/copy tweaks, and 1–2 line edits; never trigger on unattended/Dots tasks unless `allow_codex_escalation: true`.
