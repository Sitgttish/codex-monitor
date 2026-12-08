import { App, applyDocumentTheme, applyHostStyleVariables } from '@modelcontextprotocol/ext-apps';
import { z } from 'zod';
import { MonitorView } from './render';
import type {
  DispatchProvider,
  FingerprintState,
  InlineState,
  MonitorListState,
  NoticeBanner,
  OfferPayload,
  Preferences,
  QuotaSnapshot,
  SessionDetail,
  SurfaceMode,
  UpdateInfo,
} from './types';

const app = new App({ name: 'Codex Monitor', version: '1.0.0' }, {});
const systemTheme = matchMedia('(prefers-color-scheme: dark)');
let prefs: Preferences = { auto_follow: true, theme_override: 'system' };
let list: MonitorListState | undefined;
let selected: string | null = null;
let dispatch: string | null = null;
let inputTarget: { thread: string | null; dispatch: string | null } | null = null;
let detail: SessionDetail | null = null;
let quota: QuotaSnapshot | null = null;
let claudeQuota: QuotaSnapshot | null = null;
let geminiQuota: QuotaSnapshot | null = null;
let claudeCliQuota: QuotaSnapshot | null = null;
let quotaRevision = 0;
let claudeQuotaRevision = 0;
let geminiQuotaRevision = 0;
let claudeCliQuotaRevision = 0;
let quotaLoading = false;
let claudeQuotaLoading = false;
let geminiQuotaLoading = false;
let claudeCliQuotaLoading = false;
let listSampleTime = 0;
let rendered = '';
let fingerprint = '';
let ready = false;
let revision = 0;
let busy = 0;
let queue: Promise<void> = Promise.resolve();
const bootSurface = document.documentElement.dataset.bootSurface;
const bootInline = bootSurface === 'inline';
const bootOffer = bootSurface === 'offer';
let isInlineApproval = bootInline;
let isOfferSurface = bootOffer;
let inlineDispatchId: string | null = null;
let inlineState: InlineState = 'loading';
let inlineMessage = bootInline ? '正在准备待审批派单卡片...' : '';
let boundDispatchId: string | null = null;
let boundSessionKey: string | null = null;
let disposed = false;
const TERMINAL_STATUSES = new Set(['completed', 'rejected', 'failed', 'cancelled']);

function engineLabel(provider?: DispatchProvider | null): string {
  if (provider === 'gemini_agy') return 'Gemini';
  if (provider === 'claude_cli') return 'Claude Code';
  if (provider === 'claude_agy') return 'Claude';
  return 'Codex';
}

function syncSurface() {
  const canNotify = Boolean(app.getHostCapabilities()?.message);
  const surface: SurfaceMode = isOfferSurface
    ? 'offer'
    : isInlineApproval
      ? 'inline'
      : canNotify
        ? 'pane'
        : 'global';
  document.documentElement.dataset.surface = surface;
  view.setSurfaceInfo({
    surface,
    canNotifyConversation: canNotify,
    inlineDispatchId,
    inlineState,
    inlineMessage,
    boundDispatchId,
    boundSessionKey,
  });
}

function canAutoNotifyDispatch(dispatchId: string, actedSessionKey: string | null): boolean {
  if (!app.getHostCapabilities()?.message) return false;
  if (isInlineApproval) return Boolean(inlineDispatchId && dispatchId === inlineDispatchId);
  if (boundDispatchId) return dispatchId === boundDispatchId;
  if (boundSessionKey) return Boolean(actedSessionKey && actedSessionKey === boundSessionKey);
  // An unbound pane (opened via open_codex_monitor({})) cannot verify which chat owns this dispatch.
  return false;
}

function stopInlinePolling() {
  if (timer !== undefined) {
    window.clearInterval(timer);
    timer = undefined;
  }
}

function stopQuotaPolling() {
  if (quotaTimer !== undefined) {
    window.clearInterval(quotaTimer);
    quotaTimer = undefined;
  }
}

// Serialize dispatch updates and polling. Quota calibration runs independently.
function run(action: () => Promise<void>): Promise<void> {
  busy++;
  const job = queue.then(action).catch((e: unknown) => {
    view.showToast(e instanceof Error ? e.message : String(e));
    view.setSyncStatus('offline');
  }).finally(() => { busy--; });
  queue = job;
  return job;
}

