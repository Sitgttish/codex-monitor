"""Antigravity stdio MCP server for the dual-engine Codex + Claude (agy) monitor."""

import argparse
import asyncio
import json
import os
import shlex
import sys
from pathlib import Path

from mcp import types
from mcp.server.fastmcp import FastMCP

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.claude_agy import (
    PROVIDER_CLAUDE_AGY,
    PROVIDER_CODEX,
    agy_available,
    normalize_provider,
    provider_display_name,
)
from server.events import clip
from server.routing import normalize_task_tier, recommend_route
from server.runner import Runner
from server.store import Store, pick
from server.updater import check_for_update, install_update

ROOT = Path(__file__).resolve().parents[1]
URI = "ui://codex-monitor/app.html"
INLINE_URI = "ui://codex-monitor/inline.html"
OFFER_URI = "ui://codex-monitor/offer.html"
MIME = "text/html;profile=mcp-app"
APP = {"ui": {"visibility": ["app"]}}
INLINE = {"ui": {"resourceUri": INLINE_URI}}
OFFER = {"ui": {"resourceUri": OFFER_URI}}
OPEN = {
    "ui": {"resourceUri": URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Codex Monitor"},
            {"type": "global", "title": "Codex Monitor"},
        ]
    },
}


def result(data, message):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], structuredContent=data
    )


def transition(rec):
    data = pick(
        rec,
        "dispatch_id provider status thread_id model resolved_model effort sandbox fast_mode pid approved_at started_at finished_at exit_code output_file events_file stderr_file reject_reason error_message failure_reason warnings".split(),
    )
    return result(data, f"{rec['dispatch_id']}: {rec['status']}")


