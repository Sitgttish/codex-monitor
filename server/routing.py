"""Quota-aware dispatch routing for dual-engine Codex Monitor (Codex + Claude agy).

Pure deterministic routing logic based on task tier and live cached quota
snapshots from ChatGPT Pro (Codex) and Google subscription (Claude via `agy`).
Never spawns subprocesses or mutates files.
"""

from __future__ import annotations

from typing import Any

from .claude_agy import PROVIDER_CLAUDE_AGY, PROVIDER_CODEX

TASK_TIERS = ("routine_audit", "closure_reaudit", "heavy_impl", "final_signoff")

TIER_LABELS = {
    "routine_audit": "常规首轮审查",
    "closure_reaudit": "二/三轮闭合复查",
    "heavy_impl": "重活独立模块实操",
    "final_signoff": "核心架构/一锤定音终审",
}

CODEX_WEEKLY_LOW_PCT = 20.0
CODEX_5H_LOW_PCT = 15.0
CLAUDE_WEEKLY_LOW_PCT = 15.0
CLAUDE_5H_LOW_PCT = 10.0


def normalize_task_tier(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned:
        return None
    if cleaned not in TASK_TIERS:
        raise ValueError(f"Unsupported task_tier: {value!r} (expected one of {', '.join(TASK_TIERS)})")
    return cleaned


def _extract_remaining(snap: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """Return (remaining_5h_pct, remaining_7d_pct) from a normalized quota snapshot."""
    if not isinstance(snap, dict) or snap.get("available") is not True:
        return (None, None)
    rem_5h: float | None = None
    rem_7d: float | None = None
    for key in ("primary", "secondary"):
        win = snap.get(key)
        if not isinstance(win, dict):
            continue
        if win.get("reset_expired") is True:
            continue
        mins = win.get("window_minutes")
        rem = win.get("remaining_percent")
        if type(rem) not in (int, float):
            continue
        if mins == 300:
            rem_5h = float(rem)
        elif mins == 10080:
            rem_7d = float(rem)
        elif rem_7d is None and isinstance(mins, int) and mins >= 1440:
            rem_7d = float(rem)
        elif rem_5h is None and isinstance(mins, int) and 0 < mins < 1440:
            rem_5h = float(rem)
    return (rem_5h, rem_7d)


def _format_quota_brief(label: str, rem_5h: float | None, rem_7d: float | None) -> str:
    parts: list[str] = []
    if rem_7d is not None:
        parts.append(f"周剩 {rem_7d:.0f}%")
    if rem_5h is not None:
        parts.append(f"5h 剩 {rem_5h:.0f}%")
    return f"{label}（{' / '.join(parts)}）" if parts else f"{label}（未校准）"


def recommend_route(
    task_tier: str,
    *,
    codex_quota: dict[str, Any] | None = None,
    claude_quota: dict[str, Any] | None = None,
    claude_available: bool = True,
    resume_session_id: str | None = None,
    resume_provider: str | None = None,
) -> dict[str, Any]:
    """Compute a deterministic quota-aware dispatch recommendation.

    Always defaults `fast_mode=False` to prevent silent 2x quota burn.
    """
    tier = normalize_task_tier(task_tier)
    assert tier is not None

    c_5h, c_7d = _extract_remaining(codex_quota)
    g_5h, g_7d = _extract_remaining(claude_quota)

    codex_exhausted = (c_7d is not None and c_7d <= 1.0) or (c_5h is not None and c_5h <= 1.0)
    codex_tight = codex_exhausted or (
        (c_7d is not None and c_7d < CODEX_WEEKLY_LOW_PCT)
        or (c_5h is not None and c_5h < CODEX_5H_LOW_PCT)
    )
    claude_tight = (g_7d is not None and g_7d < CLAUDE_WEEKLY_LOW_PCT) or (
        g_5h is not None and g_5h < CLAUDE_5H_LOW_PCT
    )
    claude_ok = bool(claude_available) and not claude_tight

    codex_brief = _format_quota_brief("Codex", c_5h, c_7d)
    claude_brief = _format_quota_brief("Google Claude", g_5h, g_7d)
    tier_label = TIER_LABELS[tier]

    clear_resume = False
    advisory = ""

    if tier == "closure_reaudit":
        sandbox = "read-only"
        if claude_ok and (codex_tight or resume_provider == PROVIDER_CLAUDE_AGY or not resume_session_id):
            provider = PROVIDER_CLAUDE_AGY
            model = "claude-opus-5-5"
            effort = "high"
            if resume_session_id and resume_provider == PROVIDER_CODEX:
                clear_resume = True
                reason = (
                    f"{tier_label} · {codex_brief}偏紧 → 已自动分流为新开 Google 池 Claude Opus 5.5 (high)，Fast 关"
                )
            else:
                reason = f"{tier_label} · 优先走 Google 池 Claude Opus 5.5 (high) 省 Codex 额度，Fast 关"
        else:
            provider = PROVIDER_CODEX
            model = "gpt-6.2-sol"
            effort = "high"
            reason = f"{tier_label} · 选用高性价比 GPT-6.2 Sol (high)（省 75% Codex 额度），Fast 关"
    elif tier == "routine_audit":
        sandbox = "read-only"
        if claude_ok:
            provider = PROVIDER_CLAUDE_AGY
            model = "claude-opus-5-5"
            effort = "high"
            if codex_tight:
                reason = f"{tier_label} · {codex_brief}偏紧 → 已自动切至 Google 池 Claude Opus 5.5 (high)，Fast 关"
            else:
                reason = f"{tier_label} · 优先走 Google 池 Claude Opus 5.5 (high) 跨家族首审，Fast 关"
            if resume_session_id and resume_provider == PROVIDER_CODEX:
                clear_resume = True
        else:
            provider = PROVIDER_CODEX
            model = "gpt-6.2-astra"
            effort = "high"
            reason = f"{tier_label} · Google Claude 暂不可用/偏紧 → 使用 GPT-6.2 Astra (high)，Fast 关"
    elif tier == "final_signoff":
        sandbox = "read-only"
        if codex_exhausted and claude_ok:
            provider = PROVIDER_CLAUDE_AGY
            model = "claude-opus-5-5"
            effort = "high"
            if resume_session_id and resume_provider == PROVIDER_CODEX:
                clear_resume = True
            reason = f"{tier_label} · {codex_brief}已见底 → 降级兜底至 Google 池 Claude Opus 5.5 (high)，Fast 关"
        elif codex_tight:
            provider = PROVIDER_CODEX
            model = "gpt-6.2-astra"
            effort = "high"
            reason = f"{tier_label} · {codex_brief}偏紧 → 保留 GPT-6.2 Astra 但从 ultra 降至 high 护额，Fast 关"
        else:
            provider = PROVIDER_CODEX
            model = "gpt-6.2-astra"
            effort = "ultra"
            reason = f"{tier_label} · 一锤定音动用 GPT-6.2 Astra (ultra)，Fast 关"
    else:  # heavy_impl
        sandbox = "workspace-write"
        provider = PROVIDER_CODEX
        model = "gpt-6.2-astra"
        effort = "high"
        if codex_tight:
            reason = (
                f"{tier_label} · {codex_brief}偏紧 → 仍选 GPT-6.2 Astra (high, Fast 关)；"
                "建议优先由 Gemini Neon/Carbon 本地落地后再派 Claude 只读审查"
            )
            advisory = "Codex 额度已见底/偏紧，重活实操优先由 Gemini Neon/Carbon 本地完成，再派 Claude 只读审查。"
        else:
            reason = f"{tier_label} · 选用 GPT-6.2 Astra (high, workspace-write)，Fast 关"

    return dict(
        task_tier=tier,
        task_tier_label=tier_label,
        provider=provider,
        model=model,
        effort=effort,
        sandbox=sandbox,
        fast_mode=False,
        clear_resume=clear_resume,
        routing_reason=reason,
        advisory=advisory,
        quota_summary=f"{codex_brief} | {claude_brief}",
        codex_tight=codex_tight,
        claude_available=claude_ok,
    )