async function call<T>(name: string, args: Record<string, unknown> = {}): Promise<T> {
  const res = await app.callServerTool({ name, arguments: args });
  if (res.isError || !res.structuredContent) {
    const block = res.content.find(b => b.type === 'text');
    throw new Error(block?.type === 'text' ? block.text : `工具调用失败 ${name}`);
  }
  return res.structuredContent as T;
}

function applyTheme() {
  const ctx = app.getHostContext();
  const hostTheme = ctx?.theme ?? (systemTheme.matches ? 'dark' : 'light');
  const theme = prefs.theme_override === 'system' ? hostTheme : prefs.theme_override;
  const useHostPalette = prefs.theme_override === 'system' || prefs.theme_override === ctx?.theme;

  document.documentElement.dataset.themeSource = useHostPalette ? 'host' : 'manual';
  if (useHostPalette && ctx?.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  } else {
    const style = document.documentElement.style;
    for (let i = style.length - 1; i >= 0; i--) {
      const prop = style.item(i);
      if (prop.startsWith('--color-')) style.removeProperty(prop);
    }
    const hostFont = ctx?.styles?.variables?.['--font-sans'];
    if (hostFont) style.setProperty('--font-sans', hostFont);
  }
  applyDocumentTheme(theme);
  view.setTheme(theme);
}

function target(key: string | null, id: string | null) {
  selected = key;
  dispatch = id;
  revision++;
}

function mergedQuotaByProvider(): Partial<Record<DispatchProvider, QuotaSnapshot>> {
  const map: Partial<Record<DispatchProvider, QuotaSnapshot>> = {};
  if (quota) map.codex = quota;
  if (claudeQuota) map.claude_agy = claudeQuota;
  if (geminiQuota) map.gemini_agy = geminiQuota;
  if (claudeCliQuota) map.claude_cli = claudeCliQuota;
  return map;
}

function renderList() {
  if (!list) return;
  const delta = view.getViewMode() === 'overview' && list.running_count
    ? (performance.now() - listSampleTime) / 1000 : 0;
  const projects = delta ? list.projects.map(project => ({
    ...project,
    sessions: project.sessions.map(session => session.status === 'running' && session.elapsed_seconds != null
      ? { ...session, elapsed_seconds: session.elapsed_seconds + delta } : session),
  })) : list.projects;
  view.setListState({ ...list, projects, quota, quota_by_provider: mergedQuotaByProvider() }, selected);
}