def create_server(store=None):
    store = store or Store()
    runner = Runner(store)
    mcp = FastMCP("Codex Monitor")

    @mcp.resource(URI, name="Codex Monitor", mime_type=MIME, meta={"ui": {"prefersBorder": False}})
    def monitor_html() -> str:
        return Path(os.getenv("CODEX_MONITOR_HTML") or ROOT / "ui/app.html").read_text(encoding="utf-8")

    @mcp.resource(
        INLINE_URI,
        name="Codex Monitor Inline Approval",
        mime_type=MIME,
        meta={"ui": {"prefersBorder": False}},
    )
    def inline_html() -> str:
        html = Path(os.getenv("CODEX_MONITOR_HTML") or ROOT / "ui/app.html").read_text(encoding="utf-8")
        if "<html" in html and "data-boot-surface=" not in html:
            return html.replace("<html", '<html data-boot-surface="inline"', 1)
        return html

    @mcp.resource(
        OFFER_URI,
        name="Codex Monitor Dispatch Offer",
        mime_type=MIME,
        meta={"ui": {"prefersBorder": False}},
    )
    def offer_html() -> str:
        html = Path(os.getenv("CODEX_MONITOR_HTML") or ROOT / "ui/app.html").read_text(encoding="utf-8")
        if "<html" in html and "data-boot-surface=" not in html:
            return html.replace("<html", '<html data-boot-surface="offer"', 1)
        return html

    @mcp.tool(meta=OPEN, title="Open Codex Monitor")
    def open_codex_monitor(
        dispatch_id: str | None = None,
        thread_id: str | None = None,
        provider: str | None = None,
    ) -> types.CallToolResult:
        """Open the Gemini dispatch monitor, optionally focusing a dispatch or Codex/Claude thread."""
        runner.reconcile_running()
        idx = store.index()
        prov = normalize_provider(provider) if provider is not None else None
        if dispatch_id is not None and dispatch_id not in idx["records"]:
            raise ValueError("Gemini dispatch not found")
        thread_key = None
        if thread_id is not None:
            if prov is not None:
                if thread_id not in idx["threads_by_provider"].get(prov, set()):
                    raise ValueError("Gemini thread not found")
                thread_key = idx["aliases"].get(("thread", prov, thread_id))
            else:
                if thread_id in idx["threads"]:
                    thread_key = idx["aliases"].get(("thread", PROVIDER_CODEX, thread_id))
                elif thread_id in idx["threads_by_provider"].get(PROVIDER_CLAUDE_AGY, set()):
                    thread_key = idx["aliases"].get(("thread", PROVIDER_CLAUDE_AGY, thread_id))
                else:
                    raise ValueError("Gemini thread not found")
        dispatch_key = idx["aliases"].get(dispatch_id) if dispatch_id else None
        if dispatch_id and thread_id and dispatch_key != thread_key:
            raise ValueError("Dispatch and thread refer to different sessions")
        key = dispatch_key or thread_key
        state = store.list_state(key)
        if not key:
            key = next((p["session_key"] for p in state["pending_dispatches"]), None)
            if not key and state["projects"]:
                key = state["projects"][0]["sessions"][0]["session_key"]
        return result(
            dict(
                list_state=state,
                selected_session_key=key,
                selected_dispatch_id=dispatch_id,
                selected_thread_id=thread_id,
            ),
            f"Codex Monitor: {state['total_sessions']} Gemini sessions, {state['pending_count']} pending, {state['running_count']} running.",
        )

    def _resolve_resume_provider(resume_session_id: str | None) -> str | None:
        if not resume_session_id:
            return None
        idx = store.index()
        if resume_session_id in idx["threads_by_provider"].get(PROVIDER_CLAUDE_AGY, set()):
            return PROVIDER_CLAUDE_AGY
        if resume_session_id in idx["threads_by_provider"].get(PROVIDER_CODEX, set()):
            return PROVIDER_CODEX
        return None

    @mcp.tool(title="Recommend Dispatch Route")
    def recommend_dispatch_route(
        task_tier: str = "routine_audit",
        resume_session_id: str | None = None,
    ) -> types.CallToolResult:
        """Read live cached Codex + Google Claude quota and return the recommended engine/model/effort (0 quota)."""
        codex_q = store.quota.read_cached_or_rollout()
        claude_q = store.claude_quota.read_cached()
        route = recommend_route(
            task_tier,
            codex_quota=codex_q,
            claude_quota=claude_q,
            claude_available=agy_available(),
            resume_session_id=resume_session_id,
            resume_provider=_resolve_resume_provider(resume_session_id),
        )
        return result(route, json.dumps(route, ensure_ascii=False))

    @mcp.tool(meta=OFFER, title="Offer Dispatch Prompt")
    def offer_dispatch_prompt(
        summary: str,
        task_tier: str = "routine_audit",
        work_dir: str = "",
        resume_session_id: str | None = None,
        context_hint: str = "",
    ) -> types.CallToolResult:
        """Render a compact, non-blocking inline ✓ / ✕ confirmation bar in chat (0 quota, no disk writes).

        The user can freely keep chatting and ask follow-up questions before clicking ✓ (pop approval card)
        or ✕ (skip this round). Always end the turn immediately after calling this tool so the mini-bar stays visible.
        """
        codex_q = store.quota.read_cached_or_rollout()
        claude_q = store.claude_quota.read_cached()
        route = recommend_route(
            task_tier,
            codex_quota=codex_q,
            claude_quota=claude_q,
            claude_available=agy_available(),
            resume_session_id=resume_session_id,
            resume_provider=_resolve_resume_provider(resume_session_id),
        )
        payload = dict(
            surface="offer",
            summary=clip(summary, 320),
            work_dir=clip(work_dir, 256),
            resume_session_id=None if route["clear_resume"] else resume_session_id,
            context_hint=clip(context_hint, 200),
            **route,
        )
        return result(
            payload,
            f"Non-blocking dispatch offer bar rendered ({route['task_tier_label']} -> "
            f"{provider_display_name(route['provider'])} / {route['model']} / {route['effort']}). "
            "End this turn immediately without extra trailing tool calls so the ✓ / ✕ bar stays visible.",
        )

    @mcp.tool(meta=INLINE, title="Propose Codex Dispatch")
    def propose_codex_dispatch(
        objective: str,
        prompt: str,
        work_dir: str,
        model: str = "gpt-6-astra",
        effort: str = "high",
        sandbox: str = "read-only",
        context_summary: str = "",
        context_files: list[str] | None = None,
        resume_session_id: str | None = None,
        gemini_model: str = "Gemini 4 Neon",
        human_summary: str = "",
        source_conversation: str | None = None,
        fast_mode: bool = False,
        provider: str = PROVIDER_CODEX,
        task_tier: str | None = None,
        routing_reason: str = "",
    ) -> types.CallToolResult:
        """Prepare a 0-quota proposal for explicit user approval in Codex Monitor.

        Supports `provider="codex"` (default, OpenAI GPT-6 via ChatGPT Pro),
        `provider="claude_agy"` (Claude Opus 5.5 / Sonnet 5.5 via Google subscription
        `agy` CLI), or quota-aware auto-routing via `task_tier`
        (`routine_audit` | `closure_reaudit` | `heavy_impl` | `final_signoff`) with
        `provider="auto"` or `model="auto"` (or schema defaults).
        """
        norm_tier = normalize_task_tier(task_tier)
        eff_provider = provider
        eff_model = model
        eff_effort = effort
        eff_sandbox = sandbox
        eff_fast = fast_mode
        eff_resume = resume_session_id
        eff_reason = routing_reason

        if norm_tier is not None:
            codex_q = store.quota.read_cached_or_rollout()
            claude_q = store.claude_quota.read_cached()
            route = recommend_route(
                norm_tier,
                codex_quota=codex_q,
                claude_quota=claude_q,
                claude_available=agy_available(),
                resume_session_id=resume_session_id,
                resume_provider=_resolve_resume_provider(resume_session_id),
            )
            wants_auto = (
                str(provider).strip().lower() == "auto"
                or str(model).strip().lower() == "auto"
                or (provider == PROVIDER_CODEX and model == "gpt-6-astra")
            )
            if wants_auto:
                eff_provider = route["provider"]
                eff_model = route["model"]
                eff_effort = route["effort"]
                eff_sandbox = route["sandbox"] if sandbox == "read-only" else sandbox
                eff_fast = False if not fast_mode else (fast_mode if eff_provider == PROVIDER_CODEX else False)
                if route["clear_resume"]:
                    eff_resume = None
            if not eff_reason:
                eff_reason = route["routing_reason"]

        rec = store.propose(
            objective,
            prompt,
            work_dir,
            eff_model,
            eff_effort,
            eff_sandbox,
            context_summary,
            context_files,
            eff_resume,
            gemini_model,
            human_summary=human_summary,
            source_conversation=source_conversation,
            fast_mode=eff_fast,
            provider=eff_provider,
            task_tier=norm_tier,
            routing_reason=eff_reason,
        )
        ident = rec["dispatch_id"]
        prov = rec["provider"]
        session_key = store.index()["aliases"][ident]
        waiter_cmd = shlex.quote(str(ROOT / "bin/wait_dispatch.py"))
        return result(
            dict(
                dispatch_id=ident,
                provider=prov,
                model=rec["model"],
                effort=rec["effort"],
                fast_mode=rec["fast_mode"],
                task_tier=rec.get("task_tier"),
                routing_reason=rec.get("routing_reason", ""),
                session_key=session_key,
                status=rec["status"],
                surface="inline_approval",
                selected_dispatch_id=ident,
                selected_session_key=session_key,
            ),
            f"Proposal {ident} ({provider_display_name(prov)} / {rec['model']} / {rec['effort']}) is pending_approval and rendered as an inline approval card in chat. "
            "End this turn immediately without extra trailing tool calls so the inline card stays expanded "
            "and visible to the user. Once the user approves (or if you need background watching from global/WeChat), "
            f"run `python3 {waiter_cmd} {ident}` as a background task.",
        )

    @mcp.tool(title="Get Codex Dispatch Result")
    def get_codex_dispatch_result(dispatch_id: str) -> types.CallToolResult:
        """Read status, artifacts, usage and final reply for one Gemini dispatch."""
        runner.reconcile_running()
        rec = store.index()["records"].get(dispatch_id)
        if rec is None:
            raise ValueError("Gemini dispatch not found")
        data = pick(
            rec,
            """dispatch_id provider status thread_id work_dir model resolved_model effort sandbox fast_mode output_file events_file
                    command_count web_search_count file_change_count tool_count usage final_reply_truncated reject_reason error_message failure_reason warnings exit_code""".split(),
        )
        header = json.dumps(data, ensure_ascii=False)
        data["final_reply"] = rec["final_reply"]
        notice = (
            f"\n[NOTE: final_reply preview is truncated at 40 KiB; read the full report at {data['output_file']}.]\n"
            if data.get("final_reply_truncated") and data.get("output_file")
            else "\n"
        )
        followup_hint = ""
        has_denial_warning = any("受限动作" in str(w) for w in (data.get("warnings") or []))
        if data.get("status") == "completed" and not has_denial_warning:
            tid = data.get("thread_id") or ""
            wdir = data.get("work_dir") or ""
            prov = data.get("provider") or PROVIDER_CODEX
            prov_label = provider_display_name(prov)
            resume_note = (
                f"resuming {prov_label} thread_id={tid} only if its verified original work_dir matches {wdir}; otherwise start a fresh thread"
                if tid and wdir
                else "starting a fresh thread if needed"
            )
            followup_hint = (
                f"\n\n[WORKFLOW HINT: (model guidance only; raw report is in structuredContent.final_reply / output_file) "
                f"If you subsequently make substantive code/config edits based on this {prov_label} result, once local tests pass, "
                f"proactively ask the user in one concise closing line whether to pop a follow-up read-only {prov_label} verification "
                f"card ({resume_note}). Skip if changes are purely cosmetic/docs, if this round already converged with 0 blockers, "
                f"or if the user opted out.]"
            )
        return result(data, header + notice + "\n" + data["final_reply"] + followup_hint)

    @mcp.tool(title="List Codex Dispatches")
    def list_codex_dispatches(limit: int = 20) -> types.CallToolResult:
        """List recent Gemini dispatches in descending update order."""
        runner.reconcile_running()
        rows = sorted(store.index()["records"].values(), key=lambda r: r["updated_at"], reverse=True)
        summaries = []
        for row in rows[: max(0, min(100, limit))]:
            item = pick(row, ("dispatch_id", "provider", "status", "project_name", "model", "updated_at", "objective"))
            item["objective"] = clip(item["objective"], 240)
            summaries.append(item)
        return result(dict(dispatches=summaries), json.dumps(summaries, ensure_ascii=False))

    @mcp.tool(meta=APP)
    def app_get_fingerprint() -> types.CallToolResult:
        runner.reconcile_running()
        return result(store.fingerprint(), "Dispatch fingerprint")

    @mcp.tool(meta=APP)
    def app_list_state() -> types.CallToolResult:
        runner.reconcile_running()
        return result(store.list_state(), "Gemini dispatch list")

    @mcp.tool(meta=APP)
    def app_get_quota(provider: str | None = None) -> types.CallToolResult:
        if provider is None:
            codex_snap = store.quota.read_cached_or_rollout()
            return result(codex_snap, json.dumps(codex_snap, ensure_ascii=False))
        codex_snap = store.quota.read_cached_or_rollout()
        claude_snap = store.claude_quota.read_cached()
        by_provider = {PROVIDER_CODEX: codex_snap, PROVIDER_CLAUDE_AGY: claude_snap}
        if provider == PROVIDER_CLAUDE_AGY:
            payload = dict(claude_snap, quota_by_provider=by_provider)
        elif provider in (PROVIDER_CODEX, "all"):
            payload = dict(codex_snap, quota_by_provider=by_provider)
        else:
            raise ValueError(f"Unsupported quota provider: {provider!r}")
        return result(payload, json.dumps(payload, ensure_ascii=False))

    @mcp.tool(meta=APP)
    async def app_refresh_quota(provider: str | None = None) -> types.CallToolResult:
        if provider is None:
            codex_snap = await asyncio.to_thread(store.quota.refresh_live)
            return result(codex_snap, json.dumps(codex_snap, ensure_ascii=False))
        if provider == PROVIDER_CLAUDE_AGY:
            claude_snap = await asyncio.to_thread(store.claude_quota.refresh_live)
            codex_snap = store.quota.read_cached_or_rollout()
            by_provider = {PROVIDER_CODEX: codex_snap, PROVIDER_CLAUDE_AGY: claude_snap}
            payload = dict(claude_snap, quota_by_provider=by_provider)
        elif provider == "all":
            codex_snap, claude_snap = await asyncio.gather(
                asyncio.to_thread(store.quota.refresh_live),
                asyncio.to_thread(store.claude_quota.refresh_live),
            )
            by_provider = {PROVIDER_CODEX: codex_snap, PROVIDER_CLAUDE_AGY: claude_snap}
            payload = dict(codex_snap, quota_by_provider=by_provider)
        elif provider == PROVIDER_CODEX:
            codex_snap = await asyncio.to_thread(store.quota.refresh_live)
            claude_snap = store.claude_quota.read_cached()
            by_provider = {PROVIDER_CODEX: codex_snap, PROVIDER_CLAUDE_AGY: claude_snap}
            payload = dict(codex_snap, quota_by_provider=by_provider)
        else:
            raise ValueError(f"Unsupported quota provider: {provider!r}")
        return result(payload, json.dumps(payload, ensure_ascii=False))

    @mcp.tool(meta=APP)
    def app_get_session(session_key: str) -> types.CallToolResult:
        runner.reconcile_running()
        return result(store.detail(session_key), "Gemini session detail")

    @mcp.tool(meta=APP)
    async def app_approve_dispatch(
        dispatch_id: str,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str | None = None,
        fast_mode: bool | None = None,
        provider: str | None = None,
    ) -> types.CallToolResult:
        return transition(
            await asyncio.to_thread(runner.approve, dispatch_id, model, effort, sandbox, fast_mode, provider)
        )

    @mcp.tool(meta=APP)
    def app_reject_dispatch(dispatch_id: str, reason: str = "") -> types.CallToolResult:
        return transition(runner.reject(dispatch_id, reason))

    @mcp.tool(meta=APP)
    async def app_cancel_dispatch(dispatch_id: str) -> types.CallToolResult:
        return transition(await asyncio.to_thread(runner.cancel, dispatch_id))

    @mcp.tool(meta=APP)
    def app_get_preferences() -> types.CallToolResult:
        return result(store.preferences(), "Monitor preferences")

    @mcp.tool(meta=APP)
    def app_save_preferences(
        auto_follow: bool | None = None, theme_override: str | None = None
    ) -> types.CallToolResult:
        return result(store.save_preferences(auto_follow, theme_override), "Preferences saved")

    @mcp.tool(meta=APP)
    async def app_check_update(force: bool = False) -> types.CallToolResult:
        info = await asyncio.to_thread(check_for_update, ROOT, store.data_dir, force=bool(force))
        return result(info, json.dumps(info, ensure_ascii=False))

    @mcp.tool(meta=APP)
    async def app_install_update() -> types.CallToolResult:
        res = await asyncio.to_thread(install_update, ROOT, store.data_dir)
        return result(res, res["message"])

    return mcp


def main():
    if os.getenv("CODEX_MONITOR_CHILD") == "1":
        return
    parser = argparse.ArgumentParser(description="Codex Monitor MCP server")
    parser.add_argument("--log-dir")
    parser.add_argument("--sessions-dir")
    parser.add_argument("--data-dir")
    args = parser.parse_args()
    create_server(Store(args.log_dir, args.sessions_dir, args.data_dir)).run()


if __name__ == "__main__":
    main()
