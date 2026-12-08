"""Quota-aware dispatch routing for 4-engine Codex Monitor (Phase 1).

Supports:
- OpenAI Codex (`codex`, ChatGPT Pro: GPT-6.2 Astra / Sol)
- Official Claude Code CLI (`claude_cli`, Claude Pro/Max: Fable 5.2 / Opus / Sonnet 5.5)
- Google Subscription Claude (`claude_agy`, via `agy` CLI: Opus / Sonnet 5.5)
- Google Subscription Gemini (`gemini_agy`, via `agy` CLI: Carbon / Hydrogen / Neon, Phase 1 read-only)

Pure deterministic routing logic based on 7 canonical task tiers (with backward-compatible
aliases for `db_security_schema` and `final_signoff`), family-set `authored_by` cross-family
anti-self-audit enforcement, time-scaled Gemini reserve floors, and live/cached quota
snapshots. Never spawns subprocesses or mutates files.
"""

from __future__ import annotations

import time
from typing import Any

from .claude_agy import (
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_CODEX,
    PROVIDER_GEMINI_AGY,
    provider_family,
)

TASK_TIERS = (
    "carbon_deep_dive",
    "routine_audit",
    "closure_reaudit",
    "critical_review",
    "fullstack_refactor",
    "frontend_visual_debug",
    "heavy_impl",
)

LEGACY_TIER_ALIASES = {
    "db_security_schema": "critical_review",
    "final_signoff": "critical_review",
}

ALL_ACCEPTED_TIERS = TASK_TIERS + tuple(LEGACY_TIER_ALIASES.keys())

AUDIT_TIERS = frozenset(
    {
        "routine_audit",
        "closure_reaudit",
        "critical_review",
        "frontend_visual_debug",
    }
)

NON_AUDIT_TIERS = frozenset(
    {
        "carbon_deep_dive",
        "heavy_impl",
        "fullstack_refactor",
    }
)

TIER_LABELS = {
    "carbon_deep_dive": "Carbon 深度诊断/推演（非审查）",
    "routine_audit": "常规首轮审查",
    "closure_reaudit": "二/三轮闭合复查",
    "critical_review": "高危核心终审",
    "db_security_schema": "高危终审（数据库/RLS/核心安全）",
    "final_signoff": "高危终审（核心架构/一锤定音）",
    "fullstack_refactor": "跨多文件全栈重构",
    "frontend_visual_debug": "前端视觉/交互调试",
    "heavy_impl": "重活独立模块实操",
}

AUTHOR_FAMILIES = ("claude", "codex", "gemini")

CODEX_WEEKLY_LOW_PCT = 20.0
CODEX_5H_LOW_PCT = 15.0
# Official Claude Pro/Max (`claude_cli`) has much larger absolute capacity than
# Google's third-party Claude pool (`claude_agy`), so guard Google Claude at a
# higher remaining-percent threshold and prefer `claude_cli` first.
CLAUDE_CLI_WEEKLY_LOW_PCT = 15.0
CLAUDE_CLI_5H_LOW_PCT = 10.0
GOOGLE_CLAUDE_WEEKLY_LOW_PCT = 35.0
GOOGLE_CLAUDE_5H_LOW_PCT = 30.0
# Backwards-compatible aliases
CLAUDE_WEEKLY_LOW_PCT = CLAUDE_CLI_WEEKLY_LOW_PCT
CLAUDE_5H_LOW_PCT = CLAUDE_CLI_5H_LOW_PCT

# Google `Gemini Models` pool guardrails (shared with main-chat Neon High).
# Weekly floor scales linearly with remaining time until weekly reset:
#   floor = 10% + 25% * (time_to_reset / 7d)  -> ~35% just after reset, ~13% near end of week.
GEMINI_WEEKLY_FLOOR_BASE = 10.0
GEMINI_WEEKLY_FLOOR_SPAN = 25.0
GEMINI_WEEKLY_FLOOR_UNKNOWN = 35.0
GEMINI_READONLY_5H_FLOOR = 25.0
GEMINI_READONLY_5H_KILL = 15.0
GEMINI_WRITE_WEEKLY_EXTRA = 5.0
GEMINI_WRITE_5H_FLOOR = 35.0
GEMINI_WRITE_5H_KILL = 20.0