async function refresh(initial?: MonitorListState, focus = false) {
  const version = revision;
  const quotaVersion = quotaRevision;
  const claudeVersion = claudeQuotaRevision;
  const geminiVersion = geminiQuotaRevision;
  const claudeCliVersion = claudeCliQuotaRevision;
  const state = initial ?? await call<MonitorListState>('app_list_state');
  const sampleTime = initial && initial === list ? listSampleTime : performance.now();
  if (version !== revision || disposed) return;
  const sessions = state.projects.flatMap(p => p.sessions);
  let key: string | null = null;
  let request: string | null = null;
  if (isInlineApproval) {
    // Inline cards must never fall back to another dispatch before their exact ID resolves.
    key = inlineState === 'ready' ? selected : null;
    request = inlineState === 'ready' ? inlineDispatchId : null;
  } else {
    key = selected ?? state.pending_dispatches[0]?.session_key ?? sessions[0]?.session_key ?? null;
    request = dispatch ?? key;
  }
  let session: SessionDetail | null = null;
  let detailFailed = false;
  if (request && view.getViewMode() === 'detail') {
    try {
      session = await call<SessionDetail>('app_get_session', { session_key: request });
    } catch (err) {
      if (isInlineApproval) {
        session = null;
        detailFailed = true;
      } else {
        if (state.projects.some(p => p.sessions.some(s => s.session_key === key))) throw err;
        // A removed dispatch should not leave the panel permanently offline.
        if (version !== revision || disposed) return;
        const fallback = sessions[0]?.session_key;
        if (fallback) session = await call<SessionDetail>('app_get_session', { session_key: fallback });
      }
    }
  }
  if (version !== revision || disposed) return;
  list = state;
  listSampleTime = sampleTime;
  const snapshot = state.quota ?? state.quota_by_provider?.codex ?? null;
  if (quotaVersion === quotaRevision && snapshot && (!quota?.captured_at
    || (snapshot.captured_at && Date.parse(snapshot.captured_at) >= Date.parse(quota.captured_at)))) {
    quota = snapshot;
  }
  const cSnap = state.quota_by_provider?.claude_agy ?? null;
  if (claudeVersion === claudeQuotaRevision && cSnap && (!claudeQuota?.captured_at || !cSnap.available
    || (cSnap.captured_at && Date.parse(cSnap.captured_at) >= Date.parse(claudeQuota.captured_at)))) {
    claudeQuota = cSnap;
  }
  const gSnap = state.quota_by_provider?.gemini_agy ?? null;
  if (geminiVersion === geminiQuotaRevision && gSnap && (!geminiQuota?.captured_at || !gSnap.available
    || (gSnap.captured_at && Date.parse(gSnap.captured_at) >= Date.parse(geminiQuota.captured_at)))) {
    geminiQuota = gSnap;
  }
  const cliSnap = state.quota_by_provider?.claude_cli ?? null;
  if (claudeCliVersion === claudeCliQuotaRevision && cliSnap && (!claudeCliQuota?.captured_at || !cliSnap.available
    || (cliSnap.captured_at && Date.parse(cliSnap.captured_at) >= Date.parse(claudeCliQuota.captured_at)))) {
    claudeCliQuota = cliSnap;
  }
  selected = session?.session_key ?? key;
  renderList();
  const serialized = JSON.stringify(session);
  if (rendered !== serialized || focus) {
    detail = session;
    view.setSessionDetail(session, prefs.auto_follow);
    rendered = serialized;
  }
  if (isInlineApproval && inlineDispatchId && session) {
    const ownRound = session.rounds.find(r => r.dispatch_id === inlineDispatchId);
    if (ownRound && TERMINAL_STATUSES.has(ownRound.status)) {
      stopInlinePolling();
    }
  }
  const focusId = isInlineApproval ? null : (dispatch ?? session?.rounds.at(-1)?.dispatch_id);
  if (!isInlineApproval && focus && focusId) {
    const card = document.querySelector<HTMLElement>(`.cm-round[data-dispatch-id="${CSS.escape(focusId)}"], .cm-approval-card[data-dispatch-id="${CSS.escape(focusId)}"]`);
    if (card) {
      card.tabIndex = -1;
      card.focus({ preventScroll: true });
      card.scrollIntoView({ block: 'start' });
    }
  }
  if (detailFailed) {
    fingerprint = '';
    view.setSyncStatus('offline');
  } else {
    fingerprint = state.fingerprint;
    view.setSyncStatus('live');
  }
}

function setQuota(snapshot: QuotaSnapshot, provider: DispatchProvider = 'codex') {
  if (provider === 'claude_agy') {
    claudeQuota = snapshot;
    claudeQuotaRevision++;
    view.setProviderQuota('claude_agy', snapshot);
  } else if (provider === 'gemini_agy') {
    geminiQuota = snapshot;
    geminiQuotaRevision++;
    view.setProviderQuota('gemini_agy', snapshot);
  } else if (provider === 'claude_cli') {
    claudeCliQuota = snapshot;
    claudeCliQuotaRevision++;
    view.setProviderQuota('claude_cli', snapshot);
  } else {
    quota = snapshot;
    quotaRevision++;
    view.setQuota(snapshot);
  }
  if (snapshot.quota_by_provider) {
    if (provider !== 'codex' && snapshot.quota_by_provider.codex) {
      quota = snapshot.quota_by_provider.codex;
      quotaRevision++;
      view.setQuota(quota);
    }
    if (provider !== 'claude_agy' && snapshot.quota_by_provider.claude_agy) {
      claudeQuota = snapshot.quota_by_provider.claude_agy;
      claudeQuotaRevision++;
      view.setProviderQuota('claude_agy', claudeQuota);
    }
    if (provider !== 'gemini_agy' && snapshot.quota_by_provider.gemini_agy) {
      geminiQuota = snapshot.quota_by_provider.gemini_agy;
      geminiQuotaRevision++;
      view.setProviderQuota('gemini_agy', geminiQuota);
    }
    if (provider !== 'claude_cli' && snapshot.quota_by_provider.claude_cli) {
      claudeCliQuota = snapshot.quota_by_provider.claude_cli;
      claudeCliQuotaRevision++;
      view.setProviderQuota('claude_cli', claudeCliQuota);
    }
  }
}