def normalize_task_tier(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned:
        return None
    if cleaned in LEGACY_TIER_ALIASES:
        return LEGACY_TIER_ALIASES[cleaned]
    if cleaned not in TASK_TIERS:
        raise ValueError(
            f"Unsupported task_tier: {value!r} (expected one of {', '.join(ALL_ACCEPTED_TIERS)})"
        )
    return cleaned


def is_audit_tier(task_tier: str | None) -> bool:
    norm = normalize_task_tier(task_tier)
    return norm in AUDIT_TIERS if norm else False


def resolve_audit_policy(
    task_tier: str | None,
    authored_by: Any = None,
) -> tuple[str | None, tuple[str, ...], bool, bool]:
    """Resolve canonical tier, effective author families, independence gate, and assumed-gemini flag.

    - Review tiers (`AUDIT_TIERS`): always require independent review; if `authored_by` is
      omitted, conservatively assume `("gemini",)` (main chat Neon) so Carbon never self-audits.
    - Explicit non-audit tiers (`NON_AUDIT_TIERS`): do not require cross-family audit independence.
    - Untiered dispatches (`task_tier is None`): enforce independence whenever `authored_by` is provided.
    """
    norm = normalize_task_tier(task_tier)
    raw_authors = normalize_authors(authored_by)
    if norm in AUDIT_TIERS:
        if raw_authors:
            return norm, raw_authors, True, False
        return norm, ("gemini",), True, True
    if norm in NON_AUDIT_TIERS:
        return norm, raw_authors, False, False
    return norm, raw_authors, bool(raw_authors), False


def normalize_authors(value: Any) -> tuple[str, ...]:
    """Normalize `authored_by` (str, comma-separated str, or iterable) into a sorted family tuple."""
    if value is None:
        return ()
    raw_items: list[str] = []
    if isinstance(value, str):
        parts = [p.strip().lower() for p in value.replace(";", ",").split(",")]
        raw_items = [p for p in parts if p]
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            if item is None:
                continue
            if not isinstance(item, str):
                raise ValueError(f"Unsupported authored_by item: {item!r}")
            for p in item.replace(";", ",").split(","):
                cleaned = p.strip().lower()
                if cleaned:
                    raw_items.append(cleaned)
    else:
        raise ValueError(f"Unsupported authored_by: {value!r}")

    out: list[str] = []
    for item in raw_items:
        # Accept concrete provider IDs gracefully alongside family names.
        if item in ("claude_cli", "claude_agy"):
            fam = "claude"
        elif item == "gemini_agy":
            fam = "gemini"
        elif item in AUTHOR_FAMILIES:
            fam = item
        else:
            raise ValueError(
                f"Unsupported authored_by: {item!r} (expected one of {', '.join(AUTHOR_FAMILIES)})"
            )
        if fam not in out:
            out.append(fam)
    return tuple(sorted(out))


def normalize_author(value: Any) -> str | None:
    """Backwards-compatible single-author helper; returns None, single family, or comma-joined set."""
    authors = normalize_authors(value)
    if not authors:
        return None
    return authors[0] if len(authors) == 1 else ",".join(authors)


def compute_gemini_weekly_floor(
    resets_at: int | float | None,
    now: float | None = None,
    *,
    is_write: bool = False,
) -> float:
    """Time-scaled weekly reserve floor for the shared Google `Gemini Models` pool.

    Starts near 35% right after weekly reset (protecting main-chat Neon early in the week)
    and decays linearly down to 10% right before reset (putting expiring surplus to work).
    """
    now_ts = time.time() if now is None else float(now)
    if type(resets_at) in (int, float) and resets_at > 86400:
        remaining_sec = max(0.0, float(resets_at) - now_ts)
        frac = min(1.0, remaining_sec / (7.0 * 86400.0))
        floor = GEMINI_WEEKLY_FLOOR_BASE + GEMINI_WEEKLY_FLOOR_SPAN * frac
    else:
        floor = GEMINI_WEEKLY_FLOOR_UNKNOWN
    if is_write:
        floor += GEMINI_WRITE_WEEKLY_EXTRA
    return round(floor, 1)


def _extract_windows(
    snap: dict[str, Any] | None,
) -> tuple[float | None, float | None, int | None, int | None]:
    """Return (rem_5h, rem_7d, resets_5h, resets_7d) from a normalized quota snapshot."""
    if not isinstance(snap, dict) or snap.get("available") is not True:
        return (None, None, None, None)
    rem_5h: float | None = None
    rem_7d: float | None = None
    res_5h: int | None = None
    res_7d: int | None = None
    for key in ("primary", "secondary"):
        win = snap.get(key)
        if not isinstance(win, dict):
            continue
        if win.get("reset_expired") is True or win.get("disabled") is True:
            continue
        mins = win.get("window_minutes")
        rem = win.get("remaining_percent")
        resets = win.get("resets_at")
        res_int = int(resets) if type(resets) in (int, float) and resets > 86400 else None
        if type(rem) not in (int, float):
            continue
        if mins == 300:
            rem_5h = float(rem)
            res_5h = res_int
        elif mins == 10080:
            rem_7d = float(rem)
            res_7d = res_int
        elif rem_7d is None and isinstance(mins, int) and mins >= 1440:
            rem_7d = float(rem)
            res_7d = res_int
        elif rem_5h is None and isinstance(mins, int) and 0 < mins < 1440:
            rem_5h = float(rem)
            res_5h = res_int
    return (rem_5h, rem_7d, res_5h, res_7d)


def _extract_remaining(snap: dict[str, Any] | None) -> tuple[float | None, float | None]:
    rem_5h, rem_7d, _, _ = _extract_windows(snap)
    return (rem_5h, rem_7d)


def gemini_quota_admissible(
    snap: dict[str, Any] | None,
    *,
    now: float | None = None,
    is_write: bool = False,
    require_fresh: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Evaluate whether the shared Google `Gemini Models` pool can admit a background dispatch."""
    now_ts = time.time() if now is None else float(now)
    rem_5h, rem_7d, _, res_7d = _extract_windows(snap)
    weekly_floor = compute_gemini_weekly_floor(res_7d, now_ts, is_write=is_write)
    floor_5h = GEMINI_WRITE_5H_FLOOR if is_write else GEMINI_READONLY_5H_FLOOR
    kill_5h = GEMINI_WRITE_5H_KILL if is_write else GEMINI_READONLY_5H_KILL
    details = dict(
        rem_5h=rem_5h,
        rem_7d=rem_7d,
        weekly_floor=weekly_floor,
        floor_5h=floor_5h,
        kill_5h=kill_5h,
        stale=bool(isinstance(snap, dict) and snap.get("stale") is True),
    )
    if not isinstance(snap, dict) or snap.get("available") is not True:
        return (False, "Gemini 额度快照不可用（需先刷新 agy 额度以保护主对话 Neon）", details)
    if snap.get("ordinary_usage_allowed") is False:
        return (False, "Gemini 额度池处于 429 冷却中，暂停后台派单以保护主对话 Neon", details)
    if require_fresh and snap.get("stale") is True:
        return (False, "Gemini 额度快照已过期，需实时刷新后再启动后台派单", details)
    if rem_5h is None and rem_7d is None:
        return (False, "Gemini 额度缺少有效窗口读数，暂不放行后台派单", details)
    if rem_5h is not None and rem_5h < floor_5h:
        return (
            False,
            f"Gemini 5h 剩余 {rem_5h:.0f}% 低于保护底线 {floor_5h:.0f}%（保主对话 Neon）",
            details,
        )
    if rem_7d is not None and rem_7d < weekly_floor:
        return (
            False,
            f"Gemini 周剩 {rem_7d:.0f}% 低于动态保护底线 {weekly_floor:.0f}%（保主对话 Neon）",
            details,
        )
    return (True, "", details)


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
    claude_cli_quota: dict[str, Any] | None = None,
    claude_cli_available: bool = False,
    gemini_quota: dict[str, Any] | None = None,
    gemini_available: bool = False,
    authored_by: Any = None,
    resume_session_id: str | None = None,
    resume_provider: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute a deterministic quota-aware, cross-family dispatch recommendation.

    Always defaults `fast_mode=False` to prevent silent 2x quota burn.
    """
    raw_tier = str(task_tier or "").strip().lower()
    tier, authors, requires_independent, assumed_gemini_author = resolve_audit_policy(task_tier, authored_by)
    assert tier is not None
    author_str = normalize_author(authors)
    now_ts = time.time() if now is None else float(now)

    c_5h, c_7d = _extract_remaining(codex_quota)
    g_5h, g_7d = _extract_remaining(claude_quota)
    a_5h, a_7d = _extract_remaining(claude_cli_quota)
    gem_5h, gem_7d, _, _ = _extract_windows(gemini_quota)

    codex_blocked = isinstance(codex_quota, dict) and codex_quota.get("ordinary_usage_allowed") is False
    codex_exhausted = codex_blocked or (c_7d is not None and c_7d <= 1.0) or (c_5h is not None and c_5h <= 1.0)
    codex_tight = codex_exhausted or (
        (c_7d is not None and c_7d < CODEX_WEEKLY_LOW_PCT)
        or (c_5h is not None and c_5h < CODEX_5H_LOW_PCT)
    )
    codex_healthy = not codex_tight

    claude_blocked = isinstance(claude_quota, dict) and claude_quota.get("ordinary_usage_allowed") is False
    claude_exhausted = claude_blocked or (g_7d is not None and g_7d <= 1.0) or (g_5h is not None and g_5h <= 1.0)
    claude_tight = claude_exhausted or (
        (g_7d is not None and g_7d < GOOGLE_CLAUDE_WEEKLY_LOW_PCT)
        or (g_5h is not None and g_5h < GOOGLE_CLAUDE_5H_LOW_PCT)
    )
    claude_ok = bool(claude_available) and not claude_tight

    claude_cli_blocked = isinstance(claude_cli_quota, dict) and claude_cli_quota.get("ordinary_usage_allowed") is False
    claude_cli_exhausted = (
        claude_cli_blocked
        or (a_7d is not None and a_7d <= 1.0)
        or (a_5h is not None and a_5h <= 1.0)
    )
    claude_cli_tight = claude_cli_exhausted or (
        (a_7d is not None and a_7d < CLAUDE_CLI_WEEKLY_LOW_PCT)
        or (a_5h is not None and a_5h < CLAUDE_CLI_5H_LOW_PCT)
    )
    claude_cli_ok = bool(claude_cli_available) and not claude_cli_tight

    gem_admissible, gem_guard_reason, gem_guard_info = gemini_quota_admissible(
        gemini_quota, now=now_ts, is_write=False, require_fresh=False
    )
    gemini_ok = bool(gemini_available) and gem_admissible

    codex_brief = _format_quota_brief("Codex", c_5h, c_7d)
    claude_brief = _format_quota_brief("Google Claude", g_5h, g_7d)
    claude_cli_brief = _format_quota_brief("官方 Claude", a_5h, a_7d)
    gemini_brief = _format_quota_brief("Gemini", gem_5h, gem_7d)
    tier_label = TIER_LABELS.get(raw_tier) or TIER_LABELS[tier]

    advisory = ""
    independent_ok = True

    def _eligible(prov: str) -> bool:
        return provider_family(prov) not in authors

    def _pick_audit(candidates: list[tuple[str, str, str, bool, bool, str]]) -> tuple[str, str, str, str, bool]:
        """Select first healthy eligible candidate, else first usable-tight eligible candidate.

        Each candidate is (provider, model, effort, is_healthy, is_usable_tight, reason_text).
        Returns (provider, model, effort, reason, found_independent).
        """
        for prov, mod, eff, is_healthy, _, why in candidates:
            if _eligible(prov) and is_healthy:
                return prov, mod, eff, why, True
        for prov, mod, eff, _, is_usable_tight, why in candidates:
            if _eligible(prov) and is_usable_tight:
                return prov, mod, eff, why, True
        return "", "", "", "", False

    if tier == "carbon_deep_dive":
        sandbox = "read-only"
        if gemini_ok:
            provider = PROVIDER_GEMINI_AGY
            model = "gemini-4-carbon"
            effort = "high"
            wf = gem_guard_info["weekly_floor"]
            reason = (
                f"{tier_label} · 选用 Gemini 4 Carbon (high, read-only) 在隔离上下文深度诊断"
                f"（{gemini_brief} ≥ 动态周底线 {wf:.0f}% / 5h 25%），Fast 关"
            )
        elif claude_cli_ok:
            provider = PROVIDER_CLAUDE_CLI
            model = "claude-opus-5-5"
            effort = "high"
            reason = f"{tier_label} · Gemini 池未过保护线 → 改推官方 Claude Opus 5.5 (high)，Fast 关"
            advisory = f"{gem_guard_reason}；已避开同池切至官方 Claude（也可留在主对话 Neon 处理）。"
        elif claude_ok:
            provider = PROVIDER_CLAUDE_AGY
            model = "claude-opus-5-5"
            effort = "high"
            reason = f"{tier_label} · Gemini 池未过保护线 → 改推 Google 池 Claude Opus 5.5 (high)，Fast 关"
            advisory = f"{gem_guard_reason}；已切至 Google 池 Claude（也可留在主对话 Neon 处理）。"
        elif not codex_exhausted:
            provider = PROVIDER_CODEX
            model = "gpt-6.2-astra"
            effort = "high"
            reason = f"{tier_label} · Gemini 池未过保护线 → 改推 GPT-6.2 Astra (high)，Fast 关"
            advisory = f"{gem_guard_reason}；请确认 Codex 余量或留在主对话 Neon 本地处理。"
        else:
            provider = PROVIDER_GEMINI_AGY
            model = "gemini-4-carbon"
            effort = "high"
            independent_ok = False
            reason = f"{tier_label} · Gemini 池未过保护线且外部池不可用/已见底 → 建议留在主对话 Neon 处理，Fast 关"
            advisory = f"{gem_guard_reason}，且外部引擎已见底/不可用；建议留在主对话 Neon 处理或等待窗口重置。"

    elif tier == "closure_reaudit":
        sandbox = "read-only"
        # Resume eligible healthy independent reviewer first (preserving existing cache-hit flow).
        resumed = False
        if resume_session_id and resume_provider and _eligible(resume_provider):
            if resume_provider == PROVIDER_CLAUDE_CLI and claude_cli_ok:
                provider, model, effort = PROVIDER_CLAUDE_CLI, "claude-opus-5-5", "high"
                reason = f"{tier_label} · 续接官方 Claude CLI Opus 5.5 (high) 复核，Fast 关"
                resumed = True
            elif resume_provider == PROVIDER_CLAUDE_AGY and claude_ok:
                provider, model, effort = PROVIDER_CLAUDE_AGY, "claude-opus-5-5", "high"
                reason = f"{tier_label} · 续接 Google 池 Claude Opus 5.5 (high) 复核，Fast 关"
                resumed = True
            elif resume_provider == PROVIDER_GEMINI_AGY and gemini_ok:
                provider, model, effort = PROVIDER_GEMINI_AGY, "gemini-4-carbon", "high"
                reason = f"{tier_label} · 续接 Gemini 4 Carbon (high) 复核，Fast 关"
                resumed = True
            elif resume_provider == PROVIDER_CODEX and codex_healthy:
                provider, model, effort = PROVIDER_CODEX, "gpt-6.2-sol", "high"
                reason = f"{tier_label} · 续接高性价比 GPT-6.2 Sol (high)（省 75% Codex 额度），Fast 关"
                resumed = True

        if not resumed:
            if "claude" in authors:
                cands = [
                    (
                        PROVIDER_CODEX,
                        "gpt-6.2-sol",
                        "high",
                        codex_healthy,
                        not codex_exhausted,
                        f"{tier_label} · 原代码含 Claude 编写 → 跨家族防自审，派给 GPT-6.2 Sol (high)，Fast 关",
                    ),
                    (
                        PROVIDER_GEMINI_AGY,
                        "gemini-4-carbon",
                        "high",
                        gemini_ok,
                        False,
                        f"{tier_label} · 原代码含 Claude 编写且 {codex_brief}偏紧 → 跨家族优先动用富余 Gemini 4 Carbon (high)，Fast 关",
                    ),
                ]
            else:
                cands = [
                    (
                        PROVIDER_CLAUDE_CLI,
                        "claude-opus-5-5",
                        "high",
                        claude_cli_ok,
                        bool(claude_cli_available) and not claude_cli_exhausted,
                        f"{tier_label} · 优先走官方 Claude CLI Opus 5.5 (high) 跨族复核，Fast 关",
                    ),
                    (
                        PROVIDER_GEMINI_AGY,
                        "gemini-4-carbon",
                        "high",
                        gemini_ok,
                        False,
                        f"{tier_label} · 外部审查池偏紧/不可用 → 跨家族优先动用富余 Gemini 4 Carbon (high) 复核，Fast 关",
                    ),
                    (
                        PROVIDER_CLAUDE_AGY,
                        "claude-opus-5-5",
                        "high",
                        claude_ok,
                        False,
                        f"{tier_label} · 兜底走 Google 池 Claude Opus 5.5 (high) 复核，Fast 关",
                    ),
                    (
                        PROVIDER_CODEX,
                        "gpt-6.2-sol",
                        "high",
                        codex_healthy,
                        not codex_exhausted,
                        f"{tier_label} · 选用高性价比 GPT-6.2 Sol (high)（省 75% Codex 额度），Fast 关",
                    ),
                ]
            provider, model, effort, reason, independent_ok = _pick_audit(cands)
            if not independent_ok:
                # Preserve non-crashing recommendation object while clearly flagging human review required.
                provider, model, effort = PROVIDER_CODEX, "gpt-6.2-sol", "high"
                reason = f"{tier_label} · 无可用独立异族审稿引擎，建议人工复核或等待外部额度重置，Fast 关"
                advisory = (
                    f"原作者包含 {', '.join(authors)}，所有独立异族引擎当前均不可用/已见底；"
                    "禁止同族自审，请人工复核关键边界或待额度重置后再派单。"
                )

    elif tier == "routine_audit":
        sandbox = "read-only"
        if "claude" in authors:
            cands = [
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "high",
                    codex_healthy,
                    not codex_exhausted,
                    f"{tier_label} · 原代码含 Claude 编写 → 跨家族防自审，交由 GPT-6.2 Astra (high) 首审，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok,
                    False,
                    f"{tier_label} · 原代码含 Claude 编写且 {codex_brief}偏紧 → 跨家族优先动用富余 Gemini 4 Carbon (high) 首审，Fast 关",
                ),
            ]
        else:
            cands = [
                (
                    PROVIDER_CLAUDE_CLI,
                    "claude-opus-5-5",
                    "high",
                    claude_cli_ok,
                    bool(claude_cli_available) and not claude_cli_exhausted,
                    f"{tier_label} · 优先走官方 Claude CLI Opus 5.5 (high) 跨家族首审，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok,
                    False,
                    f"{tier_label} · 官方 Claude 偏紧/不可用 → 跨家族优先动用富余 Gemini 4 Carbon (high) 首审，Fast 关",
                ),
                (
                    PROVIDER_CLAUDE_AGY,
                    "claude-opus-5-5",
                    "high",
                    claude_ok,
                    False,
                    f"{tier_label} · 官方 Claude 暂不可用/偏紧 → 兜底切至 Google 池 Claude Opus 5.5 (high)，Fast 关",
                ),
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "high",
                    codex_healthy,
                    not codex_exhausted,
                    f"{tier_label} · Claude 暂不可用/偏紧 → 使用 GPT-6.2 Astra (high)，Fast 关",
                ),
            ]
        provider, model, effort, reason, independent_ok = _pick_audit(cands)
        if not independent_ok:
            provider, model, effort = PROVIDER_CODEX, "gpt-6.2-astra", "high"
            reason = f"{tier_label} · 无可用独立异族审稿引擎，建议人工复核或等待外部额度重置，Fast 关"
            advisory = (
                f"原作者包含 {', '.join(authors)}，所有独立异族引擎当前均不可用/已见底；"
                "禁止同族自审，请人工复核关键边界或待额度重置后再审。"
            )

    elif tier == "critical_review":
        sandbox = "read-only"
        if "codex" in authors:
            cands = [
                (
                    PROVIDER_CLAUDE_CLI,
                    "claude-fable-5-2",
                    "high",
                    claude_cli_ok,
                    bool(claude_cli_available) and not claude_cli_exhausted,
                    f"{tier_label} · 原实现含 Codex 编写 → 跨家族防自审，由官方 Claude Fable 5.2 (high) 终审，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok,
                    False,
                    f"{tier_label} · 原实现含 Codex 编写且官方 Claude 偏紧 → 跨家族动用富余 Gemini 4 Carbon (high) 终审，Fast 关",
                ),
                (
                    PROVIDER_CLAUDE_AGY,
                    "claude-opus-5-5",
                    "high",
                    claude_ok,
                    False,
                    f"{tier_label} · 原实现含 Codex 编写 → 跨家族由 Google 池 Claude Opus 5.5 (high) 终审，Fast 关",
                ),
            ]
        elif "claude" in authors:
            cands = [
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "ultra",
                    codex_healthy,
                    False,
                    f"{tier_label} · 原实现含 Claude 编写 → 跨家族一锤定音动用 GPT-6.2 Astra (ultra)，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok,
                    False,
                    f"{tier_label} · 原实现含 Claude 编写且 {codex_brief}偏紧 → 跨家族优先动用富余 Gemini 4 Carbon (high) 终审，Fast 关",
                ),
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "high",
                    False,
                    not codex_exhausted,
                    f"{tier_label} · {codex_brief}偏紧 → 保留 GPT-6.2 Astra 但从 ultra 降至 high 护额，Fast 关",
                ),
            ]
        else:
            # No codex/claude author (e.g. gemini-authored or conservatively assumed gemini).
            cands = [
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "ultra",
                    codex_healthy,
                    False,
                    f"{tier_label} · 一锤定音动用 GPT-6.2 Astra (ultra)，Fast 关",
                ),
                (
                    PROVIDER_CLAUDE_CLI,
                    "claude-fable-5-2",
                    "high",
                    claude_cli_ok and codex_tight,
                    bool(claude_cli_available) and not claude_cli_exhausted and codex_exhausted,
                    f"{tier_label} · {codex_brief}偏紧 → 优先切至健康官方 Claude Fable 5.2 (high) 保护 Codex 额度，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok and codex_tight,
                    False,
                    f"{tier_label} · {codex_brief}偏紧 → 跨家族优先动用富余 Gemini 4 Carbon (high) 终审，Fast 关",
                ),
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "high",
                    not codex_exhausted,
                    False,
                    f"{tier_label} · {codex_brief}偏紧 → 保留 GPT-6.2 Astra 但从 ultra 降至 high 护额，Fast 关",
                ),
                (
                    PROVIDER_CLAUDE_AGY,
                    "claude-opus-5-5",
                    "high",
                    claude_ok and codex_exhausted,
                    False,
                    f"{tier_label} · {codex_brief}已见底 → 降级兜底至 Google 池 Claude Opus 5.5 (high)，Fast 关",
                ),
            ]
        provider, model, effort, reason, independent_ok = _pick_audit(cands)
        if independent_ok and provider == PROVIDER_GEMINI_AGY:
            advisory = "Carbon 担任高危安全/架构终审时，建议对核心权限与数据边界辅以人工抽检。"
        elif not independent_ok:
            provider, model, effort = PROVIDER_CODEX, "gpt-6.2-astra", "high"
            reason = f"{tier_label} · 无可用独立异族终审引擎，建议人工复核或待额度重置后再审，Fast 关"
            advisory = (
                f"原作者包含 {', '.join(authors)}，所有独立异族引擎当前均不可用/已见底；"
                "高危终审禁止同族自审，请人工复核或待外部额度重置后再审。"
            )

    elif tier == "fullstack_refactor":
        sandbox = "workspace-write"
        if claude_cli_ok:
            provider, model, effort = PROVIDER_CLAUDE_CLI, "claude-fable-5-2", "high"
            reason = f"{tier_label} · 跨多文件全栈深度重构首选官方 Claude Fable 5.2 (high, workspace-write)，Fast 关"
        elif claude_ok:
            provider, model, effort = PROVIDER_CLAUDE_AGY, "claude-opus-5-5", "high"
            reason = f"{tier_label} · 官方 Claude CLI 未就绪/偏紧 → 切至 Google 池 Claude Opus 5.5 (high, workspace-write)，Fast 关"
        else:
            provider, model, effort = PROVIDER_CODEX, "gpt-6.2-astra", "high"
            reason = f"{tier_label} · Claude 不可用 → 回退 GPT-6.2 Astra (high, workspace-write)，Fast 关"
            if codex_tight and gemini_ok:
                advisory = "外部写入池偏紧且 Google Gemini 池充裕：建议由主对话 Gemini 4 Neon 本地完成重构，再派异族只读审查。"

    elif tier == "frontend_visual_debug":
        sandbox = "read-only"
        if "claude" in authors:
            cands = [
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "high",
                    codex_healthy,
                    not codex_exhausted,
                    f"{tier_label} · 原前端改动含 Claude 编写 → 跨家族防自审，交由 GPT-6.2 Astra (high) 会诊，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok,
                    False,
                    f"{tier_label} · 原前端改动含 Claude 编写且 {codex_brief}偏紧 → 跨家族动用富余 Gemini 4 Carbon (high) 会诊，Fast 关",
                ),
            ]
        else:
            cands = [
                (
                    PROVIDER_CLAUDE_CLI,
                    "claude-fable-5-2",
                    "high",
                    claude_cli_ok,
                    bool(claude_cli_available) and not claude_cli_exhausted,
                    f"{tier_label} · 前端视觉/交互调试首选官方 Claude Fable 5.2 (high)，Fast 关",
                ),
                (
                    PROVIDER_CLAUDE_AGY,
                    "claude-opus-5-5",
                    "high",
                    claude_ok,
                    False,
                    f"{tier_label} · 官方 Claude CLI 未就绪/偏紧 → 切至 Google 池 Claude Opus 5.5 (high)，Fast 关",
                ),
                (
                    PROVIDER_GEMINI_AGY,
                    "gemini-4-carbon",
                    "high",
                    gemini_ok,
                    False,
                    f"{tier_label} · Claude 不可用/偏紧 → 动用富余 Gemini 4 Carbon (high) 会诊，Fast 关",
                ),
                (
                    PROVIDER_CODEX,
                    "gpt-6.2-astra",
                    "high",
                    codex_healthy,
                    not codex_exhausted,
                    f"{tier_label} · Claude 不可用 → 回退 GPT-6.2 Astra (high)，Fast 关",
                ),
            ]
        provider, model, effort, reason, independent_ok = _pick_audit(cands)
        if not independent_ok:
            provider, model, effort = PROVIDER_CODEX, "gpt-6.2-astra", "high"
            reason = f"{tier_label} · 无可用独立异族会诊引擎，建议人工复核或在主对话 Neon 直接排查，Fast 关"
            advisory = (
                f"原前端改动包含 {', '.join(authors)}，所有独立异族引擎当前均不可用/已见底；"
                "禁止同族自审，请人工复核关键交互。"
            )

    else:  # heavy_impl
        sandbox = "workspace-write"
        provider = PROVIDER_CODEX
        model = "gpt-6.2-astra"
        effort = "high"
        if codex_tight:
            extra = "，也可在审批卡切到官方 Claude Fable 5.2" if claude_cli_ok else ""
            reason = (
                f"{tier_label} · {codex_brief}偏紧 → 仍选 GPT-6.2 Astra (high, Fast 关)；"
                f"建议优先由主对话 Gemini 4 Neon 本地落地后再派异族只读审查{extra}"
            )
            advisory = (
                "Codex 额度已见底/偏紧，重活实操优先由主对话 Gemini 4 Neon 本地完成（消耗富余 Google 池且零目录冲突"
                + ("，或切官方 Claude Fable 5.2" if claude_cli_ok else "")
                + "），再派异族模型只读审查。"
            )
        else:
            reason = f"{tier_label} · 选用 GPT-6.2 Astra (high, workspace-write)，Fast 关"

    if assumed_gemini_author:
        assumed_note = "未显式提供 authored_by，保守按主对话 gemini 处理（已排除 Carbon 防自审）。"
        advisory = f"{assumed_note} {advisory}".strip() if advisory else assumed_note

    clear_resume = bool(resume_session_id and resume_provider and resume_provider != provider)
    quota_parts = [codex_brief, claude_brief]
    if claude_cli_available or (isinstance(claude_cli_quota, dict) and claude_cli_quota.get("available")):
        quota_parts.append(claude_cli_brief)
    if gemini_available or (isinstance(gemini_quota, dict) and gemini_quota.get("available")):
        quota_parts.append(gemini_brief)

    return dict(
        task_tier=tier,
        task_tier_label=tier_label,
        authored_by=author_str,
        authored_families=list(authors),
        requires_independent_review=requires_independent,
        independent_reviewer_available=independent_ok,
        provider=provider,
        model=model,
        effort=effort,
        sandbox=sandbox,
        fast_mode=False,
        clear_resume=clear_resume,
        routing_reason=reason,
        advisory=advisory,
        quota_summary=" | ".join(quota_parts),
        codex_tight=codex_tight,
        claude_available=claude_ok,
        claude_cli_available=claude_cli_ok,
        gemini_available=gemini_ok,
        gemini_guard_reason=gem_guard_reason,
        gemini_weekly_floor=gem_guard_info["weekly_floor"],
    )