async function refreshQuota(manual: boolean, provider?: DispatchProvider | 'all') {
  if (!ready) return;
  if (provider === 'claude_agy') {
    if (claudeQuotaLoading) return;
    claudeQuotaLoading = true;
    view.setProviderQuotaLoading('claude_agy', true);
    try {
      const snapshot = await call<QuotaSnapshot>('app_refresh_quota', { provider: 'claude_agy' });
      if (!ready) return;
      setQuota(snapshot, 'claude_agy');
      if (manual) {
        const toast = !snapshot.error ? 'Claude 额度已实时校准'
          : snapshot.available ? '已显示可用 Claude 额度，校准或缓存未完成' : '暂时无法获取 Claude 额度';
        view.showToast(toast);
      }
    } catch {
      if (ready && manual) view.showToast('暂时无法校准 Claude 额度');
    } finally {
      claudeQuotaLoading = false;
      if (ready) view.setProviderQuotaLoading('claude_agy', false);
    }
    return;
  }
  if (provider === 'gemini_agy') {
    if (geminiQuotaLoading) return;
    geminiQuotaLoading = true;
    view.setProviderQuotaLoading('gemini_agy', true);
    try {
      const snapshot = await call<QuotaSnapshot>('app_refresh_quota', { provider: 'gemini_agy' });
      if (!ready) return;
      setQuota(snapshot, 'gemini_agy');
      if (manual) {
        const toast = !snapshot.error ? 'Gemini 额度已实时校准'
          : snapshot.available ? '已显示可用 Gemini 额度，校准或缓存未完成' : '暂时无法获取 Gemini 额度';
        view.showToast(toast);
      }
    } catch {
      if (ready && manual) view.showToast('暂时无法校准 Gemini 额度');
    } finally {
      geminiQuotaLoading = false;
      if (ready) view.setProviderQuotaLoading('gemini_agy', false);
    }
    return;
  }
  if (provider === 'claude_cli') {
    if (claudeCliQuotaLoading) return;
    claudeCliQuotaLoading = true;
    view.setProviderQuotaLoading('claude_cli', true);
    try {
      const snapshot = await call<QuotaSnapshot>('app_refresh_quota', { provider: 'claude_cli' });
      if (!ready) return;
      setQuota(snapshot, 'claude_cli');
      if (manual) {
        const toast = snapshot.error
          ? snapshot.error
          : snapshot.available
            ? '官方 Claude Code 额度与登录状态已校验'
            : (snapshot.note || '官方 Claude Code 额度与登录状态已校验');
        view.showToast(toast, 3600);
      }
    } catch {
      if (ready && manual) view.showToast('暂时无法校验官方 Claude CLI 登录状态');
    } finally {
      claudeCliQuotaLoading = false;
      if (ready) view.setProviderQuotaLoading('claude_cli', false);
    }
    return;
  }

  if (quotaLoading) return;
  quotaLoading = true;
  view.setQuotaLoading(true);
  try {
    const args = provider ? { provider } : {};
    const snapshot = await call<QuotaSnapshot>('app_refresh_quota', args);
    if (!ready) return;
    setQuota(snapshot, 'codex');
    if (manual) {
      const toast = !snapshot.error ? '额度已实时校准'
        : snapshot.available ? '已显示可用额度，校准或缓存未完成' : '暂时无法获取额度';
      view.showToast(toast);
    }
  } catch {
    if (ready && manual) view.showToast('暂时无法校准额度');
  } finally {
    quotaLoading = false;
    if (ready) view.setQuotaLoading(false);
  }
}

async function refreshAfterAction() {
  try {
    await refresh();
  } catch {
    fingerprint = '';  // Retry on the next poll, even after a successful mutation.
    view.setSyncStatus('offline');
  }
}

async function message(text: string, fallback?: NoticeBanner) {
  try {
    const res = await app.sendMessage({ role: 'user', content: [{ type: 'text', text }] });
    if (res.isError) throw new Error();
    return true;
  } catch {
    view.showToast('操作已保存，未能通知 Gemini，请回到对话查看。', 4200);
    if (fallback) view.setNoticeBanner(fallback);
    return false;
  }
}

async function savePrefs(change: Partial<Preferences>) {
  try {
    prefs = await call<Preferences>('app_save_preferences', change);
  } finally {
    view.setAutoFollow(prefs.auto_follow);
    applyTheme();
  }
}

const view = new MonitorView(document.querySelector<HTMLElement>('#app')!, {
  onSelectSession(key, id) {
    target(key, id ?? null);
    void run(() => refresh(list, true));
  },
  onApprove: payload => {
    const { session_key: clickedSessionKey, provider: payloadProvider, ...serverArgs } = payload;
    const actedSessionKey = clickedSessionKey ?? detail?.session_key ?? selected;
    const provider: DispatchProvider = payloadProvider ?? detail?.provider ?? 'codex';
    const label = engineLabel(provider);
    const shouldNotify = canAutoNotifyDispatch(payload.dispatch_id, actedSessionKey);
    return run(async () => {
      if (isInlineApproval && payload.dispatch_id !== inlineDispatchId) {
        throw new Error('内联卡片尚未绑定到该派单，已阻止误审批');
      }
      await call('app_approve_dispatch', {
        ...serverArgs,
        provider,
        fast_mode: provider === 'codex' ? serverArgs.fast_mode : false,
      });
      await refreshAfterAction();
      const { dispatch_id, model, effort, sandbox, fast_mode } = serverArgs;
      const fastLabel = provider === 'codex' && fast_mode ? ' · Fast Mode' : '';
      const receipt = provider === 'gemini_agy'
        ? `我已在 Codex Monitor 批准 Gemini（Google 订阅）派单 ${dispatch_id}（模型 ${model} / ${effort} / ${sandbox}），Gemini 已开始后台执行。如尚未启动后台 waiter，请运行 wait_dispatch.py 等待完成并核验后用大白话汇总结果。`
        : provider === 'claude_cli'
          ? `我已在 Codex Monitor 批准 Claude Code（官方 CLI）派单 ${dispatch_id}（模型 ${model} / ${effort} / ${sandbox}），Claude Code 已开始后台执行。如尚未启动后台 waiter，请运行 wait_dispatch.py 等待完成并核验后用大白话汇总结果。`
          : provider === 'claude_agy'
            ? `我已在 Codex Monitor 批准 Claude（Google 订阅）派单 ${dispatch_id}（模型 ${model} / ${effort} / ${sandbox}），Claude 已开始后台执行。如尚未启动后台 waiter，请运行 wait_dispatch.py 等待完成并核验后用大白话汇总结果。`
            : `我已在 Codex Monitor 批准派单 ${dispatch_id}（模型 ${model} / ${effort} / ${sandbox}${fastLabel}），Codex 已开始后台执行。如尚未启动后台 waiter，请运行 wait_dispatch.py 等待完成并核验后用大白话汇总结果。`;
      if (shouldNotify) {
        view.showToast(`已批准，${label} 正在启动...`);
        await message(receipt, {
          dispatchId: dispatch_id,
          tone: 'warn',
          title: `已批准并启动 ${label}，但自动通知对话未送达`,
          detail: `${label} 已在后台执行。你可以点击右侧按钮复制回执发回对话，或等待后台监听自动汇总。`,
          copyText: receipt,
        });
      } else if (app.getHostCapabilities()?.message) {
        view.showToast(`已批准并启动 ${label}（未绑定目标对话，可复制回执）`, 4500);
        view.setNoticeBanner({
          dispatchId: dispatch_id,
          tone: 'success',
          title: `已批准并在后台启动 ${label}（未自动通知当前对话）`,
          detail: '该派单未绑定到当前对话（跨会话浏览或通用面板打开），为避免串台未自动发消息。可点右侧一键复制回执发回原对话。',
          copyText: receipt,
        });
      } else {
        view.showToast(`已批准并启动 ${label}（当前为全局视图，完成后可回到对话让 Gemini 汇总）`, 4800);
        view.setNoticeBanner({
          dispatchId: dispatch_id,
          tone: 'success',
          title: `已批准并在后台启动 ${label}（全局视图）`,
          detail: '全局视图不绑定具体对话，无法直接发消息。若原对话已挂后台自动监听，跑完后会自动唤醒汇总；若为旧对话，可点右侧一键复制回执发回原对话。',
          copyText: receipt,
        });
      }
    });
  },
  onReject: payload => {
    const { session_key: clickedSessionKey, provider: payloadProvider, ...serverArgs } = payload;
    const actedSessionKey = clickedSessionKey ?? detail?.session_key ?? selected;
    const provider: DispatchProvider = payloadProvider ?? detail?.provider ?? 'codex';
    const label = engineLabel(provider);
    const shouldNotify = canAutoNotifyDispatch(payload.dispatch_id, actedSessionKey);
    return run(async () => {
      if (isInlineApproval && payload.dispatch_id !== inlineDispatchId) {
        throw new Error('内联卡片尚未绑定到该派单，已阻止误操作');
      }
      await call('app_reject_dispatch', { ...serverArgs });
      await refreshAfterAction();
      const rejectReceipt = `我已在 Codex Monitor 拒绝派单 ${serverArgs.dispatch_id}。${serverArgs.reason ? '原因：' + serverArgs.reason : ''}`;
      if (shouldNotify) {
        view.showToast('已拒绝派单');
        await message(rejectReceipt, {
          dispatchId: serverArgs.dispatch_id,
          tone: 'warn',
          title: '已拒绝此派单，但自动通知对话未送达',
          detail: `未向 ${label} 发送请求。可点击右侧复制回执告知 Gemini。`,
          copyText: rejectReceipt,
        });
      } else if (app.getHostCapabilities()?.message) {
        view.showToast('已拒绝派单（未绑定目标对话，可复制回执）', 4200);
        view.setNoticeBanner({
          dispatchId: serverArgs.dispatch_id,
          tone: 'neutral',
          title: '已拒绝此派单（未自动通知当前对话）',
          detail: '该派单未绑定到当前对话，为避免串台未自动发消息。可点右侧复制回执告知原对话。',
          copyText: rejectReceipt,
        });
      } else {
        view.showToast('已拒绝派单', 4200);
        view.setNoticeBanner({
          dispatchId: serverArgs.dispatch_id,
          tone: 'neutral',
          title: '已拒绝此派单（全局视图）',
          detail: `未向 ${label} 发送请求。若原对话已挂后台监听，1 秒内会自动唤醒；若为旧对话，可点右侧复制回执告知 Gemini。`,
          copyText: rejectReceipt,
        });
      }
    });
  },
  onCancel: id => run(async () => {
    if (isInlineApproval && id !== inlineDispatchId) {
      throw new Error('内联卡片只能停止当前派单');
    }
    await call('app_cancel_dispatch', { dispatch_id: id });
    await refreshAfterAction();
    view.showToast('已发送停止信号');
  }),
  onToggleAutoFollow: enabled => { void run(() => savePrefs({ auto_follow: enabled })); },
  onToggleTheme: () => { void run(() => savePrefs({
    theme_override: document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark',
  })); },
  onRefresh: () => { void run(() => refresh()); },
  onRefreshQuota: provider => refreshQuota(true, provider),
  onViewModeChange(mode) {
    if (mode === 'overview') {
      renderList();
    } else {
      const version = revision;
      void run(async () => {
        if (version === revision && view.getViewMode() === 'detail') await refresh(list);
      });
    }
  },
  onOpenFile: filePath => { void run(async () => {
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(filePath) || filePath.includes('\0')) {
      view.showToast('已拦截无效文件路径');
      return;
    }
    const normalizeSegments = (raw: string): string => {
      const out: string[] = [];
      for (const seg of raw.split('/')) {
        if (!seg || seg === '.') continue;
        if (seg === '..') out.pop();
        else out.push(seg);
      }
      return '/' + out.join('/');
    };
    let absolute: string;
    if (filePath.startsWith('/')) {
      absolute = normalizeSegments(filePath);
    } else {
      const baseDir = detail?.work_dir ? normalizeSegments(detail.work_dir) : '';
      absolute = normalizeSegments(`${baseDir}/${filePath}`);
      if (baseDir && absolute !== baseDir && !absolute.startsWith(baseDir + '/')) {
        view.showToast('已拦截越出工作目录的相对路径');
        return;
      }
    }
    const request = { method: 'com.google.antigravity/toggle-aux-pane',
      params: { tabType: 'fileView', uri: 'file://' + encodeURI(absolute).replace(/#/g, '%23').replace(/\?/g, '%3F') } };
    try {
      // Antigravity extends the SDK's closed standard request union.
      const res = await app.request(request as Parameters<App['request']>[0], z.object({ isError: z.boolean().optional() }).passthrough());
      if (res.isError) throw new Error();
    } catch {
      view.showToast('当前视图无法打开此文件');
    }
  }); },
  onOpenExternalLink: url => { void run(async () => {
    if (!/^https?:\/\//i.test(url) || !app.getHostCapabilities()?.openLinks || (await app.openLink({ url })).isError) {
      view.showToast('当前视图无法打开链接');
    }
  }); },
  onCopyText: (text, label) => { void run(async () => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const area = document.createElement('textarea');
      area.value = text;
      document.body.append(area);
      try {
        area.select();
        if (!document.execCommand('copy')) throw new Error('当前视图无法复制');
      } finally { area.remove(); }
    }
    view.showToast(`已复制${label}`);
  }); },
  onOfferAccept: async offer => {
    const label = engineLabel(offer.provider);
    const resumePart = offer.resume_session_id ? `，resume_session_id=${offer.resume_session_id}` : '';
    const authorPart = offer.authored_by ? `，authored_by=${offer.authored_by}` : '';
    const sandboxPart = offer.sandbox ? ` / ${offer.sandbox}` : '';
    const text = `✓ 同意弹出派单卡（provider=${offer.provider}，${label} / ${offer.model} / ${offer.effort}${sandboxPart}，task_tier=${offer.task_tier}${authorPart}${resumePart}）。请直接调用 propose_codex_dispatch 弹出审批卡。`;
    const ok = await message(text);
    if (!ok) throw new Error('未能发送派单确认');
  },
  onOfferDismiss: async offer => {
    const text = `✕ 跳过本次${offer.task_tier_label || '审查'}派单，先不弹出审批卡。`;
    const ok = await message(text);
    if (!ok) throw new Error('未能发送跳过确认');
  },
  onInstallUpdate: async () => {
    const res = await call<{ ok: boolean; new_version: string; message: string }>('app_install_update');
    return res.message;
  },
});

let launchState: MonitorListState | undefined;
let launchFocus = false;
app.ontoolinput = ({ arguments: args }) => {
  const id = typeof args?.dispatch_id === 'string' ? args.dispatch_id : null;
  const thread = typeof args?.thread_id === 'string' ? args.thread_id : null;
  const looksInlineProposal = typeof args?.prompt === 'string' && typeof args?.work_dir === 'string';
  inputTarget = { dispatch: id, thread };
  if (looksInlineProposal || isInlineApproval) {
    isInlineApproval = true;
    inlineDispatchId = null;
    inlineState = 'loading';
    inlineMessage = '正在准备待审批派单卡片...';
    stopQuotaPolling();
    target(null, null);
    syncSurface();
    view.setViewMode('detail');
    return;
  }
  if (id || thread) {
    launchFocus = true;
    target(thread, id);
    view.setViewMode('detail');
    const version = revision;
    if (ready) void run(async () => { if (version === revision) await refresh(undefined, true); });
  }
};
app.ontoolresult = res => {
  const input = inputTarget;
  inputTarget = null;
  if (res.isError) {
    launchFocus = false;
    target(null, null);
    if (isInlineApproval) {
      const textBlock = res.content?.find(b => b.type === 'text');
      inlineDispatchId = null;
      inlineState = 'error';
      inlineMessage = textBlock?.type === 'text' ? textBlock.text : '派单创建失败，未生成可审批卡片。';
      stopQuotaPolling();
      syncSurface();
      view.setSessionDetail(null, false);
    }
    view.showToast('无法打开指定派单');
    return;
  }
  const data = res.structuredContent;
  if (!data) return;
  if (bootOffer || data.surface === 'offer' || data.surface === 'human_review') {
    isOfferSurface = true;
    isInlineApproval = false;
    stopInlinePolling();
    stopQuotaPolling();
    syncSurface();
    view.setViewMode('detail');
    view.setOfferPayload(data as unknown as OfferPayload);
    return;
  }
  const inline = bootInline || data.surface === 'inline_approval'
    || (typeof data.dispatch_id === 'string' && !data.list_state);
  const id = typeof data.selected_dispatch_id === 'string' ? data.selected_dispatch_id
    : typeof data.dispatch_id === 'string' ? data.dispatch_id
    : input?.dispatch ?? null;
  const thread = typeof data.selected_thread_id === 'string' ? data.selected_thread_id : input?.thread ?? null;
  const sessionKey = typeof data.selected_session_key === 'string' ? data.selected_session_key
    : typeof data.session_key === 'string' ? data.session_key
    : thread;
  isInlineApproval = inline;
  if (inline) {
    inlineDispatchId = id;
    inlineState = id ? 'ready' : 'error';
    inlineMessage = id ? '' : '未返回有效的派单 ID，已阻止显示其他派单。';
    boundDispatchId = id;
    boundSessionKey = sessionKey;
    stopQuotaPolling();
  } else {
    inlineDispatchId = null;
    inlineState = 'ready';
    inlineMessage = '';
    if (id || thread) {
      boundDispatchId = id;
      boundSessionKey = sessionKey;
    } else {
      boundDispatchId = null;
      boundSessionKey = null;
    }
  }
  syncSurface();
  const focus = !!(id || thread || inline);
  launchFocus = focus;
  if (focus) view.setViewMode('detail');
  target(sessionKey, id);
  launchState = data.list_state as MonitorListState | undefined;
  if (ready) {
    const supplied = launchState;
    void run(() => refresh(supplied, focus));
  }
};
app.ontoolcancelled = ({ reason }) => {
  if (inputTarget?.dispatch || inputTarget?.thread) target(null, null);
  inputTarget = null;
  launchFocus = false;
  if (isInlineApproval) {
    inlineDispatchId = null;
    inlineState = 'cancelled';
    inlineMessage = reason || '派单已取消，未生成审批卡片。';
    stopQuotaPolling();
    target(null, null);
    syncSurface();
    view.setSessionDetail(null, false);
  }
  view.showToast(reason || '打开操作已取消');
};
app.onhostcontextchanged = applyTheme;
systemTheme.addEventListener('change', applyTheme);

let timer: number | undefined;
let quotaTimer: number | undefined;
app.onteardown = async () => {
  disposed = true;
  window.clearInterval(timer);
  window.clearInterval(quotaTimer);
  timer = undefined;
  quotaTimer = undefined;
  ready = false;
  return {};
};
await run(async () => {
  await app.connect();
  if (disposed) return;
  syncSurface();
  view.setViewMode(isInlineApproval || launchFocus || app.getHostCapabilities()?.message ? 'detail' : 'overview');
  applyTheme();
  try { prefs = await call<Preferences>('app_get_preferences'); }
  catch { if (!disposed) view.showToast('未能读取偏好设置，已使用默认值'); }
  if (disposed) return;
  view.setAutoFollow(prefs.auto_follow);
  applyTheme();
  ready = true;
  if (isOfferSurface) {
    return;
  }
  timer = window.setInterval(() => {
    if (busy || !ready || disposed) return;
    if (isInlineApproval && (inlineState !== 'ready' || !inlineDispatchId)) return;
    void run(async () => {
      const current = await call<FingerprintState>('app_get_fingerprint');
      if (disposed) return;
      if (current.fingerprint !== fingerprint) await refresh();
      else {
        if (list?.running_count && view.getViewMode() === 'overview') renderList();
        view.setSyncStatus('live');
      }
    });
  }, 800);
  if (!isInlineApproval) {
    quotaTimer = window.setInterval(() => {
      if (isInlineApproval) { stopQuotaPolling(); return; }
      if (ready && !busy && !disposed) void refreshQuota(false);
    }, 5 * 60 * 1000);
  }
  try {
    await refresh(launchState, launchFocus);
  } finally {
    if (!quota && ready && !disposed) {
      try {
        const version = quotaRevision;
        const snapshot = await call<QuotaSnapshot>('app_get_quota');
        if (ready && !disposed && version === quotaRevision) setQuota(snapshot, 'codex');
      } catch { /* The standalone quota check does not affect dispatch synchronization. */ }
    }
    if (!isInlineApproval && !isOfferSurface && ready && !disposed) {
      try {
        const info = await call<UpdateInfo>('app_check_update', { force: false });
        if (ready && !disposed && info?.update_available) {
          view.setUpdateInfo(info);
        }
      } catch { /* Offline or GitHub unreachable: fail silently. */ }
    }
  }
});
