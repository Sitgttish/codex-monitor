import { ICONS } from './icons';
import { escapeHtml, renderMarkdown } from './markdown';
import type {
  CommandStep,
  DispatchProvider,
  DispatchRound,
  EffortLevel,
  ExecutionStep,
  InlineState,
  ModelOption,
  MonitorListState,
  NoticeBanner,
  OfferPayload,
  PendingDispatchCard,
  QuotaSnapshot,
  QuotaWindow,
  SandboxMode,
  SessionDetail,
  SessionSummary,
  SurfaceInfo,
  SurfaceMode,
  ToolStep,
  UiCallbacks,
  UpdateInfo,
  ViewMode,
} from './types';

interface PendingDraft {
  provider: DispatchProvider;
  model: string;
  effort: EffortLevel;
  sandbox: SandboxMode;
  fast_mode: boolean;
  showReject: boolean;
  rejectReason: string;
}

type OverviewFilter = 'all' | 'running' | 'pending_approval' | 'completed';

const DEFAULT_EFFORTS: EffortLevel[] = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
const CLAUDE_EFFORTS: EffortLevel[] = ['low', 'medium', 'high'];
const GEMINI_CARBON_EFFORTS: EffortLevel[] = ['low', 'medium', 'high'];
const GEMINI_EXTENDED_EFFORTS: EffortLevel[] = ['low', 'medium', 'high', 'xhigh'];
const CLAUDE_CLI_EFFORTS: EffortLevel[] = ['low', 'medium', 'high', 'xhigh', 'max'];
const GEMINI_FALLBACK_MODELS: ModelOption[] = [
  {
    slug: 'gemini-4-carbon',
    display_name: 'Gemini 4 Carbon',
    description: 'Google 订阅 · 深度推演、长链路疑难排查与第三家族独立只读审查',
    default_effort: 'high',
    efforts: GEMINI_CARBON_EFFORTS,
    provider: 'gemini_agy',
  },
  {
    slug: 'gemini-4-hydrogen',
    display_name: 'Gemini 4 Hydrogen',
    description: 'Google 订阅 · 低成本高吞吐只读大文本摘要与批量提取',
    default_effort: 'high',
    efforts: GEMINI_EXTENDED_EFFORTS,
    provider: 'gemini_agy',
  },
  {
    slug: 'gemini-4-neon',
    display_name: 'Gemini 4 Neon',
    description: 'Google 订阅 · 隔离上下文独立推演（支持 xhigh）',
    default_effort: 'high',
    efforts: GEMINI_EXTENDED_EFFORTS,
    provider: 'gemini_agy',
  },
];
const CLAUDE_FALLBACK_MODELS: ModelOption[] = [
  {
    slug: 'claude-opus-5-5',
    display_name: 'Claude Opus 5.5',
    description: 'Google 订阅 · 深度架构与高严谨审查',
    default_effort: 'high',
    efforts: CLAUDE_EFFORTS,
    provider: 'claude_agy',
  },
  {
    slug: 'claude-sonnet-5-5',
    display_name: 'Claude Sonnet 5.5',
    description: 'Google 订阅 · 高速日常代码审查与开发',
    default_effort: 'high',
    efforts: CLAUDE_EFFORTS,
    provider: 'claude_agy',
  },
];
const CLAUDE_CLI_FALLBACK_MODELS: ModelOption[] = [
  {
    slug: 'claude-fable-5-2',
    display_name: 'Claude Fable 5.2',
    description: 'Claude 订阅 · 长程重构、前端视觉调试与跨族终审',
    default_effort: 'high',
    efforts: CLAUDE_CLI_EFFORTS,
    provider: 'claude_cli',
  },
  {
    slug: 'claude-opus-5-5',
    display_name: 'Claude Opus 5.5',
    description: 'Claude 订阅 · 高精度深度推理与架构审计（官方 CLI）',
    default_effort: 'high',
    efforts: CLAUDE_CLI_EFFORTS,
    provider: 'claude_cli',
  },
  {
    slug: 'claude-sonnet-5-5',
    display_name: 'Claude Sonnet 5.5',
    description: 'Claude 订阅 · 高速高性价比审校与迭代（官方 CLI）',
    default_effort: 'high',
    efforts: CLAUDE_CLI_EFFORTS,
    provider: 'claude_cli',
  },
];

function providerOf(obj?: { provider?: DispatchProvider } | null): DispatchProvider {
  if (obj?.provider === 'gemini_agy') return 'gemini_agy';
  if (obj?.provider === 'claude_agy') return 'claude_agy';
  if (obj?.provider === 'claude_cli') return 'claude_cli';
  return 'codex';
}

function isAnyClaude(provider?: DispatchProvider | null): boolean {
  return provider === 'claude_agy' || provider === 'claude_cli';
}

function providerName(provider?: DispatchProvider | null): string {
  if (provider === 'gemini_agy') return 'Gemini';
  if (provider === 'claude_cli') return 'Claude Code';
  if (provider === 'claude_agy') return 'Claude';
  return 'Codex';
}

function providerSubscription(provider?: DispatchProvider | null): string {
  if (provider === 'gemini_agy') return 'Google 订阅 · Gemini 池';
  if (provider === 'claude_cli') return '官方 CLI · Claude 订阅';
  if (provider === 'claude_agy') return 'Google 订阅';
  return 'ChatGPT Pro';
}

function enginePillClass(provider?: DispatchProvider | null): string {
  if (provider === 'gemini_agy') return 'gemini';
  if (provider === 'claude_cli') return 'claude-cli';
  if (provider === 'claude_agy') return 'claude';
  return 'codex';
}

function providerIcon(provider?: DispatchProvider | null, mini = false): string {
  if (provider === 'gemini_agy') return mini ? ICONS.antigravityMini : ICONS.antigravity;
  if (isAnyClaude(provider)) return mini ? ICONS.claudeMini : ICONS.claude;
  return mini ? ICONS.codexMini : ICONS.codex;
}

function cleanTitle(raw?: string | null): string {
  if (!raw) return '未命名派单';
  return raw.replace(/^\s*#+\s*/, '').replace(/`/g, '').trim() || '未命名派单';
}

function formatShortTime(iso?: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(5, 16).replace('T', ' ');
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatClockTime(iso?: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatDuration(seconds?: number | null): string {
  if (seconds == null || seconds < 0) return '';
  if (seconds < 60) return `${Math.round(seconds)}秒`;
  const mins = Math.floor(seconds / 60);
  const secs = Math.round(seconds % 60);
  return secs > 0 ? `${mins}分${secs}秒` : `${mins}分`;
}

function formatMs(ms?: number | null): string {
  if (ms == null || ms < 0) return '';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
}

function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

function formatResetCountdown(resetsAt?: number | null, expired?: boolean, resetState?: string): string {
  if (resetState === 'not_started') return '尚未开始计窗';
  if (expired) return '窗口已重置，待下次校准';
  if (!resetsAt) return '';
  const diffSec = Math.floor(resetsAt - Date.now() / 1000);
  if (diffSec <= 0) return '窗口即将重置';
  const days = Math.floor(diffSec / 86400);
  const hours = Math.floor((diffSec % 86400) / 3600);
  const mins = Math.floor((diffSec % 3600) / 60);
  if (days > 0) return `${days}天 ${hours}小时后重置`;
  if (hours > 0) return `${hours}小时 ${mins}分后重置`;
  return `${Math.max(1, mins)}分钟后重置`;
}

function quotaTone(remainingPct: number): 'healthy' | 'warn' | 'low' {
  if (remainingPct <= 20) return 'low';
  if (remainingPct <= 50) return 'warn';
  return 'healthy';
}

function planLabel(plan?: string | null): string {
  if (!plan) return 'Codex';
  const low = plan.toLowerCase();
  if (low === 'google_subscription') return 'Google 订阅';
  if (low === 'claude_pro') return 'Claude Pro';
  if (low === 'claude_max') return 'Claude Max';
  if (low === 'claude_team') return 'Claude Team';
  if (low === 'claude_subscription') return 'Claude 订阅';
  if (low === 'prolite') return 'ChatGPT ProLite';
  if (low === 'pro') return 'ChatGPT Pro';
  if (low === 'plus') return 'ChatGPT Plus';
  if (low === 'team') return 'ChatGPT Team';
  return plan;
}

function quotaSourceLabel(source: QuotaSnapshot['source']): string {
  switch (source) {
    case 'live_rpc':
    case 'live_cli':
      return '实时校准';
    case 'live_event':
      return '实时同步';
    case 'cached_rpc':
    case 'cached_cli':
      return '近期校准';
    case 'cached_event':
      return '派单同步';
    case 'rollout_snapshot':
      return '本地快照';
    default:
      return '暂不可用';
  }
}

function stripShellWrapper(cmd: string): string {
  const m = cmd.match(/^\/bin\/(?:z|ba)?sh\s+-[a-z]*c\s+(['"])([\s\S]*)\1$/);
  return m ? m[2] : cmd;
}

function sandboxLabel(mode: string): string {
  if (mode === 'read-only') return '只读';
  if (mode === 'workspace-write') return '可写';
  return mode || '权限未知';
}

function replyHtml(source: string): string {
  const incomplete = source.split(/\r?\n/).some(
    (line) =>
      (line.startsWith('```') && !/^```[\w.+-]*\s*$/.test(line)) ||
      (/^#{1,4}\s+/.test(line) && !/^#{1,4}\s+(.+)$/.test(line)),
  );
  return incomplete ? `<div class="cm-prompt-preview">${escapeHtml(source)}</div>` : renderMarkdown(source);
}

function fullPromptButton(round: DispatchRound): string {
  return round.prompt_file
    ? `<button type="button" class="cm-expand-link" data-action="open-file" data-file-path="${escapeHtml(round.prompt_file)}">预览已截断 · 打开完整派单原文</button>`
    : '';
}

function statusLabel(status: string): string {
  switch (status) {
    case 'pending_approval':
      return '待审批';
    case 'running':
      return '执行中';
    case 'completed':
      return '已完成';
    case 'failed':
      return '执行失败';
    case 'rejected':
      return '已拒绝';
    case 'cancelled':
      return '已停止';
    default:
      return status;
  }
}

function statusRank(status: string): number {
  switch (status) {
    case 'pending_approval':
      return 0;
    case 'running':
      return 1;
    case 'failed':
      return 2;
    case 'completed':
      return 3;
    case 'cancelled':
      return 4;
    case 'rejected':
      return 5;
    default:
      return 6;
  }
}

export class MonitorView {
  private root: HTMLElement;
  private callbacks: UiCallbacks;

  // Persistent DOM anchors (never destroyed on live poll ticks)
  private shellEl!: HTMLElement;
  private railBodyEl!: HTMLElement;
  private railFooterEl!: HTMLElement;
  private searchInputEl!: HTMLInputElement;
  private searchClearEl!: HTMLButtonElement;
  private topbarTitleEl!: HTMLElement;
  private topbarMetaEl!: HTMLElement;
  private topbarQuickActionsEl!: HTMLElement;
  private viewOverviewBtnEl!: HTMLButtonElement;
  private viewDetailBtnEl!: HTMLButtonElement;
  private quotaMiniBtnEl!: HTMLButtonElement;
  private syncPillEl!: HTMLElement;
  private syncLabelEl!: HTMLElement;
  private followSwitchEl!: HTMLButtonElement;
  private themeBtnEl!: HTMLButtonElement;
  private refreshBtnEl!: HTMLButtonElement;
  private timelineEl!: HTMLElement;
  private timelineInnerEl!: HTMLElement;
  private toastEl!: HTMLElement;
  private updateToastEl!: HTMLElement;

  // View state
  private listState: MonitorListState | null = null;
  private currentSession: SessionDetail | null = null;
  private selectedSessionKey: string | null = null;
  private quota: QuotaSnapshot | null = null;
  private claudeQuota: QuotaSnapshot | null = null;
  private geminiQuota: QuotaSnapshot | null = null;
  private claudeCliQuota: QuotaSnapshot | null = null;
  private quotaLoading = false;
  private claudeQuotaLoading = false;
  private geminiQuotaLoading = false;
  private claudeCliQuotaLoading = false;
  private viewMode: ViewMode = 'detail';
  private overviewFilter: OverviewFilter = 'all';
  private searchQuery = '';
  private autoFollow = true;
  private effectiveTheme: 'light' | 'dark' = 'light';
  private railCollapsed = false;
  private surface: SurfaceMode = 'pane';
  private canNotifyConversation = true;
  private inlineDispatchId: string | null = null;
  private inlineState: InlineState = 'loading';
  private inlineMessage = '';
  private boundDispatchId: string | null = null;
  private boundSessionKey: string | null = null;
  private noticeBanners = new Map<string, NoticeBanner>();
  private offerPayload: OfferPayload | null = null;
  private offerStatus: 'idle' | 'busy' | 'accepted' | 'dismissed' = 'idle';
  private updateInfo: UpdateInfo | null = null;
  private updateDismissed = false;
  private updateState: 'idle' | 'installing' | 'installed' = 'idle';
  private updateInstalledMsg = '';

  private collapsedProjects = new Set<string>();
  private expandedPrompts = new Set<string>();
  private expandedTechPrompts = new Set<string>();
  private expandedCommands = new Set<string>();
  private expandedExecs = new Set<string>();
  private expandedReplies = new Set<string>();
  private drafts = new Map<string, PendingDraft>();
  private busyDispatches = new Set<string>();
  private toastTimer: number | null = null;

  constructor(root: HTMLElement, callbacks: UiCallbacks) {
    this.root = root;
    this.callbacks = callbacks;
    this.railCollapsed = window.innerWidth < 640;
    this.mountShell();
  }

  private mountShell(): void {
    this.root.innerHTML = `
      <div class="cm-shell ${this.railCollapsed ? 'rail-collapsed' : ''}">
        <div class="cm-rail-backdrop" data-action="close-rail"></div>
        <aside class="cm-rail" aria-label="派单会话导航">
          <div class="cm-rail-brand">
            <div class="cm-brand-marks">
              ${ICONS.antigravity}
              ${ICONS.codex}
            </div>
            <div class="cm-brand-text">
              <div class="cm-brand-title">Antigravity × Codex</div>
              <div class="cm-brand-sub">Gemini 派单审批与实时监控</div>
            </div>
          </div>

          <div class="cm-search-wrap">
            <div class="cm-search-box">
              ${ICONS.search}
              <input class="cm-search-input" type="text" placeholder="搜索项目、摘要或对话..." autocomplete="off" spellcheck="false" />
              <button class="cm-search-clear" type="button" title="清除搜索" hidden>${ICONS.x}</button>
            </div>
          </div>

          <div class="cm-rail-scroll"></div>
          <div class="cm-rail-footer"></div>
        </aside>

        <main class="cm-main">
          <header class="cm-topbar">
            <div class="cm-topbar-left">
              <button class="cm-icon-btn" type="button" data-action="toggle-rail" title="展开/收起侧边栏">
                ${ICONS.sidebar}
              </button>
              <div class="cm-view-switch" role="tablist" aria-label="视图切换">
                <button type="button" class="cm-view-tab" data-action="set-view" data-view="overview" role="tab" aria-selected="false">
                  ${ICONS.grid}<span>总览</span>
                </button>
                <button type="button" class="cm-view-tab active" data-action="set-view" data-view="detail" role="tab" aria-selected="true">
                  ${ICONS.list}<span>详情</span>
                </button>
              </div>
              <div class="cm-topbar-info">
                <div class="cm-topbar-title-row">
                  <div class="cm-topbar-title">Codex Monitor</div>
                  <div class="cm-topbar-quick-actions"></div>
                </div>
                <div class="cm-topbar-meta">仅展示 Gemini 委派给 Codex 的会话</div>
              </div>
            </div>

            <div class="cm-topbar-right">
              <button type="button" class="cm-quota-mini" data-action="quota-pill" title="查看或刷新 Codex 剩余额度" hidden></button>
              <span class="cm-sync-pill">
                <span class="cm-sync-dot"></span>
                <span class="cm-sync-label">实时同步</span>
              </span>
              <label class="cm-toggle-label" title="有新输出时自动滚动到底部">
                <button type="button" class="cm-switch on" role="switch" aria-checked="true" data-action="toggle-follow"></button>
                <span>自动跟随</span>
              </label>
              <button class="cm-icon-btn" type="button" data-action="toggle-theme" title="切换明暗主题">
                ${ICONS.moon}
              </button>
              <button class="cm-icon-btn" type="button" data-action="refresh" title="立即刷新">
                ${ICONS.refresh}
              </button>
            </div>
          </header>

          <section class="cm-timeline" aria-label="派单内容区域">
            <div class="cm-timeline-inner"></div>
          </section>
        </main>

        <div class="cm-toast" role="status" aria-live="polite"></div>
        <div class="cm-update-toast" role="status" aria-live="polite" hidden></div>
      </div>
    `;

    this.shellEl = this.root.querySelector('.cm-shell')!;
    this.railBodyEl = this.root.querySelector('.cm-rail-scroll')!;
    this.railFooterEl = this.root.querySelector('.cm-rail-footer')!;
    this.searchInputEl = this.root.querySelector('.cm-search-input')!;
    this.searchClearEl = this.root.querySelector('.cm-search-clear')!;
    this.topbarTitleEl = this.root.querySelector('.cm-topbar-title')!;
    this.topbarMetaEl = this.root.querySelector('.cm-topbar-meta')!;
    this.topbarQuickActionsEl = this.root.querySelector('.cm-topbar-quick-actions')!;
    this.viewOverviewBtnEl = this.root.querySelector('[data-view="overview"]')!;
    this.viewDetailBtnEl = this.root.querySelector('[data-view="detail"]')!;
    this.quotaMiniBtnEl = this.root.querySelector('[data-action="quota-pill"]')!;
    this.syncPillEl = this.root.querySelector('.cm-sync-pill')!;
    this.syncLabelEl = this.root.querySelector('.cm-sync-label')!;
    this.followSwitchEl = this.root.querySelector('[data-action="toggle-follow"]')!;
    this.themeBtnEl = this.root.querySelector('[data-action="toggle-theme"]')!;
    this.refreshBtnEl = this.root.querySelector('[data-action="refresh"]')!;
    this.timelineEl = this.root.querySelector('.cm-timeline')!;
    this.timelineInnerEl = this.root.querySelector('.cm-timeline-inner')!;
    this.toastEl = this.root.querySelector('.cm-toast')!;
    this.updateToastEl = this.root.querySelector('.cm-update-toast')!;

    this.bindShellEvents();
  }

  private bindShellEvents(): void {
    this.searchInputEl.addEventListener('input', () => {
      this.searchQuery = this.searchInputEl.value.trim().toLowerCase();
      this.searchClearEl.hidden = !this.searchQuery;
      this.renderSidebar();
      if (this.viewMode === 'overview') this.renderMain(false);
    });

    this.searchClearEl.addEventListener('click', () => {
      this.searchInputEl.value = '';
      this.searchQuery = '';
      this.searchClearEl.hidden = true;
      this.renderSidebar();
      if (this.viewMode === 'overview') this.renderMain(false);
      this.searchInputEl.focus();
    });

    this.shellEl.addEventListener('click', (e) => {
      const extLink = (e.target as HTMLElement | null)?.closest<HTMLAnchorElement>('a[data-external-link]');
      if (extLink) {
        e.preventDefault();
        const url = extLink.dataset.externalLink;
        if (url) this.callbacks.onOpenExternalLink(url);
        return;
      }
      const target = (e.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
      if (!target) return;
      const action = target.dataset.action;
      if (!action) return;

      switch (action) {
        case 'toggle-rail':
          this.railCollapsed = !this.railCollapsed;
          this.shellEl.classList.toggle('rail-collapsed', this.railCollapsed);
          break;
        case 'close-rail':
          this.railCollapsed = true;
          this.shellEl.classList.add('rail-collapsed');
          break;
        case 'set-view': {
          const next = target.dataset.view === 'overview' ? 'overview' : 'detail';
          this.setViewMode(next, true);
          break;
        }
        case 'quota-pill': {
          if (this.surface === 'inline') {
            this.showToast('内联审批卡仅处理当前派单，完整额度请从右侧/左侧打开 Codex Monitor');
            break;
          }
          if (this.viewMode !== 'overview') {
            this.setViewMode('overview', true);
          } else if (this.callbacks.onRefreshQuota) {
            void this.callbacks.onRefreshQuota(
              this.claudeQuota?.available || this.geminiQuota?.available || this.claudeCliQuota?.available ? 'all' : undefined,
            );
          }
          break;
        }
        case 'refresh-quota': {
          const prov = target.dataset.provider as DispatchProvider | 'all' | undefined;
          const isBusy =
            prov === 'claude_agy'
              ? this.claudeQuotaLoading
              : prov === 'gemini_agy'
                ? this.geminiQuotaLoading
                : prov === 'claude_cli'
                  ? this.claudeCliQuotaLoading
                  : this.quotaLoading;
          if (this.callbacks.onRefreshQuota && !isBusy) {
            void this.callbacks.onRefreshQuota(prov);
          }
          break;
        }
        case 'set-overview-filter': {
          const f = (target.dataset.filter || 'all') as OverviewFilter;
          this.overviewFilter = f;
          this.renderMain(false);
          break;
        }
        case 'toggle-follow':
          this.setAutoFollow(!this.autoFollow);
          this.callbacks.onToggleAutoFollow(this.autoFollow);
          break;
        case 'toggle-theme':
          this.callbacks.onToggleTheme();
          break;
        case 'refresh':
          this.callbacks.onRefresh();
          break;
        case 'toggle-project': {
          const proj = target.dataset.project ?? '';
          if (this.collapsedProjects.has(proj)) this.collapsedProjects.delete(proj);
          else this.collapsedProjects.add(proj);
          this.renderSidebar();
          break;
        }
        case 'select-session': {
          const key = target.dataset.sessionKey ?? '';
          if (key) {
            this.selectedSessionKey = key;
            if (this.viewMode === 'overview') {
              this.setViewMode('detail', true);
            }
            if (window.innerWidth < 640) {
              this.railCollapsed = true;
              this.shellEl.classList.add('rail-collapsed');
            }
            this.renderSidebar();
            this.callbacks.onSelectSession(key, target.dataset.dispatchId);
          }
          break;
        }
        case 'toggle-prompt': {
          const id = target.dataset.dispatchId ?? '';
          if (this.expandedPrompts.has(id)) this.expandedPrompts.delete(id);
          else this.expandedPrompts.add(id);
          this.renderMain(false);
          break;
        }
        case 'toggle-tech-prompt': {
          const id = target.dataset.dispatchId ?? '';
          if (this.expandedTechPrompts.has(id)) this.expandedTechPrompts.delete(id);
          else this.expandedTechPrompts.add(id);
          this.renderMain(false);
          break;
        }
        case 'toggle-exec': {
          const id = target.dataset.dispatchId ?? '';
          if (this.expandedExecs.has(id)) this.expandedExecs.delete(id);
          else this.expandedExecs.add(id);
          this.renderMain(false);
          break;
        }
        case 'toggle-reply': {
          const id = target.dataset.dispatchId ?? '';
          if (this.expandedReplies.has(id)) this.expandedReplies.delete(id);
          else this.expandedReplies.add(id);
          this.renderMain(false);
          break;
        }
        case 'toggle-cmd': {
          const cid = target.dataset.cmdKey ?? '';
          if (this.expandedCommands.has(cid)) this.expandedCommands.delete(cid);
          else this.expandedCommands.add(cid);
          this.renderMain(false);
          break;
        }
        case 'copy': {
          const text = target.dataset.copyText ?? '';
          const label = target.dataset.copyLabel ?? '内容';
          if (text) this.callbacks.onCopyText(text, label);
          break;
        }
        case 'open-file': {
          const path = target.dataset.filePath ?? '';
          if (path) this.callbacks.onOpenFile(path);
          break;
        }
        case 'approve-dispatch': {
          const id = target.dataset.dispatchId ?? '';
          if (id) void this.handleApproveClick(id);
          break;
        }
        case 'toggle-reject': {
          const id = target.dataset.dispatchId ?? '';
          const draft = this.drafts.get(id);
          if (draft) {
            draft.showReject = !draft.showReject;
            this.renderMain(false);
          }
          break;
        }
        case 'confirm-reject': {
          const id = target.dataset.dispatchId ?? '';
          if (id) void this.handleRejectClick(id);
          break;
        }
        case 'cancel-dispatch': {
          const id = target.dataset.dispatchId ?? '';
          if (id) void this.handleCancelClick(id);
          break;
        }
        case 'dismiss-notice': {
          const id = target.dataset.dispatchId ?? '';
          if (id) this.dismissNoticeBanner(id);
          else this.setNoticeBanner(null);
          break;
        }
        case 'offer-accept': {
          if (this.offerPayload && this.offerStatus === 'idle' && this.callbacks.onOfferAccept) {
            this.offerStatus = 'busy';
            this.renderMain(false);
            void this.callbacks.onOfferAccept(this.offerPayload).then(
              () => {
                this.offerStatus = 'accepted';
                this.renderMain(false);
              },
              () => {
                this.offerStatus = 'idle';
                this.renderMain(false);
              },
            );
          }
          break;
        }
        case 'offer-dismiss': {
          if (this.offerPayload && this.offerStatus === 'idle' && this.callbacks.onOfferDismiss) {
            this.offerStatus = 'busy';
            this.renderMain(false);
            void this.callbacks.onOfferDismiss(this.offerPayload).then(
              () => {
                this.offerStatus = 'dismissed';
                this.renderMain(false);
              },
              () => {
                this.offerStatus = 'idle';
                this.renderMain(false);
              },
            );
          }
          break;
        }
        case 'dismiss-update': {
          this.updateDismissed = true;
          this.renderUpdateToast();
          break;
        }
        case 'install-update': {
          if (this.updateState === 'idle' && this.callbacks.onInstallUpdate) {
            this.updateState = 'installing';
            this.renderUpdateToast();
            void this.callbacks.onInstallUpdate().then(
              (msg) => {
                this.updateState = 'installed';
                this.updateInstalledMsg = msg || '更新完成，请在 Antigravity 中刷新 Codex Monitor MCP 以生效。';
                this.renderUpdateToast();
              },
              (err: unknown) => {
                this.updateState = 'idle';
                this.renderUpdateToast();
                this.showToast(err instanceof Error ? `更新失败：${err.message}` : '更新失败，请稍后重试', 4500);
              },
            );
          }
          break;
        }
      }
    });

    // Live form draft updates inside Pending Approval Card
    this.timelineInnerEl.addEventListener('change', (e) => {
      const el = e.target as HTMLSelectElement | HTMLInputElement;
      const id = el.dataset.draftId;
      const field = el.dataset.draftField;
      if (!id || !field) return;
      const draft = this.drafts.get(id);
      if (!draft) return;
      if (field === 'model') {
        const rawVal = el.value;
        let nextProv: DispatchProvider = draft.provider;
        let nextModel = rawVal;
        const sepIdx = rawVal.indexOf('::');
        if (sepIdx > 0) {
          const prefix = rawVal.slice(0, sepIdx);
          if (prefix === 'claude_agy' || prefix === 'claude_cli' || prefix === 'gemini_agy' || prefix === 'codex') {
            nextProv = prefix;
            nextModel = rawVal.slice(sepIdx + 2);
          }
        }
        const switchedProv = nextProv !== draft.provider;
        draft.provider = nextProv;
        draft.model = nextModel;
        if (nextProv !== 'codex') {
          draft.fast_mode = false;
        }
        if (nextProv === 'gemini_agy') {
          draft.sandbox = 'read-only';
        }
        const pool =
          nextProv === 'claude_cli'
            ? (this.listState?.available_models_by_provider?.claude_cli ?? CLAUDE_CLI_FALLBACK_MODELS)
            : nextProv === 'gemini_agy'
              ? (this.listState?.available_models_by_provider?.gemini_agy ?? GEMINI_FALLBACK_MODELS)
              : nextProv === 'claude_agy'
                ? (this.listState?.available_models_by_provider?.claude_agy ?? CLAUDE_FALLBACK_MODELS)
                : (this.listState?.available_models_by_provider?.codex ?? this.listState?.available_models ?? []);
        const mMeta = pool.find((m) => m.slug === nextModel);
        const validEfforts =
          mMeta?.efforts?.length
            ? mMeta.efforts
            : nextProv === 'claude_cli'
              ? CLAUDE_CLI_EFFORTS
              : nextProv === 'gemini_agy'
                ? (nextModel === 'gemini-4-carbon' ? GEMINI_CARBON_EFFORTS : GEMINI_EXTENDED_EFFORTS)
                : nextProv === 'claude_agy'
                  ? CLAUDE_EFFORTS
                  : DEFAULT_EFFORTS;
        if (!validEfforts.includes(draft.effort)) {
          draft.effort =
            mMeta?.default_effort && validEfforts.includes(mMeta.default_effort)
              ? mMeta.default_effort
              : validEfforts.includes('high')
                ? 'high'
                : validEfforts[0];
        }
        this.renderMain(false);
      }
      if (field === 'effort') draft.effort = el.value as EffortLevel;
      if (field === 'sandbox') {
        draft.sandbox = el.value as SandboxMode;
        this.renderMain(false);
      }
      if (field === 'fastMode') {
        draft.fast_mode = el.value === 'on';
        this.renderMain(false);
      }
    });

    this.timelineInnerEl.addEventListener('input', (e) => {
      const el = e.target as HTMLInputElement;
      if (el.dataset.draftField === 'rejectReason' && el.dataset.draftId) {
        const draft = this.drafts.get(el.dataset.draftId);
        if (draft) draft.rejectReason = el.value;
      }
    });
  }

  private async handleApproveClick(dispatchId: string): Promise<void> {
    if (this.busyDispatches.has(dispatchId)) return;
    const draft = this.drafts.get(dispatchId);
    if (!draft) return;
    const sessionKey = this.currentSession?.session_key ?? null;
    this.busyDispatches.add(dispatchId);
    this.renderMain(false);
    try {
      await this.callbacks.onApprove({
        dispatch_id: dispatchId,
        provider: draft.provider,
        model: draft.model,
        effort: draft.effort,
        sandbox: draft.sandbox,
        fast_mode: draft.provider === 'codex' ? draft.fast_mode : false,
        session_key: sessionKey,
      });
    } finally {
      this.busyDispatches.delete(dispatchId);
      this.renderMain(false);
    }
  }

  private async handleRejectClick(dispatchId: string): Promise<void> {
    if (this.busyDispatches.has(dispatchId)) return;
    const draft = this.drafts.get(dispatchId);
    const reason = draft?.rejectReason.trim() ?? '';
    const sessionKey = this.currentSession?.session_key ?? null;
    this.busyDispatches.add(dispatchId);
    this.renderMain(false);
    try {
      await this.callbacks.onReject({
        dispatch_id: dispatchId,
        provider: draft?.provider ?? providerOf(this.currentSession),
        reason,
        session_key: sessionKey,
      });
    } finally {
      this.busyDispatches.delete(dispatchId);
      this.renderMain(false);
    }
  }

  private async handleCancelClick(dispatchId: string): Promise<void> {
    if (this.busyDispatches.has(dispatchId)) return;
    this.busyDispatches.add(dispatchId);
    this.renderMain(false);
    try {
      await this.callbacks.onCancel(dispatchId);
    } finally {
      this.busyDispatches.delete(dispatchId);
      this.renderMain(false);
    }
  }

  public getViewMode(): ViewMode {
    return this.viewMode;
  }

  public setViewMode(mode: ViewMode, notify = false): void {
    this.viewMode = mode;
    this.viewOverviewBtnEl.classList.toggle('active', mode === 'overview');
    this.viewOverviewBtnEl.setAttribute('aria-selected', String(mode === 'overview'));
    this.viewDetailBtnEl.classList.toggle('active', mode === 'detail');
    this.viewDetailBtnEl.setAttribute('aria-selected', String(mode === 'detail'));
    this.renderHeader();
    this.renderMain(false);
    if (notify) this.callbacks.onViewModeChange?.(mode);
  }

  public setQuota(quota: QuotaSnapshot | null): void {
    this.quota = quota;
    this.renderQuotaMini();
    if (this.viewMode === 'overview') this.renderMain(false);
  }

  public setProviderQuota(provider: DispatchProvider, quota: QuotaSnapshot | null): void {
    if (provider === 'claude_agy') {
      this.claudeQuota = quota;
      this.renderQuotaMini();
      if (this.viewMode === 'overview') this.renderMain(false);
    } else if (provider === 'gemini_agy') {
      this.geminiQuota = quota;
      this.renderQuotaMini();
      if (this.viewMode === 'overview') this.renderMain(false);
    } else if (provider === 'claude_cli') {
      this.claudeCliQuota = quota;
      this.renderQuotaMini();
      if (this.viewMode === 'overview') this.renderMain(false);
    } else {
      this.setQuota(quota);
    }
  }

  public setQuotaLoading(loading: boolean): void {
    this.quotaLoading = loading;
    if (this.viewMode === 'overview') this.renderMain(false);
  }

  public setProviderQuotaLoading(provider: DispatchProvider, loading: boolean): void {
    if (provider === 'claude_agy') {
      this.claudeQuotaLoading = loading;
      if (this.viewMode === 'overview') this.renderMain(false);
    } else if (provider === 'gemini_agy') {
      this.geminiQuotaLoading = loading;
      if (this.viewMode === 'overview') this.renderMain(false);
    } else if (provider === 'claude_cli') {
      this.claudeCliQuotaLoading = loading;
      if (this.viewMode === 'overview') this.renderMain(false);
    } else {
      this.setQuotaLoading(loading);
    }
  }

  public setTheme(theme: 'light' | 'dark'): void {
    this.effectiveTheme = theme;
    document.documentElement.setAttribute('data-theme', theme);
    this.themeBtnEl.innerHTML = theme === 'dark' ? ICONS.sun : ICONS.moon;
    this.themeBtnEl.title = theme === 'dark' ? '切换到浅色主题' : '切换到深色主题';
  }

  public setAutoFollow(enabled: boolean): void {
    this.autoFollow = enabled;
    this.followSwitchEl.classList.toggle('on', enabled);
    this.followSwitchEl.setAttribute('aria-checked', String(enabled));
  }

  public setSyncStatus(state: 'live' | 'syncing' | 'offline', text?: string): void {
    this.syncPillEl.classList.toggle('offline', state === 'offline');
    this.refreshBtnEl.classList.toggle('spinning', state === 'syncing');
    this.syncLabelEl.textContent =
      text ?? (state === 'offline' ? '同步重试中' : state === 'syncing' ? '同步中...' : '实时同步');
  }

  public setSurfaceInfo(info: SurfaceInfo): void {
    this.surface = info.surface;
    this.canNotifyConversation = info.canNotifyConversation;
    if (info.inlineDispatchId !== undefined) {
      this.inlineDispatchId = info.inlineDispatchId;
    }
    if (info.inlineState !== undefined) {
      this.inlineState = info.inlineState;
    }
    if (info.inlineMessage !== undefined) {
      this.inlineMessage = info.inlineMessage;
    }
    if (info.boundDispatchId !== undefined) {
      this.boundDispatchId = info.boundDispatchId;
    }
    if (info.boundSessionKey !== undefined) {
      this.boundSessionKey = info.boundSessionKey;
    }
    this.shellEl.classList.toggle('cm-inline-surface', info.surface === 'inline');
    if (info.surface === 'inline') {
      this.railCollapsed = true;
      this.shellEl.classList.add('rail-collapsed');
    }
    this.renderHeader();
    if (this.viewMode === 'detail') this.renderMain(false);
  }

  public setNoticeBanner(notice: NoticeBanner | null): void {
    if (notice === null) {
      this.noticeBanners.clear();
    } else {
      this.noticeBanners.set(notice.dispatchId, notice);
    }
    if (this.viewMode === 'detail') this.renderMain(false);
  }

  public dismissNoticeBanner(dispatchId: string): void {
    this.noticeBanners.delete(dispatchId);
    if (this.viewMode === 'detail') this.renderMain(false);
  }

  public showToast(message: string, durationMs = 2600): void {
    this.toastEl.textContent = message;
    this.toastEl.classList.add('visible');
    if (this.toastTimer) window.clearTimeout(this.toastTimer);
    this.toastTimer = window.setTimeout(() => {
      this.toastEl.classList.remove('visible');
    }, durationMs);
  }

  public setListState(state: MonitorListState, selectedSessionKey: string | null): void {
    this.listState = state;
    this.selectedSessionKey = selectedSessionKey;
    if (state.quota !== undefined) {
      this.quota = state.quota;
    }
    if (state.quota_by_provider?.claude_agy !== undefined) {
      this.claudeQuota = state.quota_by_provider.claude_agy ?? null;
    }
    if (state.quota_by_provider?.gemini_agy !== undefined) {
      this.geminiQuota = state.quota_by_provider.gemini_agy ?? null;
    }
    if (state.quota_by_provider?.claude_cli !== undefined) {
      this.claudeCliQuota = state.quota_by_provider.claude_cli ?? null;
    }
    this.renderQuotaMini();
    this.renderSidebar();
    if (this.viewMode === 'overview') {
      this.renderHeader();
      this.renderMain(false);
    }
  }

  public setSessionDetail(session: SessionDetail | null, autoScroll = false): void {
    this.currentSession = session;
    if (session) {
      this.selectedSessionKey = session.session_key;
      for (const round of session.rounds) {
        if (round.status !== 'pending_approval') this.drafts.delete(round.dispatch_id);
        if (round.status === 'pending_approval' && !this.drafts.has(round.dispatch_id)) {
          const prov = providerOf(round);
          const rawEffort = (round.effort as EffortLevel) || 'high';
          const safeEffort =
            prov === 'claude_agy' && !CLAUDE_EFFORTS.includes(rawEffort)
              ? 'high'
              : prov === 'gemini_agy' &&
                  !((round.model === 'gemini-4-carbon' ? GEMINI_CARBON_EFFORTS : GEMINI_EXTENDED_EFFORTS).includes(rawEffort))
                ? 'high'
                : prov === 'claude_cli' && !CLAUDE_CLI_EFFORTS.includes(rawEffort)
                  ? 'high'
                  : rawEffort;
          this.drafts.set(round.dispatch_id, {
            provider: prov,
            model:
              round.model ||
              (prov === 'claude_cli'
                ? 'claude-fable-5-2'
                : prov === 'gemini_agy'
                  ? 'gemini-4-carbon'
                  : prov === 'claude_agy'
                    ? 'claude-opus-5-5'
                    : 'gpt-6-astra'),
            effort: safeEffort,
            sandbox: prov === 'gemini_agy' ? 'read-only' : round.sandbox === 'workspace-write' ? 'workspace-write' : 'read-only',
            fast_mode: prov === 'codex' && Boolean(round.fast_mode),
            showReject: false,
            rejectReason: '',
          });
        }
      }
    }
    this.renderHeader();
    if (this.viewMode === 'detail') {
      this.renderMain(autoScroll);
    }
  }

  private renderQuotaMini(): void {
    const q = this.quota;
    const win = q?.primary || q?.secondary;
    const cq = this.claudeQuota;
    const cwin = cq?.secondary || cq?.primary;
    const gq = this.geminiQuota;
    const gwin = gq?.secondary || gq?.primary;
    const cliq = this.claudeCliQuota;
    const cliwin = cliq?.primary || cliq?.secondary;
    const hasCodex = Boolean(q && q.available && win);
    const hasClaude = Boolean(cq && cq.available && cwin);
    const hasGemini = Boolean(gq && gq.available && gwin);
    const hasClaudeCli = Boolean(cliq && cliq.available && cliwin);
    if (!hasCodex && !hasClaude && !hasGemini && !hasClaudeCli) {
      this.quotaMiniBtnEl.hidden = true;
      return;
    }
    const parts: string[] = [];
    const tips: string[] = [];
    if (hasCodex && q && win) {
      const rem = Math.max(0, Math.min(100, Math.round(win.remaining_percent)));
      const tone = quotaTone(rem);
      const resetText = formatResetCountdown(win.resets_at, win.reset_expired, win.reset_state);
      const src = quotaSourceLabel(q.source);
      tips.push(`${planLabel(q.plan_type)} · ${win.label} 剩余 ${rem}%（${resetText || src}）`);
      parts.push(`<span class="cm-quota-mini-dot ${tone}"></span><span>Codex 剩余 ${rem}%</span>`);
    }
    if (hasGemini && gq && gwin) {
      const rem = Math.max(0, Math.min(100, Math.round(gwin.remaining_percent)));
      const tone = quotaTone(rem);
      const resetText = formatResetCountdown(gwin.resets_at, gwin.reset_expired, gwin.reset_state);
      tips.push(`Google 订阅 Gemini 池 · ${gwin.label} 剩余 ${rem}%（${resetText || quotaSourceLabel(gq.source)}）`);
      if (parts.length > 0) parts.push(`<span class="cm-quota-mini-sep">|</span>`);
      parts.push(`<span class="cm-quota-mini-dot ${tone}"></span><span>Gemini ${rem}%</span>`);
    }
    if (hasClaude && cq && cwin) {
      const rem = Math.max(0, Math.min(100, Math.round(cwin.remaining_percent)));
      const tone = quotaTone(rem);
      const resetText = formatResetCountdown(cwin.resets_at, cwin.reset_expired, cwin.reset_state);
      tips.push(`Google 订阅 Claude · ${cwin.label} 剩余 ${rem}%（${resetText || quotaSourceLabel(cq.source)}）`);
      if (parts.length > 0) parts.push(`<span class="cm-quota-mini-sep">|</span>`);
      parts.push(`<span class="cm-quota-mini-dot ${tone}"></span><span>Claude ${rem}%</span>`);
    }
    if (hasClaudeCli && cliq && cliwin) {
      const rem = Math.max(0, Math.min(100, Math.round(cliwin.remaining_percent)));
      const tone = quotaTone(rem);
      const resetText = formatResetCountdown(cliwin.resets_at, cliwin.reset_expired, cliwin.reset_state);
      tips.push(`${planLabel(cliq.plan_type)} 官方 CLI · ${cliwin.label} 剩余 ${rem}%（${resetText || quotaSourceLabel(cliq.source)}）`);
      if (parts.length > 0) parts.push(`<span class="cm-quota-mini-sep">|</span>`);
      parts.push(`<span class="cm-quota-mini-dot ${tone}"></span><span>CLI ${rem}%</span>`);
    }
    this.quotaMiniBtnEl.hidden = false;
    this.quotaMiniBtnEl.title = tips.join(' | ');
    this.quotaMiniBtnEl.innerHTML = parts.join('');
  }

  private renderSidebar(): void {
    const state = this.listState;
    if (!state) {
      this.railBodyEl.innerHTML = `<div class="cm-empty" style="min-height:180px;padding:16px"><div class="cm-empty-desc">正在加载 Gemini 派单记录...</div></div>`;
      this.railFooterEl.textContent = '';
      return;
    }

    const q = this.searchQuery;
    const chunks: string[] = [];

    // 1. Pinned pending approvals strip
    const pending = state.pending_dispatches || [];
    if (pending.length > 0) {
      chunks.push(`
        <div class="cm-pending-strip">
          <div class="cm-pending-strip-head">
            <span class="cm-pending-strip-head-left">${ICONS.bell}<span>待审批派单</span></span>
            <span>${pending.length}</span>
          </div>
          ${pending
            .map((p: PendingDispatchCard) => {
              const active = this.viewMode === 'detail' && p.session_key === this.selectedSessionKey;
              return `
                <button type="button" class="cm-pending-chip-item ${active ? 'active' : ''}"
                  data-action="select-session" data-dispatch-id="${escapeHtml(p.dispatch_id)}" data-session-key="${escapeHtml(p.session_key)}">
                  <div class="cm-pending-chip-title">${escapeHtml(cleanTitle(p.objective || '待审批派单'))}</div>
                  <div class="cm-pending-chip-meta">
                    <span>${escapeHtml(p.project_name)}</span>
                    <span>·</span>
                    <span>${escapeHtml(p.model)}</span>
                    <span>·</span>
                    <span>${p.sandbox === 'workspace-write' ? '可写' : '只读'}</span>
                  </div>
                </button>
              `;
            })
            .join('')}
        </div>
      `);
    }

    // 2. Project tree
    let visibleSessions = 0;
    for (const proj of state.projects || []) {
      const matched = proj.sessions.filter((s) => {
        if (!q) return true;
        return (
          proj.project_name.toLowerCase().includes(q) ||
          s.title.toLowerCase().includes(q) ||
          (s.human_summary || '').toLowerCase().includes(q) ||
          (s.source_conversation || '').toLowerCase().includes(q) ||
          s.model.toLowerCase().includes(q) ||
          (s.thread_id || '').toLowerCase().includes(q)
        );
      });
      if (matched.length === 0) continue;
      visibleSessions += matched.length;
      const collapsed = !q && this.collapsedProjects.has(proj.project_name);

      chunks.push(`
        <div class="cm-project-group">
          <button type="button" class="cm-project-header" data-action="toggle-project" data-project="${escapeHtml(proj.project_name)}">
            <span class="cm-project-chev">${collapsed ? ICONS.chevronRight : ICONS.chevronDown}</span>
            <span class="cm-project-folder">${ICONS.folder}</span>
            <span class="cm-project-name" title="${escapeHtml(proj.work_dir)}">${escapeHtml(proj.project_name)}</span>
            <span class="cm-project-count">${matched.length}</span>
          </button>
          ${
            collapsed
              ? ''
              : `<div class="cm-session-list">
                  ${matched
                    .map((s) => {
                      const active = this.viewMode === 'detail' && s.session_key === this.selectedSessionKey;
                      const labelTitle = cleanTitle(s.title);
                      return `
                        <button type="button" class="cm-session-item ${active ? 'active' : ''}"
                          data-action="select-session" data-session-key="${escapeHtml(s.session_key)}">
                          <div class="cm-session-row1">
                            <span class="cm-session-title" title="${escapeHtml(labelTitle)}">${escapeHtml(labelTitle)}</span>
                            <span class="cm-dot ${escapeHtml(s.status)}" title="${escapeHtml(statusLabel(s.status))}"></span>
                          </div>
                          <div class="cm-session-row2">
                            <span class="cm-session-flow-icon">${ICONS.antigravityMini}${ICONS.arrowRight}${providerIcon(providerOf(s), true)}</span>
                            <span>${escapeHtml(s.model)}</span>
                            <span>·</span>
                            <span>${s.round_count}轮</span>
                            <span>·</span>
                            <span>${escapeHtml(formatShortTime(s.updated_at))}</span>
                          </div>
                        </button>
                      `;
                    })
                    .join('')}
                </div>`
          }
        </div>
      `);
    }

    if (visibleSessions === 0) {
      chunks.push(`
        <div class="cm-empty" style="min-height:160px;padding:18px 10px">
          <div class="cm-empty-desc">${q ? '没有匹配的派单记录' : '暂无 Gemini 派单记录'}</div>
        </div>
      `);
    }

    this.railBodyEl.innerHTML = chunks.join('');
    this.railFooterEl.innerHTML = `
      <span>仅限 Gemini 派单</span>
      <span>${state.total_sessions} 个会话${state.running_count > 0 ? ` · ${state.running_count} 运行中` : ''}</span>
    `;
  }

  private renderHeader(): void {
    if (this.viewMode === 'overview') {
      const st = this.listState;
      this.topbarTitleEl.textContent = 'Codex 全局协作总览';
      this.topbarMetaEl.textContent = st
        ? `共 ${st.projects.length} 个项目 · ${st.total_sessions} 个 Gemini 派单会话${st.running_count > 0 ? ` · ${st.running_count} 个执行中` : ''}${st.pending_count > 0 ? ` · ${st.pending_count} 个待审批` : ''}`
        : '多对话、多项目实时进度与 Codex 额度指挥台';
      this.topbarQuickActionsEl.innerHTML = '';
      return;
    }

    const s = this.currentSession;
    if (!s) {
      this.topbarTitleEl.textContent = 'Codex Monitor';
      this.topbarMetaEl.textContent = '仅展示 Gemini 委派给 Codex 的会话与待审批派单';
      this.topbarQuickActionsEl.innerHTML = '';
      return;
    }

    this.topbarTitleEl.textContent = s.project_name || 'Codex Monitor';
    const count = this.listState?.projects
      .flatMap((p) => p.sessions)
      .find((row) => row.session_key === s.session_key)?.round_count;
    const prov = providerOf(s);
    const metaParts = [
      s.source_conversation ? `对话：${s.source_conversation}` : `Antigravity → ${providerName(prov)}`,
      s.model,
      s.effort,
      sandboxLabel(s.sandbox) + '沙箱',
      `${count ?? s.rounds.length} 轮`,
    ].filter(Boolean);
    this.topbarMetaEl.textContent = metaParts.join(' · ');

    const quickBtns: string[] = [];
    if (s.thread_id) {
      quickBtns.push(`
        <button class="cm-icon-btn" type="button" data-action="copy"
          data-copy-text="${escapeHtml(s.thread_id)}" data-copy-label="Session ID"
          title="复制 ${providerName(prov)} Session ID: ${escapeHtml(s.thread_id)}">
          ${ICONS.copy}
        </button>
      `);
    }
    this.topbarQuickActionsEl.innerHTML = quickBtns.join('');
  }

  private renderMain(autoScroll: boolean): void {
    if (this.viewMode === 'overview') {
      this.timelineInnerEl.classList.remove('cm-timeline-inner');
      this.timelineInnerEl.classList.add('cm-overview');
      this.renderOverview();
      return;
    }
    this.timelineInnerEl.classList.remove('cm-overview');
    this.timelineInnerEl.classList.add('cm-timeline-inner');
    this.renderTimeline(autoScroll);
  }

  private renderQuotaWindow(win: QuotaWindow): string {
    const rem = Math.max(0, Math.min(100, Math.round(win.remaining_percent)));
    const used = Math.max(0, Math.min(100, Math.round(win.used_percent)));
    const tone = quotaTone(rem);
    const resetText = formatResetCountdown(win.resets_at, win.reset_expired, win.reset_state);
    return `
      <div class="cm-quota-win">
        <div class="cm-quota-win-head">
          <span class="cm-quota-win-label">${escapeHtml(win.label)}</span>
          <span class="cm-quota-win-val">
            <span class="cm-quota-pct ${tone}">剩余 ${rem}%</span>
            <span>已用 ${used}%${resetText ? ` · ${escapeHtml(resetText)}` : ''}</span>
          </span>
        </div>
        <div class="cm-quota-bar-track">
          <div class="cm-quota-bar-fill ${tone}" style="width:${rem}%"></div>
        </div>
      </div>
    `;
  }

  private renderOverview(): void {
    const st = this.listState;
    const q = this.quota;

    // 1. Quota Card
    const windows: QuotaWindow[] = [];
    if (q?.primary) windows.push(q.primary);
    if (q?.secondary) windows.push(q.secondary);
    const updatedClock = formatClockTime(q?.captured_at);
    const creditsHtml =
      q?.credits?.has_credits && !q.credits.unlimited
        ? `<span>· 附加余额 ${escapeHtml(q.credits.balance)}</span>`
        : '';

    const usageSummary = st?.usage_summary;
    const winUsage = usageSummary?.current_window;
    const est = usageSummary?.estimate;

    const estimateHtml = est
      ? `<div class="cm-quota-estimate">
          <div class="cm-quota-est-main">
            <span>按本周期均值粗估：剩余 <strong>${Math.round(est.basis_remaining_percent)}%</strong> ≈ <strong>约 ${formatTokens(est.estimated_remaining_total_tokens)}</strong> 总 Token</span>
            <span class="cm-quota-est-sub">（约 ${formatTokens(est.estimated_remaining_output_tokens)} 输出 · 约 ${est.estimated_remaining_runs} 次同类派单）</span>
          </div>
          <div class="cm-quota-est-note">${escapeHtml(est.caveat)}</div>
        </div>`
      : winUsage
        ? `<div class="cm-quota-estimate">
            <div class="cm-quota-est-main">
              <span>本周期 Gemini 派单已消耗 <strong>${formatTokens(winUsage.total_tokens)}</strong> Token（缓存命中 ${Math.round(winUsage.cache_hit_rate)}% · 输出 ${formatTokens(winUsage.output_tokens)}）</span>
            </div>
          </div>`
        : '';

    const claudeQ = this.claudeQuota ?? st?.quota_by_provider?.claude_agy ?? null;
    const claudeProviderMeta = st?.providers?.find((p) => p.id === 'claude_agy');
    const allSessionsForQuota: SessionSummary[] = (st?.projects || []).flatMap((p) => p.sessions);
    const hasClaudeSessions = allSessionsForQuota.some((s) => providerOf(s) === 'claude_agy');
    const showClaudeQuota = Boolean(
      claudeQ?.available || hasClaudeSessions || claudeProviderMeta?.available,
    );
    const claudeWindows: QuotaWindow[] = [];
    if (claudeQ?.primary) claudeWindows.push(claudeQ.primary);
    if (claudeQ?.secondary) claudeWindows.push(claudeQ.secondary);
    const claudeUpdatedClock = formatClockTime(claudeQ?.captured_at);
    const claudeUsageSummary = st?.usage_summary_by_provider?.claude_agy;
    const claudeWinUsage = claudeUsageSummary?.current_window;
    const claudeEst = claudeUsageSummary?.estimate;
    const claudeEstimateHtml = claudeEst
      ? `<div class="cm-quota-estimate">
          <div class="cm-quota-est-main">
            <span>按本周期均值粗估：剩余 <strong>${Math.round(claudeEst.basis_remaining_percent)}%</strong> ≈ <strong>约 ${formatTokens(claudeEst.estimated_remaining_total_tokens)}</strong> 总 Token</span>
            <span class="cm-quota-est-sub">（约 ${formatTokens(claudeEst.estimated_remaining_output_tokens)} 输出 · 约 ${claudeEst.estimated_remaining_runs} 次同类派单）</span>
          </div>
          <div class="cm-quota-est-note">${escapeHtml(claudeEst.caveat)}</div>
        </div>`
      : claudeWinUsage
        ? `<div class="cm-quota-estimate">
            <div class="cm-quota-est-main">
              <span>本周期 Claude 派单已消耗 <strong>${formatTokens(claudeWinUsage.total_tokens)}</strong> Token（缓存命中 ${Math.round(claudeWinUsage.cache_hit_rate)}% · 输出 ${formatTokens(claudeWinUsage.output_tokens)}）</span>
            </div>
          </div>`
        : '';

    const claudeQuotaBlock = showClaudeQuota
      ? `<div class="cm-quota-divider"></div>
         <div class="cm-quota-sub-head">
           <div class="cm-quota-title-row">
             ${ICONS.claudeMini}
             <span class="cm-quota-title">Claude 剩余额度</span>
             <span class="cm-engine-pill claude">Google 订阅</span>
           </div>
           <div class="cm-quota-meta-row">
             <span>${claudeQ ? escapeHtml(quotaSourceLabel(claudeQ.source)) : '未校准'}${claudeUpdatedClock ? ` · ${escapeHtml(claudeUpdatedClock)}` : ''}${claudeQ?.stale ? ' · 待刷新' : ''}</span>
             <button type="button" class="cm-btn cm-btn-ghost ${this.claudeQuotaLoading ? 'spinning' : ''}"
               data-action="refresh-quota" data-provider="claude_agy" ${this.claudeQuotaLoading ? 'disabled' : ''}>
               ${ICONS.refresh}<span>${this.claudeQuotaLoading ? '校准中...' : '刷新 Claude'}</span>
             </button>
           </div>
         </div>
         ${
           claudeQ && claudeQ.available && claudeWindows.length > 0
             ? `<div class="cm-quota-windows">${claudeWindows.map((w) => this.renderQuotaWindow(w)).join('')}</div>`
             : `<div class="cm-approval-context">${escapeHtml(claudeQ?.error || '点击右侧「刷新 Claude」可免 Token 获取 Google 订阅 Claude 剩余额度。')}</div>`
         }
         ${claudeEstimateHtml}`
      : '';

    const claudeCliQ = this.claudeCliQuota ?? st?.quota_by_provider?.claude_cli ?? null;
    const claudeCliProviderMeta = st?.providers?.find((p) => p.id === 'claude_cli');
    const hasClaudeCliSessions = allSessionsForQuota.some((s) => providerOf(s) === 'claude_cli');
    const showClaudeCliQuota = Boolean(
      claudeCliQ?.available || hasClaudeCliSessions || claudeCliProviderMeta?.available,
    );
    const claudeCliWindows: QuotaWindow[] = [];
    if (claudeCliQ?.primary) claudeCliWindows.push(claudeCliQ.primary);
    if (claudeCliQ?.secondary) claudeCliWindows.push(claudeCliQ.secondary);
    const claudeCliUpdatedClock = formatClockTime(claudeCliQ?.captured_at);
    const claudeCliUsageSummary = st?.usage_summary_by_provider?.claude_cli;
    const claudeCliWinUsage = claudeCliUsageSummary?.current_window;
    const claudeCliEst = claudeCliUsageSummary?.estimate;
    const claudeCliEstimateHtml = claudeCliEst
      ? `<div class="cm-quota-estimate">
          <div class="cm-quota-est-main">
            <span>按本周期均值粗估：剩余 <strong>${Math.round(claudeCliEst.basis_remaining_percent)}%</strong> ≈ <strong>约 ${formatTokens(claudeCliEst.estimated_remaining_total_tokens)}</strong> 总 Token</span>
            <span class="cm-quota-est-sub">（约 ${formatTokens(claudeCliEst.estimated_remaining_output_tokens)} 输出 · 约 ${claudeCliEst.estimated_remaining_runs} 次同类派单）</span>
          </div>
          <div class="cm-quota-est-note">${escapeHtml(claudeCliEst.caveat)}</div>
        </div>`
      : claudeCliWinUsage
        ? `<div class="cm-quota-estimate">
            <div class="cm-quota-est-main">
              <span>本周期官方 Claude CLI 派单已消耗 <strong>${formatTokens(claudeCliWinUsage.total_tokens)}</strong> Token（缓存命中 ${Math.round(claudeCliWinUsage.cache_hit_rate)}% · 输出 ${formatTokens(claudeCliWinUsage.output_tokens)}）</span>
            </div>
          </div>`
        : '';

    const claudeCliQuotaBlock = showClaudeCliQuota
      ? `<div class="cm-quota-divider"></div>
         <div class="cm-quota-sub-head">
           <div class="cm-quota-title-row">
             ${ICONS.claudeMini}
             <span class="cm-quota-title">Claude Code 剩余额度</span>
             <span class="cm-engine-pill claude-cli">${escapeHtml(planLabel(claudeCliQ?.plan_type || 'claude_subscription'))} · 官方 CLI</span>
           </div>
           <div class="cm-quota-meta-row">
             <span>${claudeCliQ ? escapeHtml(quotaSourceLabel(claudeCliQ.source)) : '未同步'}${claudeCliUpdatedClock ? ` · ${escapeHtml(claudeCliUpdatedClock)}` : ''}${claudeCliQ?.stale && claudeCliQ?.available ? ' · 待同步' : ''}</span>
             <button type="button" class="cm-btn cm-btn-ghost ${this.claudeCliQuotaLoading ? 'spinning' : ''}"
               data-action="refresh-quota" data-provider="claude_cli" ${this.claudeCliQuotaLoading ? 'disabled' : ''}>
               ${ICONS.refresh}<span>${this.claudeCliQuotaLoading ? '校验中...' : '校验官方 CLI'}</span>
             </button>
           </div>
         </div>
         ${
           claudeCliQ && claudeCliQ.available && claudeCliWindows.length > 0
             ? `<div class="cm-quota-windows">${claudeCliWindows.map((w) => this.renderQuotaWindow(w)).join('')}</div>`
             : `<div class="cm-approval-context">${escapeHtml(claudeCliQ?.error || claudeCliQ?.note || '执行一次官方 Claude Code 派单后将自动同步 5 小时/周限额（免额外 Token）。')}</div>`
         }
         ${claudeCliEstimateHtml}`
      : '';

    const geminiQ = this.geminiQuota ?? st?.quota_by_provider?.gemini_agy ?? null;
    const geminiProviderMeta = st?.providers?.find((p) => p.id === 'gemini_agy');
    const hasGeminiSessions = allSessionsForQuota.some((s) => providerOf(s) === 'gemini_agy');
    const showGeminiQuota = Boolean(
      geminiQ?.available || hasGeminiSessions || geminiProviderMeta?.available,
    );
    const geminiWindows: QuotaWindow[] = [];
    if (geminiQ?.primary) geminiWindows.push(geminiQ.primary);
    if (geminiQ?.secondary) geminiWindows.push(geminiQ.secondary);
    const geminiUpdatedClock = formatClockTime(geminiQ?.captured_at);
    const geminiUsageSummary = st?.usage_summary_by_provider?.gemini_agy;
    const geminiWinUsage = geminiUsageSummary?.current_window;
    const geminiEst = geminiUsageSummary?.estimate;
    const geminiEstimateHtml = geminiEst
      ? `<div class="cm-quota-estimate">
          <div class="cm-quota-est-main">
            <span>按本周期均值粗估：剩余 <strong>${Math.round(geminiEst.basis_remaining_percent)}%</strong> ≈ <strong>约 ${formatTokens(geminiEst.estimated_remaining_total_tokens)}</strong> 总 Token</span>
            <span class="cm-quota-est-sub">（约 ${formatTokens(geminiEst.estimated_remaining_output_tokens)} 输出 · 约 ${geminiEst.estimated_remaining_runs} 次同类派单）</span>
          </div>
          <div class="cm-quota-est-note">${escapeHtml(geminiEst.caveat)}</div>
        </div>`
      : geminiWinUsage
        ? `<div class="cm-quota-estimate">
            <div class="cm-quota-est-main">
              <span>本周期 Gemini 派单已消耗 <strong>${formatTokens(geminiWinUsage.total_tokens)}</strong> Token（缓存命中 ${Math.round(geminiWinUsage.cache_hit_rate)}% · 输出 ${formatTokens(geminiWinUsage.output_tokens)}）</span>
            </div>
          </div>`
        : '';

    const geminiQuotaBlock = showGeminiQuota
      ? `<div class="cm-quota-divider"></div>
         <div class="cm-quota-sub-head">
           <div class="cm-quota-title-row">
             ${ICONS.antigravityMini}
             <span class="cm-quota-title">Gemini 剩余额度</span>
             <span class="cm-engine-pill gemini">Google 订阅 · 共享主对话池</span>
           </div>
           <div class="cm-quota-meta-row">
             <span>${geminiQ ? escapeHtml(quotaSourceLabel(geminiQ.source)) : '未校准'}${geminiUpdatedClock ? ` · ${escapeHtml(geminiUpdatedClock)}` : ''}${geminiQ?.stale ? ' · 待刷新' : ''}</span>
             <button type="button" class="cm-btn cm-btn-ghost ${this.geminiQuotaLoading ? 'spinning' : ''}"
               data-action="refresh-quota" data-provider="gemini_agy" ${this.geminiQuotaLoading ? 'disabled' : ''}>
               ${ICONS.refresh}<span>${this.geminiQuotaLoading ? '校准中...' : '刷新 Gemini'}</span>
             </button>
           </div>
         </div>
         ${
           geminiQ && geminiQ.available && geminiWindows.length > 0
             ? `<div class="cm-quota-windows">${geminiWindows.map((w) => this.renderQuotaWindow(w)).join('')}</div>`
             : `<div class="cm-approval-context">${escapeHtml(geminiQ?.error || '点击右侧「刷新 Gemini」可免 Token 获取 Google 订阅 Gemini 池剩余额度（Carbon / Hydrogen 共用）。')}</div>`
         }
         ${geminiEstimateHtml}`
      : '';

    const quotaCardHtml = `
      <section class="cm-quota-card" aria-label="Codex 剩余额度">
        <div class="cm-quota-card-head">
          <div class="cm-quota-title-row">
            ${ICONS.gauge}
            <span class="cm-quota-title">Codex 剩余额度</span>
            <span class="cm-plan-pill">${escapeHtml(planLabel(q?.plan_type))}</span>
          </div>
          <div class="cm-quota-meta-row">
            <span>${q ? escapeHtml(quotaSourceLabel(q.source)) : '加载中'}${updatedClock ? ` · ${escapeHtml(updatedClock)}` : ''}</span>
            ${creditsHtml}
            <button type="button" class="cm-btn cm-btn-ghost ${this.quotaLoading ? 'spinning' : ''}"
              data-action="refresh-quota" ${this.quotaLoading ? 'disabled' : ''}>
              ${ICONS.refresh}<span>${this.quotaLoading ? '校准中...' : '刷新额度'}</span>
            </button>
          </div>
        </div>
        ${
          q && q.available && windows.length > 0
            ? `<div class="cm-quota-windows">${windows.map((w) => this.renderQuotaWindow(w)).join('')}</div>`
            : `<div class="cm-approval-context">${escapeHtml(q?.error || '尚未读取到本地额度快照，点击右上角「刷新额度」可免 Token 实时校准。')}</div>`
        }
        ${estimateHtml}
        ${geminiQuotaBlock}
        ${claudeQuotaBlock}
        ${claudeCliQuotaBlock}
      </section>
    `;

    // 2. KPI Summary Card
    const allSessions: SessionSummary[] = (st?.projects || []).flatMap((p) => p.sessions);
    const runningCount = allSessions.filter((s) => s.status === 'running').length;
    const pendingCount = allSessions.filter((s) => s.has_pending_approval || s.status === 'pending_approval').length;
    const completedCount = allSessions.filter((s) => s.status === 'completed').length;

    const kpiCardHtml = `
      <section class="cm-kpi-card" aria-label="并行任务统计">
        <div class="cm-quota-title-row">
          ${ICONS.antigravity}
          <span class="cm-quota-title">跨对话并行进度</span>
        </div>
        <div class="cm-kpi-grid">
          <button type="button" class="cm-kpi-tile ${this.overviewFilter === 'running' ? 'active' : ''}" data-action="set-overview-filter" data-filter="running">
            <span class="cm-kpi-num running">${runningCount}</span>
            <span class="cm-kpi-label">执行中</span>
          </button>
          <button type="button" class="cm-kpi-tile ${this.overviewFilter === 'pending_approval' ? 'active' : ''}" data-action="set-overview-filter" data-filter="pending_approval">
            <span class="cm-kpi-num pending">${pendingCount}</span>
            <span class="cm-kpi-label">待你审批</span>
          </button>
          <button type="button" class="cm-kpi-tile ${this.overviewFilter === 'completed' ? 'active' : ''}" data-action="set-overview-filter" data-filter="completed">
            <span class="cm-kpi-num">${completedCount}</span>
            <span class="cm-kpi-label">已完成</span>
          </button>
          <button type="button" class="cm-kpi-tile ${this.overviewFilter === 'all' ? 'active' : ''}" data-action="set-overview-filter" data-filter="all">
            <span class="cm-kpi-num">${allSessions.length}</span>
            <span class="cm-kpi-label">全部会话</span>
          </button>
        </div>
      </section>
    `;

    // 3. Filter & sort sessions
    const qText = this.searchQuery;
    const filtered = allSessions
      .filter((s) => {
        if (this.overviewFilter === 'running' && s.status !== 'running') return false;
        if (this.overviewFilter === 'pending_approval' && !(s.has_pending_approval || s.status === 'pending_approval')) return false;
        if (this.overviewFilter === 'completed' && s.status !== 'completed') return false;
        if (!qText) return true;
        return (
          s.project_name.toLowerCase().includes(qText) ||
          s.title.toLowerCase().includes(qText) ||
          (s.human_summary || '').toLowerCase().includes(qText) ||
          (s.source_conversation || '').toLowerCase().includes(qText) ||
          s.model.toLowerCase().includes(qText)
        );
      })
      .sort((a, b) => {
        const ra = statusRank(a.has_pending_approval ? 'pending_approval' : a.status);
        const rb = statusRank(b.has_pending_approval ? 'pending_approval' : b.status);
        if (ra !== rb) return ra - rb;
        return b.updated_at.localeCompare(a.updated_at);
      });

    const toolbarHtml = `
      <div class="cm-overview-toolbar">
        <div class="cm-filter-pills">
          <button type="button" class="cm-filter-pill ${this.overviewFilter === 'all' ? 'active' : ''}" data-action="set-overview-filter" data-filter="all">全部 (${allSessions.length})</button>
          <button type="button" class="cm-filter-pill ${this.overviewFilter === 'running' ? 'active' : ''}" data-action="set-overview-filter" data-filter="running">执行中 (${runningCount})</button>
          <button type="button" class="cm-filter-pill ${this.overviewFilter === 'pending_approval' ? 'active' : ''}" data-action="set-overview-filter" data-filter="pending_approval">待审批 (${pendingCount})</button>
          <button type="button" class="cm-filter-pill ${this.overviewFilter === 'completed' ? 'active' : ''}" data-action="set-overview-filter" data-filter="completed">已完成 (${completedCount})</button>
        </div>
        <span class="cm-approval-hint">点任意卡片直接进入实时命令流或审批面板</span>
      </div>
    `;

    const cardsHtml =
      filtered.length > 0
        ? `<div class="cm-overview-grid">${filtered.map((s) => this.renderOverviewTaskCard(s)).join('')}</div>`
        : `<div class="cm-empty" style="min-height:200px"><div class="cm-empty-desc">当前筛选条件下没有 Gemini 派单任务</div></div>`;

    const projectTotalTokens = (p: MonitorListState['projects'][number]): number =>
      (p.usage_by_provider?.codex?.total_tokens ?? p.usage?.total_tokens ?? 0) +
      (p.usage_by_provider?.claude_agy?.total_tokens ?? 0) +
      (p.usage_by_provider?.gemini_agy?.total_tokens ?? 0) +
      (p.usage_by_provider?.claude_cli?.total_tokens ?? 0);

    const projectsWithUsage = (st?.projects || [])
      .filter((p) => projectTotalTokens(p) > 0)
      .sort((a, b) => projectTotalTokens(b) - projectTotalTokens(a));
    const totalAllTokens = projectsWithUsage.reduce((acc, p) => acc + projectTotalTokens(p), 0);
    const allTime = usageSummary?.all_time;
    const claudeAllTime = claudeUsageSummary?.all_time;
    const geminiAllTime = geminiUsageSummary?.all_time;
    const claudeCliAllTime = claudeCliUsageSummary?.all_time;

    const projectUsageCardHtml =
      projectsWithUsage.length > 0
        ? `<section class="cm-project-usage-card" aria-label="按项目 Token 与缓存消耗统计">
            <div class="cm-project-usage-head">
              <div class="cm-quota-title-row">
                ${ICONS.folder}
                <span class="cm-quota-title">按项目 Token 与缓存消耗</span>
              </div>
              <span class="cm-project-usage-total">${[
                allTime
                  ? `Codex ${formatTokens(allTime.total_tokens)}（缓存 ${Math.round(allTime.cache_hit_rate)}% · 输出 ${formatTokens(allTime.output_tokens)}）`
                  : '',
                geminiAllTime
                  ? `Gemini ${formatTokens(geminiAllTime.total_tokens)}（缓存 ${Math.round(geminiAllTime.cache_hit_rate)}% · 输出 ${formatTokens(geminiAllTime.output_tokens)}）`
                  : '',
                claudeAllTime
                  ? `Claude ${formatTokens(claudeAllTime.total_tokens)}（缓存 ${Math.round(claudeAllTime.cache_hit_rate)}% · 输出 ${formatTokens(claudeAllTime.output_tokens)}）`
                  : '',
                claudeCliAllTime
                  ? `官方 CLI ${formatTokens(claudeCliAllTime.total_tokens)}（缓存 ${Math.round(claudeCliAllTime.cache_hit_rate)}% · 输出 ${formatTokens(claudeCliAllTime.output_tokens)}）`
                  : '',
              ]
                .filter(Boolean)
                .join(' ｜ ')}</span>
            </div>
            <div class="cm-project-usage-rows">
              ${projectsWithUsage
                .map((p) => {
                  const cu = p.usage_by_provider?.codex ?? p.usage ?? null;
                  const au = p.usage_by_provider?.claude_agy ?? null;
                  const gu = p.usage_by_provider?.gemini_agy ?? null;
                  const cliu = p.usage_by_provider?.claude_cli ?? null;
                  const combinedTokens = projectTotalTokens(p);
                  const totalRounds = (cu?.round_count ?? 0) + (au?.round_count ?? 0) + (gu?.round_count ?? 0) + (cliu?.round_count ?? 0);
                  const share = totalAllTokens > 0 ? Math.max(4, Math.round((combinedTokens / totalAllTokens) * 100)) : 0;
                  const detailParts: string[] = [];
                  if (cu && cu.total_tokens > 0) {
                    detailParts.push(`Codex ${formatTokens(cu.total_tokens)}（缓存 ${Math.round(cu.cache_hit_rate)}%）`);
                  }
                  if (gu && gu.total_tokens > 0) {
                    detailParts.push(`Gemini ${formatTokens(gu.total_tokens)}（缓存 ${Math.round(gu.cache_hit_rate)}%）`);
                  }
                  if (au && au.total_tokens > 0) {
                    detailParts.push(`Claude ${formatTokens(au.total_tokens)}（缓存 ${Math.round(au.cache_hit_rate)}%）`);
                  }
                  if (cliu && cliu.total_tokens > 0) {
                    detailParts.push(`官方 CLI ${formatTokens(cliu.total_tokens)}（缓存 ${Math.round(cliu.cache_hit_rate)}%）`);
                  }
                  return `
                    <div class="cm-project-usage-row">
                      <div class="cm-project-usage-top">
                        <span class="cm-project-usage-name" title="${escapeHtml(p.project_name)}">${escapeHtml(p.project_name)} <span class="cm-project-usage-rounds">(${totalRounds}轮)</span></span>
                        <strong class="cm-project-usage-sum">${formatTokens(combinedTokens)}</strong>
                      </div>
                      <div class="cm-project-usage-track">
                        <div class="cm-project-usage-fill" style="width:${share}%"></div>
                      </div>
                      ${
                        detailParts.length > 0
                          ? `<div class="cm-project-usage-nums">${detailParts
                              .map((part) => `<span class="cm-project-usage-engine">${escapeHtml(part)}</span>`)
                              .join('<span class="cm-project-usage-sep">·</span>')}</div>`
                          : ''
                      }
                    </div>
                  `;
                })
                .join('')}
            </div>
          </section>`
        : '';

    this.timelineInnerEl.innerHTML = `
      <div class="cm-overview-hero">
        ${quotaCardHtml}
        ${kpiCardHtml}
      </div>
      ${projectUsageCardHtml}
      ${toolbarHtml}
      ${cardsHtml}
    `;
  }

  private renderOverviewTaskCard(s: SessionSummary): string {
    const isPending = s.has_pending_approval || s.status === 'pending_approval';
    const displayStatus = isPending ? 'pending_approval' : s.status;
    const stats: string[] = [];
    if (s.command_count) stats.push(`${s.command_count} 条命令`);
    if (s.web_search_count) stats.push(`${s.web_search_count} 次检索`);
    const dur = formatDuration(s.elapsed_seconds);
    if (dur) stats.push(dur);
    if (s.usage && s.usage.total_tokens > 0) {
      stats.push(`${formatTokens(s.usage.total_tokens)} tok · ${Math.round(s.usage.cache_hit_rate)}% 缓存`);
    }
    const busy = s.latest_dispatch_id ? this.busyDispatches.has(s.latest_dispatch_id) : false;

    return `
      <article class="cm-task-card ${isPending ? 'is-pending' : ''}" data-action="select-session"
        data-session-key="${escapeHtml(s.session_key)}"
        ${s.pending_dispatch_id ? `data-dispatch-id="${escapeHtml(s.pending_dispatch_id)}"` : ''}>
        <div class="cm-task-card-top">
          <div class="cm-breadcrumb" title="${escapeHtml(s.project_name)}${s.source_conversation ? ` / ${escapeHtml(s.source_conversation)}` : ''}">
            <span class="cm-breadcrumb-proj">${ICONS.folder}<span>${escapeHtml(s.project_name)}</span></span>
            ${
              s.source_conversation
                ? `<span class="cm-breadcrumb-sep">/</span><span class="cm-breadcrumb-conv">${escapeHtml(s.source_conversation)}</span>`
                : ''
            }
          </div>
          <span class="cm-status-badge ${escapeHtml(displayStatus)}">
            <span class="cm-dot ${escapeHtml(displayStatus)}"></span>
            <span>${escapeHtml(statusLabel(displayStatus))}</span>
          </span>
        </div>

        <div class="cm-task-title" title="${escapeHtml(cleanTitle(s.title))}">${escapeHtml(cleanTitle(s.title))}</div>

        ${
          s.human_summary
            ? `<div class="cm-task-summary">${escapeHtml(s.human_summary)}</div>`
            : `<div class="cm-task-summary" style="color:var(--cm-text-tertiary)">暂无白话摘要，点击卡片查看派单指令与执行细节。</div>`
        }

        ${
          !isPending && s.latest_activity
            ? s.status === 'running'
              ? `<div class="cm-task-activity is-live" title="${escapeHtml(s.latest_activity)}"><span class="cm-dot running"></span><span class="cm-task-activity-text">${escapeHtml(s.latest_activity)}</span></div>`
              : `<div class="cm-task-outcome" title="${escapeHtml(s.latest_activity)}">${escapeHtml(s.latest_activity)}</div>`
            : ''
        }

        <div class="cm-task-foot">
          <div class="cm-task-meta">
            ${
              providerOf(s) === 'gemini_agy'
                ? `<span class="cm-engine-pill gemini">${ICONS.antigravityMini}<span>Gemini</span></span>`
                : providerOf(s) === 'claude_cli'
                  ? `<span class="cm-engine-pill claude-cli">${ICONS.claudeMini}<span>Claude Code</span></span>`
                  : providerOf(s) === 'claude_agy'
                    ? `<span class="cm-engine-pill claude">${ICONS.claudeMini}<span>Claude</span></span>`
                    : ''
            }
            <span>${escapeHtml(s.model)} · ${escapeHtml(s.effort)}</span>
            <span class="cm-sandbox-pill ${s.sandbox === 'workspace-write' ? 'workspace-write' : 'read-only'}">${escapeHtml(sandboxLabel(s.sandbox))}</span>
            ${stats.length ? `<span>· ${escapeHtml(stats.join(' · '))}</span>` : ''}
          </div>
          <div class="cm-task-actions">
            ${
              s.status === 'running' && s.latest_dispatch_id && s.latest_pid
                ? `<button type="button" class="cm-btn cm-btn-stop" data-action="cancel-dispatch"
                    data-dispatch-id="${escapeHtml(s.latest_dispatch_id)}" ${busy ? 'disabled' : ''}>
                    ${ICONS.stop}<span>停止</span>
                  </button>`
                : ''
            }
            <button type="button" class="cm-btn ${isPending ? 'cm-btn-approve' : 'cm-btn-ghost'}"
              data-action="select-session"
              data-session-key="${escapeHtml(s.session_key)}"
              ${s.pending_dispatch_id ? `data-dispatch-id="${escapeHtml(s.pending_dispatch_id)}"` : ''}>
              <span>${isPending ? '去审批' : '查看详情'}</span>
            </button>
          </div>
        </div>
      </article>
    `;
  }

  public setUpdateInfo(info: UpdateInfo | null): void {
    this.updateInfo = info;
    if (info?.update_available) {
      this.updateDismissed = false;
    }
    this.renderUpdateToast();
  }

  private renderUpdateToast(): void {
    const info = this.updateInfo;
    if (
      !info ||
      !info.update_available ||
      this.updateDismissed ||
      this.surface === 'inline' ||
      this.surface === 'offer'
    ) {
      this.updateToastEl.hidden = true;
      this.updateToastEl.innerHTML = '';
      return;
    }
    this.updateToastEl.hidden = false;
    if (this.updateState === 'installed') {
      this.updateToastEl.innerHTML = `
        <div class="cm-update-toast-head">
          <span class="cm-update-toast-title">${ICONS.check}<span>已更新至 v${escapeHtml(info.latest_version)}</span></span>
          <button type="button" class="cm-icon-btn cm-update-close" data-action="dismiss-update" title="关闭">${ICONS.x}</button>
        </div>
        <div class="cm-update-toast-desc">${escapeHtml(this.updateInstalledMsg)}</div>
      `;
      return;
    }
    const busy = this.updateState === 'installing';
    this.updateToastEl.innerHTML = `
      <div class="cm-update-toast-head">
        <span class="cm-update-toast-title">${ICONS.sparkle}<span>Codex Monitor v${escapeHtml(info.latest_version)} 可更新</span></span>
        <button type="button" class="cm-icon-btn cm-update-close" data-action="dismiss-update" title="稍后再说" ${busy ? 'disabled' : ''}>${ICONS.x}</button>
      </div>
      <div class="cm-update-toast-desc">当前版本 v${escapeHtml(info.current_version)} · 来自 GitHub 最新版</div>
      <div class="cm-update-toast-actions">
        <a class="cm-btn cm-btn-ghost cm-update-btn" href="${escapeHtml(info.repo_url)}" data-external-link="${escapeHtml(info.repo_url)}">查看</a>
        <button type="button" class="cm-btn cm-btn-approve cm-update-btn" data-action="install-update" ${busy ? 'disabled' : ''}>
          ${busy ? '正在更新...' : '一键更新'}
        </button>
      </div>
    `;
  }

  public setOfferPayload(offer: OfferPayload | null): void {
    this.offerPayload = offer;
    this.offerStatus = 'idle';
    if (this.surface === 'offer') {
      this.renderMain(false);
    }
  }

  private renderOfferBar(): string {
    const o = this.offerPayload;
    if (!o) {
      return `
        <div class="cm-offer-bar">
          <div class="cm-offer-summary">正在准备派单建议...</div>
        </div>
      `;
    }
    const prov = providerOf(o);
    const targetName = providerName(prov);
    const busy = this.offerStatus === 'busy';
    const done = this.offerStatus === 'accepted' || this.offerStatus === 'dismissed';
    const needsHuman = o.surface === 'human_review' || o.independent_reviewer_available === false;
    if (needsHuman) {
      const isDeepDive = o.task_tier === 'carbon_deep_dive';
      const kickerText = isDeepDive
        ? `⚠ 建议留主对话 · ${escapeHtml(o.task_tier_label || o.task_tier)}`
        : `⚠ 需人工复核 · ${escapeHtml(o.task_tier_label || o.task_tier)}`;
      const pillText = isDeepDive ? 'Gemini 与外部池均已达保护线' : '无可用独立异族引擎';
      const badgeText = isDeepDive ? '建议留在主对话 Neon 处理' : '已阻止同族自审';
      return `
        <article class="cm-offer-bar is-done" data-provider="human_review">
          <div class="cm-offer-top">
            <div class="cm-offer-title-group">
              <span class="cm-offer-kicker">${kickerText}</span>
              <span class="cm-engine-pill claude">${pillText}</span>
            </div>
            <div class="cm-offer-btns">
              <span class="cm-offer-state is-dismissed">${ICONS.shieldWarn}<span>${badgeText}</span></span>
            </div>
          </div>
          <div class="cm-offer-summary">${escapeHtml(o.summary)}</div>
          <div class="cm-offer-foot">
            <span class="cm-offer-reason">${escapeHtml(o.advisory || o.routing_reason)}${o.quota_summary ? ` · ${escapeHtml(o.quota_summary)}` : ''}</span>
          </div>
        </article>
      `;
    }
    return `
      <article class="cm-offer-bar ${done ? 'is-done' : ''}" data-provider="${escapeHtml(prov)}">
        <div class="cm-offer-top">
          <div class="cm-offer-title-group">
            <span class="cm-offer-kicker">✦ 派单建议 · ${escapeHtml(o.task_tier_label || o.task_tier)}</span>
            <span class="cm-engine-pill ${enginePillClass(prov)}">${providerIcon(prov, true)}<span>${escapeHtml(targetName)} · ${escapeHtml(o.model)} (${escapeHtml(o.effort)}) · ${providerSubscription(prov)}</span></span>
          </div>
          <div class="cm-offer-btns">
            ${
              this.offerStatus === 'accepted'
                ? `<span class="cm-offer-state is-accepted">${ICONS.check}<span>已确认，正在弹出派单卡...</span></span>`
                : this.offerStatus === 'dismissed'
                  ? `<span class="cm-offer-state is-dismissed">${ICONS.x}<span>已跳过本次派单</span></span>`
                  : `<button type="button" class="cm-btn cm-btn-reject cm-offer-btn" data-action="offer-dismiss" ${busy ? 'disabled' : ''}>
                      ${ICONS.x}<span>跳过</span>
                    </button>
                    <button type="button" class="cm-btn cm-btn-approve cm-offer-btn" data-action="offer-accept" ${busy ? 'disabled' : ''}>
                      ${ICONS.check}<span>${busy ? '确认中...' : '弹出派单卡'}</span>
                    </button>`
            }
          </div>
        </div>
        <div class="cm-offer-summary">${escapeHtml(o.summary)}</div>
        <div class="cm-offer-foot">
          <span class="cm-offer-reason">${escapeHtml(o.routing_reason)}${o.quota_summary ? ` · ${escapeHtml(o.quota_summary)}` : ''}</span>
          ${done ? '' : '<span class="cm-offer-hint">不阻塞聊天：可先继续追问，决定后再点 ✓ / ✕</span>'}
        </div>
      </article>
    `;
  }

  private renderTimeline(autoScroll: boolean): void {
    if (this.surface === 'offer') {
      this.timelineInnerEl.innerHTML = this.renderOfferBar();
      return;
    }
    if (this.surface === 'inline' && (this.inlineState !== 'ready' || !this.inlineDispatchId)) {
      const title =
        this.inlineState === 'error'
          ? '无法加载该派单审批卡'
          : this.inlineState === 'cancelled'
            ? '派单已取消'
            : '正在生成待审批派单...';
      const desc =
        this.inlineMessage ||
        (this.inlineState === 'loading'
          ? '请稍候，待派单编号确认后才会显示审批按钮。'
          : '未生成可执行派单，已屏蔽其他待审批卡片以防误操作。');
      this.timelineInnerEl.innerHTML = `
        <div class="cm-empty" style="min-height:140px;padding:18px 14px">
          <div class="cm-empty-title">${escapeHtml(title)}</div>
          <div class="cm-empty-desc">${escapeHtml(desc)}</div>
        </div>
      `;
      return;
    }

    const session = this.currentSession;
    if (!session || session.rounds.length === 0) {
      this.timelineInnerEl.innerHTML = `
        <div class="cm-empty">
          <div class="cm-empty-icon">
            ${ICONS.antigravity}
            ${ICONS.codex}
          </div>
          <div class="cm-empty-title">Antigravity × Codex 协作监控台</div>
          <div class="cm-empty-desc">
            在左侧选择任意一条 Gemini 派单会话，或点左上角「总览」查看全部并行项目进度与 Codex 剩余额度；<br/>
            当 Gemini 发起新派单时，待审批卡片会自动弹出在这里。
          </div>
        </div>
      `;
      return;
    }

    const prevScrollTop = this.timelineEl.scrollTop;
    const isNearBottom =
      this.timelineEl.scrollHeight - this.timelineEl.scrollTop - this.timelineEl.clientHeight < 90;

    let visibleRounds = session.rounds;
    if (this.surface === 'inline') {
      visibleRounds = session.rounds.filter((r) => r.dispatch_id === this.inlineDispatchId);
      if (visibleRounds.length === 0) {
        this.timelineInnerEl.innerHTML = `
          <div class="cm-empty" style="min-height:140px;padding:18px 14px">
            <div class="cm-empty-title">未找到对应派单</div>
            <div class="cm-empty-desc">派单 ${escapeHtml(this.inlineDispatchId || '')} 尚未就绪或已被移除，已屏蔽其他卡片以防误操作。</div>
          </div>
        `;
        return;
      }
    }

    const matchingBanners = visibleRounds
      .map((r) => this.noticeBanners.get(r.dispatch_id))
      .filter((b): b is NoticeBanner => Boolean(b));
    const bannerHtml = matchingBanners.map((b) => this.renderNoticeBanner(b)).join('');

    const html =
      bannerHtml +
      visibleRounds
        .map((round) =>
          round.status === 'pending_approval'
            ? this.renderPendingApprovalRound(round)
            : this.renderDispatchedRound(round),
        )
        .join('');

    this.timelineInnerEl.innerHTML = html;

    if (autoScroll && (this.autoFollow || isNearBottom)) {
      this.timelineEl.scrollTop = this.timelineEl.scrollHeight;
    } else {
      this.timelineEl.scrollTop = prevScrollTop;
    }
  }

  private renderNoticeBanner(notice: NoticeBanner): string {
    return `
      <div class="cm-notice-banner tone-${escapeHtml(notice.tone)}" data-dispatch-id="${escapeHtml(notice.dispatchId)}" role="status">
        <div class="cm-notice-banner-main">
          <div class="cm-notice-banner-title">${escapeHtml(notice.title)}</div>
          <div class="cm-notice-banner-detail">${escapeHtml(notice.detail)}</div>
        </div>
        <div class="cm-notice-banner-actions">
          ${
            notice.copyText
              ? `<button type="button" class="cm-btn cm-btn-ghost" data-action="copy"
                  data-copy-text="${escapeHtml(notice.copyText)}" data-copy-label="审批回执">
                  ${ICONS.copy}<span>复制回执给 Gemini</span>
                </button>`
              : ''
          }
          <button type="button" class="cm-icon-btn" data-action="dismiss-notice" data-dispatch-id="${escapeHtml(notice.dispatchId)}" title="关闭提示">
            ${ICONS.x}
          </button>
        </div>
      </div>
    `;
  }

  private renderHumanSummaryBlock(round: DispatchRound): string {
    const summaryText = (round.human_summary || round.context_summary || '').trim();
    if (!summaryText) return '';
    return `
      <div class="cm-human-summary">
        <div class="cm-human-summary-head">
          <span class="cm-human-summary-tag">${ICONS.sparkle}<span>人话任务摘要</span></span>
          ${
            round.source_conversation
              ? `<span class="cm-conv-pill">${ICONS.chat}<span>${escapeHtml(round.source_conversation)}</span></span>`
              : ''
          }
        </div>
        <div class="cm-human-summary-body">${escapeHtml(summaryText)}</div>
      </div>
    `;
  }

  private renderPromptSection(round: DispatchRound, hasHumanSummary: boolean): string {
    const expandedPrompt = this.expandedPrompts.has(round.dispatch_id);
    const expandedTech = this.expandedTechPrompts.has(round.dispatch_id);
    const lineCount = Number.isFinite(Number(round.prompt_line_count)) ? Math.max(0, Math.trunc(Number(round.prompt_line_count))) : 0;
    const isLongPrompt = lineCount > 7 || round.prompt.length > 360;
    const targetName = providerName(providerOf(round));

    // When a plain-language summary is shown above, keep the dense technical prompt tucked into a crisp collapsible drawer
    if (hasHumanSummary) {
      return `
        <div class="cm-tech-prompt-drawer">
          <button type="button" class="cm-tech-prompt-toggle" data-action="toggle-tech-prompt" data-dispatch-id="${escapeHtml(round.dispatch_id)}">
            <span>发给 ${targetName} 的技术指令（共 ${lineCount} 行）</span>
            <span>${expandedTech ? ICONS.chevronDown : ICONS.chevronRight}</span>
          </button>
          ${
            expandedTech
              ? `<div class="cm-tech-prompt-body">
                  <div class="cm-prompt-preview">${escapeHtml(round.prompt || '(历史派单正文未记录)')}</div>
                  ${fullPromptButton(round)}
                </div>`
              : ''
          }
        </div>
      `;
    }

    return `
      <div class="cm-approval-prompt-box">
        <div class="cm-approval-prompt-label">
          <span>发给 ${targetName} 的派单指令</span>
          <span>${lineCount} 行</span>
        </div>
        <div class="cm-prompt-preview ${isLongPrompt && !expandedPrompt ? 'collapsed' : ''}">${escapeHtml(round.prompt || '(历史派单正文未记录)')}</div>
        ${fullPromptButton(round)}
        ${
          isLongPrompt
            ? `<button type="button" class="cm-expand-link" data-action="toggle-prompt" data-dispatch-id="${escapeHtml(round.dispatch_id)}">
                ${expandedPrompt ? '收起派单内容' : `展开完整派单内容（共 ${lineCount} 行）`}
              </button>`
            : ''
        }
      </div>
    `;
  }

  private renderPendingApprovalRound(round: DispatchRound): string {
    const origProv = providerOf(round);
    const draft = this.drafts.get(round.dispatch_id) ?? {
      provider: origProv,
      model:
        round.model ||
        (origProv === 'claude_cli'
          ? 'claude-fable-5-2'
          : origProv === 'gemini_agy'
            ? 'gemini-4-carbon'
            : origProv === 'claude_agy'
              ? 'claude-opus-5-5'
              : 'gpt-6-astra'),
      effort: ((round.effort as EffortLevel) || 'high'),
      sandbox: origProv === 'gemini_agy' ? 'read-only' : round.sandbox === 'workspace-write' ? 'workspace-write' : 'read-only',
      fast_mode: origProv === 'codex' && Boolean(round.fast_mode),
      showReject: false,
      rejectReason: '',
    };
    const prov = draft.provider;
    const isClaudeAgy = prov === 'claude_agy';
    const isGeminiAgy = prov === 'gemini_agy';
    const isClaudeCli = prov === 'claude_cli';
    const isNonCodex = prov !== 'codex';
    const targetName = providerName(prov);
    const switchedProv = prov !== origProv;
    const busy = this.busyDispatches.has(round.dispatch_id);
    const claudeModelsFromState = this.listState?.available_models_by_provider?.claude_agy;
    const claudeProviderMeta = this.listState?.providers?.find((p) => p.id === 'claude_agy');
    const claudeEnabled = claudeProviderMeta ? claudeProviderMeta.available : true;
    const showClaudeGroup = Boolean((claudeEnabled && (claudeModelsFromState?.length || !claudeProviderMeta)) || isClaudeAgy);
    const claudeModels: ModelOption[] = claudeModelsFromState?.length
      ? claudeModelsFromState
      : CLAUDE_FALLBACK_MODELS;
    const geminiModelsFromState = this.listState?.available_models_by_provider?.gemini_agy;
    const geminiProviderMeta = this.listState?.providers?.find((p) => p.id === 'gemini_agy');
    const geminiEnabled = geminiProviderMeta ? geminiProviderMeta.available : true;
    const showGeminiGroup = Boolean((geminiEnabled && geminiModelsFromState?.length) || isGeminiAgy);
    const geminiModels: ModelOption[] = geminiModelsFromState?.length
      ? geminiModelsFromState
      : GEMINI_FALLBACK_MODELS;
    const claudeCliModelsFromState = this.listState?.available_models_by_provider?.claude_cli;
    const claudeCliProviderMeta = this.listState?.providers?.find((p) => p.id === 'claude_cli');
    const claudeCliEnabled = claudeCliProviderMeta ? claudeCliProviderMeta.available : true;
    const showClaudeCliGroup = Boolean((claudeCliEnabled && claudeCliModelsFromState?.length) || isClaudeCli);
    const claudeCliModels: ModelOption[] = claudeCliModelsFromState?.length
      ? claudeCliModelsFromState
      : CLAUDE_CLI_FALLBACK_MODELS;
    const codexModels: ModelOption[] = this.listState?.available_models_by_provider?.codex?.length
      ? this.listState.available_models_by_provider.codex
      : this.listState?.available_models?.length
        ? this.listState.available_models
        : [
            { slug: 'gpt-6.2-astra', display_name: 'GPT-6.2-Astra', description: '', efforts: DEFAULT_EFFORTS, provider: 'codex' },
            { slug: 'gpt-6.2-sol', display_name: 'GPT-6.2-Sol', description: '', efforts: DEFAULT_EFFORTS, provider: 'codex' },
            { slug: 'gpt-6-astra', display_name: 'GPT-6-Astra', description: '', efforts: DEFAULT_EFFORTS, provider: 'codex' },
            { slug: 'gpt-6-luna', display_name: 'GPT-6-Luna', description: '', efforts: DEFAULT_EFFORTS, provider: 'codex' },
          ];
    const activePool = isClaudeCli ? claudeCliModels : isGeminiAgy ? geminiModels : isClaudeAgy ? claudeModels : codexModels;
    const currentKey = `${prov}::${draft.model}`;
    const hasDraftModel = activePool.some((m) => m.slug === draft.model);
    const geminiOptionsHtml = geminiModels
      .map((m) => {
        const val = `gemini_agy::${m.slug}`;
        return `<option value="${escapeHtml(val)}" ${val === currentKey ? 'selected' : ''}>${escapeHtml(`${m.display_name} (${m.slug})`)}</option>`;
      })
      .join('');
    const claudeCliOptionsHtml = claudeCliModels
      .map((m) => {
        const val = `claude_cli::${m.slug}`;
        return `<option value="${escapeHtml(val)}" ${val === currentKey ? 'selected' : ''}>${escapeHtml(`${m.display_name} (${m.slug})`)}</option>`;
      })
      .join('');
    const claudeOptionsHtml = claudeModels
      .map((m) => {
        const val = `claude_agy::${m.slug}`;
        return `<option value="${escapeHtml(val)}" ${val === currentKey ? 'selected' : ''}>${escapeHtml(`${m.display_name} (${m.slug})`)}</option>`;
      })
      .join('');
    const codexOptionsHtml = codexModels
      .map((m) => {
        const val = `codex::${m.slug}`;
        return `<option value="${escapeHtml(val)}" ${val === currentKey ? 'selected' : ''}>${escapeHtml(m.slug)}</option>`;
      })
      .join('');
    const modelOptionsHtml = [
      ...(!hasDraftModel
        ? [`<option value="${escapeHtml(currentKey)}" selected>${escapeHtml(draft.model)}</option>`]
        : []),
      ...(showGeminiGroup
        ? [`<optgroup label="Google 订阅 · Gemini (Carbon/Hydrogen/Neon · 只读)">${geminiOptionsHtml}</optgroup>`]
        : []),
      ...(showClaudeCliGroup
        ? [`<optgroup label="Claude 订阅 · 官方 CLI (Fable/Opus/Sonnet)">${claudeCliOptionsHtml}</optgroup>`]
        : []),
      ...(showClaudeGroup
        ? [`<optgroup label="Google 订阅 · Claude">${claudeOptionsHtml}</optgroup>`]
        : []),
      `<optgroup label="ChatGPT Pro · Codex (GPT-6)">${codexOptionsHtml}</optgroup>`,
    ].join('');

    const activeModelMeta = activePool.find((m) => m.slug === draft.model);
    const supported = isClaudeCli
      ? (activeModelMeta?.efforts?.length ? activeModelMeta.efforts : CLAUDE_CLI_EFFORTS)
      : isGeminiAgy
        ? (activeModelMeta?.efforts?.length
            ? activeModelMeta.efforts
            : draft.model === 'gemini-4-carbon'
              ? GEMINI_CARBON_EFFORTS
              : GEMINI_EXTENDED_EFFORTS)
        : isClaudeAgy
          ? (activeModelMeta?.efforts?.length ? activeModelMeta.efforts : CLAUDE_EFFORTS)
          : (activeModelMeta?.efforts?.length ? activeModelMeta.efforts : DEFAULT_EFFORTS);
    const effortChoices = supported.includes(draft.effort) ? supported : [draft.effort, ...supported];
    const effortOptionsHtml = effortChoices
      .map(
        (ef) => `<option value="${escapeHtml(ef)}" ${ef === draft.effort ? 'selected' : ''}>${escapeHtml(ef)}</option>`,
      )
      .join('');

    const isWrite = draft.sandbox === 'workspace-write';
    const summaryHtml = this.renderHumanSummaryBlock(round);
    const hasHumanSummary = Boolean(summaryHtml);

    const contextFilesHtml = (round.context_files ?? [])
      .map(
        (fp) => `
          <span class="cm-chip cm-chip-mono clickable" data-action="open-file" data-file-path="${escapeHtml(fp)}" title="在侧栏打开 ${escapeHtml(fp)}">
            ${ICONS.file}<span>${escapeHtml(fp.split('/').pop() || fp)}</span>
          </span>
        `,
      )
      .join('');

    const sandboxPillText = isNonCodex
      ? isWrite
        ? 'workspace-write（可改文件 · 沙箱内可跑单测/构建 · 保护 .git · 禁外网/MCP）'
        : 'read-only（安全只读 · 沙箱内可跑只读/测试 · 禁写/外网/MCP）'
      : isWrite
        ? 'workspace-write（可改文件 · 沙箱内可跑单测/构建）'
        : 'read-only（安全只读 · 沙箱内可跑只读/测试）';

    return `
      <div class="cm-round">
        <article class="cm-approval-card" data-dispatch-id="${escapeHtml(round.dispatch_id)}" data-provider="${escapeHtml(prov)}">
          <div class="cm-approval-head">
            <span class="cm-approval-badge">
              <span class="cm-dot pending_approval"></span>
              <span>等待你审批 · 第 ${round.round_number} 轮派单</span>
            </span>
            <div class="cm-approval-head-meta">
              <span class="cm-engine-pill ${enginePillClass(prov)}">${providerIcon(prov, true)}<span>${targetName} · ${providerSubscription(prov)}</span></span>
              <span>·</span>
              <span>${escapeHtml(formatShortTime(round.created_at))}</span>
              <span>·</span>
              <span>${escapeHtml(round.gemini_model || 'Antigravity')}</span>
              ${round.resume_session_id ? `<span class="cm-round-tag">续接会话</span>` : ''}
            </div>
          </div>

          <div class="cm-approval-body">
            <div class="cm-approval-objective">${escapeHtml(cleanTitle(round.objective || `${targetName} 专家协作派单`))}</div>
            ${summaryHtml}

            <div class="cm-meta-chips">
              <span class="cm-sandbox-pill ${isWrite ? 'workspace-write' : 'read-only'}">
                ${isWrite ? ICONS.shieldWarn : ICONS.shieldLock}
                <span>${sandboxPillText}</span>
              </span>
              ${!isNonCodex && draft.fast_mode ? `<span class="cm-fast-pill">${ICONS.bolt}<span>Fast Mode</span></span>` : ''}
              <span class="cm-chip cm-chip-mono" title="${escapeHtml(round.work_dir)}">
                ${ICONS.folder}<span>${escapeHtml(round.work_dir)}</span>
              </span>
              ${contextFilesHtml}
            </div>

            ${
              round.routing_reason
                ? `<div class="cm-routing-reason"><span>✦ 自动路由：${escapeHtml(round.routing_reason)}</span></div>`
                : ''
            }

            <div class="cm-approval-controls">
              <label class="cm-control-field">
                <span class="cm-control-label">执行模型（GPT / Claude / Gemini）</span>
                <select class="cm-select" data-draft-id="${escapeHtml(round.dispatch_id)}" data-draft-field="model" ${busy ? 'disabled' : ''}>
                  ${modelOptionsHtml}
                </select>
              </label>
              <label class="cm-control-field">
                <span class="cm-control-label">推理强度</span>
                <select class="cm-select" data-draft-id="${escapeHtml(round.dispatch_id)}" data-draft-field="effort" ${busy ? 'disabled' : ''}>
                  ${effortOptionsHtml}
                </select>
              </label>
              <label class="cm-control-field">
                <span class="cm-control-label">沙箱权限</span>
                <select class="cm-select" data-draft-id="${escapeHtml(round.dispatch_id)}" data-draft-field="sandbox" ${busy ? 'disabled' : ''}>
                  <option value="read-only" ${!isWrite ? 'selected' : ''}>只读 (read-only)</option>
                  ${
                    isGeminiAgy
                      ? `<option value="workspace-write" disabled>可写（Phase 2 隔离就绪后开放）</option>`
                      : `<option value="workspace-write" ${isWrite ? 'selected' : ''}>可写 (workspace-write)</option>`
                  }
                </select>
              </label>
              ${
                !isNonCodex
                  ? `<label class="cm-control-field">
                      <span class="cm-control-label">速度通道</span>
                      <select class="cm-select" data-draft-id="${escapeHtml(round.dispatch_id)}" data-draft-field="fastMode" ${busy ? 'disabled' : ''}>
                        <option value="off" ${!draft.fast_mode ? 'selected' : ''}>标准速度 (Standard)</option>
                        <option value="on" ${draft.fast_mode ? 'selected' : ''}>⚡ Fast Mode (极速)</option>
                      </select>
                    </label>`
                  : ''
              }
            </div>

            ${
              switchedProv && round.resume_session_id
                ? `<div class="cm-routing-reason"><span>✦ 已切换执行引擎（${escapeHtml(providerName(origProv))} → ${escapeHtml(targetName)}），批准后将自动新开会话（不续接原引擎旧线程）。</span></div>`
                : ''
            }

            ${
              isWrite
                ? `<div class="cm-write-warning"><span class="cm-write-warning-icon">${ICONS.shieldWarn}</span><span>注意：当前已选择 <strong>workspace-write</strong>，批准后 ${targetName} 将被允许修改该工作目录内的文件${isNonCodex ? '（终端命令、外网与 MCP 仍保持硬禁用）' : ''}。</span></div>`
                : ''
            }

            ${this.renderPromptSection(round, hasHumanSummary)}

            ${
              draft.showReject
                ? `<div class="cm-reject-box">
                    <input class="cm-reject-input" type="text" placeholder="可选：告诉 Gemini 拒绝或需要修改的原因..."
                      value="${escapeHtml(draft.rejectReason)}"
                      data-draft-id="${escapeHtml(round.dispatch_id)}" data-draft-field="rejectReason" />
                    <button type="button" class="cm-btn cm-btn-reject" data-action="confirm-reject"
                      data-dispatch-id="${escapeHtml(round.dispatch_id)}" ${busy ? 'disabled' : ''}>
                      确认拒绝
                    </button>
                  </div>`
                : ''
            }
          </div>

          <div class="cm-approval-actions">
            <span class="cm-approval-hint">${
              !this.canNotifyConversation
                ? `全局视图模式 · 批准后后台启动 ${targetName}（原对话有后台监听会自动唤醒，否则可复制回执）`
                : this.surface === 'pane' && !this.boundDispatchId && !this.boundSessionKey
                  ? `通用面板模式 · 批准后后台启动 ${targetName}（可点击复制回执发回对应对话）`
                  : this.surface === 'pane' &&
                      ((this.boundDispatchId && round.dispatch_id !== this.boundDispatchId) ||
                        (!this.boundDispatchId &&
                          this.boundSessionKey &&
                          this.currentSession &&
                          this.currentSession.session_key !== this.boundSessionKey))
                    ? '跨会话浏览模式 · 为防串台不会发往当前对话，批准后可复制回执或等后台监听'
                    : '此审批由本地 UI 触发 · 批准后自动通知当前对话'
            }</span>
            <div class="cm-approval-btns">
              <button type="button" class="cm-btn cm-btn-reject"
                data-action="${draft.showReject ? 'confirm-reject' : 'toggle-reject'}"
                data-dispatch-id="${escapeHtml(round.dispatch_id)}" ${busy ? 'disabled' : ''}>
                ${ICONS.x}<span>${draft.showReject ? '直接拒绝' : '拒绝'}</span>
              </button>
              <button type="button" class="cm-btn cm-btn-approve"
                data-action="approve-dispatch"
                data-dispatch-id="${escapeHtml(round.dispatch_id)}" ${busy ? 'disabled' : ''}>
                ${ICONS.check}<span>${busy ? `正在启动 ${targetName}...` : `同意并派发给 ${targetName}`}</span>
              </button>
            </div>
          </div>
        </article>
      </div>
    `;
  }

  private renderDispatchedRound(round: DispatchRound): string {
    const prov = providerOf(round);
    const isNonCodex = prov !== 'codex';
    const targetName = providerName(prov);
    const execExpanded = this.expandedExecs.has(round.dispatch_id);
    const busy = this.busyDispatches.has(round.dispatch_id);
    const summaryHtml = this.renderHumanSummaryBlock(round);
    const hasHumanSummary = Boolean(summaryHtml);
    const cleanObj = cleanTitle(round.objective);
    const firstLine = cleanTitle(round.prompt.split('\n')[0]);

    const dispatchBubble = `
      <div class="cm-dispatch-wrap">
        <div class="cm-dispatch-meta">
          <span>${escapeHtml(formatShortTime(round.approved_at || round.created_at))}</span>
          <span class="cm-round-tag">第 ${round.round_number} 轮派单</span>
          <span>${escapeHtml(round.gemini_model || 'Antigravity')}</span>
          <span class="cm-dispatch-sender"><span>Antigravity</span>${ICONS.antigravity}</span>
        </div>
        <div class="cm-dispatch-card">
          ${cleanObj && cleanObj !== firstLine ? `<div class="cm-dispatch-obj">${escapeHtml(cleanObj)}</div>` : ''}
          ${summaryHtml}
          ${this.renderPromptSection(round, hasHumanSummary)}
        </div>
      </div>
    `;

    // Rejected or cancelled before execution
    if (round.status === 'rejected') {
      return `
        <div class="cm-round" data-dispatch-id="${escapeHtml(round.dispatch_id)}">
          ${dispatchBubble}
          <div class="cm-status-note rejected">
            ${ICONS.x}
            <span>你已拒绝此派单${round.reject_reason ? `：${escapeHtml(round.reject_reason)}` : `，未向 ${targetName} 发送请求。`}</span>
          </div>
        </div>
      `;
    }

    const summaryStats: string[] = [];
    if (round.command_count > 0) summaryStats.push(`${round.command_count} 条命令`);
    if ((round.tool_count ?? 0) > 0) summaryStats.push(`${round.tool_count} 次工具`);
    if (round.web_search_count > 0) summaryStats.push(`${round.web_search_count} 次检索`);
    if (round.file_change_count > 0) summaryStats.push(`${round.file_change_count} 个文件`);
    const dur = formatDuration(round.duration_seconds);
    if (dur) summaryStats.push(dur);

    const summaryTitle =
      round.status === 'running'
        ? `正在执行${summaryStats.length ? ` · ${summaryStats.join(' · ')}` : '...'}`
        : round.status === 'failed'
          ? `执行失败${round.exit_code != null ? `（退出 ${round.exit_code}）` : ''}${summaryStats.length ? ` · ${summaryStats.join(' · ')}` : ''}`
          : round.status === 'cancelled'
            ? `已手动停止${summaryStats.length ? ` · ${summaryStats.join(' · ')}` : ''}`
            : `已完成执行${summaryStats.length ? ` · ${summaryStats.join(' · ')}` : ''}`;

    const tokenPill = round.usage
      ? `<span class="cm-token-pill" title="输入 ${round.usage.input_tokens.toLocaleString()} / 缓存命中 ${round.usage.cached_input_tokens.toLocaleString()} / 输出 ${round.usage.output_tokens.toLocaleString()}">
          ${formatTokens(round.usage.input_tokens)} in${
            round.usage.cache_hit_rate != null ? ` · ${Math.round(round.usage.cache_hit_rate)}% 缓存` : ''
          } · ${formatTokens(round.usage.output_tokens)} out
        </span>`
      : '';

    const stepsHtml = (round.steps || [])
      .map((step, idx) => this.renderStep(round.dispatch_id, step, idx))
      .join('');

    const warningsList = round.warnings || [];
    const warningsHtml =
      warningsList.length > 0
        ? `<div class="cm-warning-banner">${warningsList.map((w) => escapeHtml(w)).join('<br/>')}</div>`
        : '';

    const hasSteps =
      (round.steps && round.steps.length > 0) ||
      round.status === 'running' ||
      !!round.error_message ||
      warningsList.length > 0;

    return `
      <div class="cm-round" data-dispatch-id="${escapeHtml(round.dispatch_id)}" data-provider="${escapeHtml(prov)}">
        ${dispatchBubble}
        <div class="cm-codex-wrap">
          <div class="cm-codex-head">
            <div class="cm-codex-sender">
              ${providerIcon(prov)}
              <span>${targetName}</span>
              <span class="cm-codex-sub">${escapeHtml(round.model)} · ${escapeHtml(round.effort)}</span>
              ${!isNonCodex && round.fast_mode ? `<span class="cm-fast-pill">${ICONS.bolt}<span>Fast</span></span>` : ''}
              ${
                prov === 'gemini_agy'
                  ? `<span class="cm-engine-pill gemini">Google 订阅 · Gemini</span>`
                  : prov === 'claude_cli'
                    ? `<span class="cm-engine-pill claude-cli">官方 CLI</span>`
                    : prov === 'claude_agy'
                      ? `<span class="cm-engine-pill claude">Google 订阅</span>`
                      : ''
              }
              <span class="cm-sandbox-pill ${round.sandbox === 'workspace-write' ? 'workspace-write' : 'read-only'}">
                ${escapeHtml(sandboxLabel(round.sandbox))}
              </span>
            </div>
            ${
              round.status === 'running' && round.pid
                ? `<button type="button" class="cm-btn cm-btn-stop" data-action="cancel-dispatch" data-dispatch-id="${escapeHtml(round.dispatch_id)}" ${busy ? 'disabled' : ''}>
                    ${ICONS.stop}<span>${busy ? '正在停止...' : '停止任务'}</span>
                  </button>`
                : ''
            }
          </div>

          ${
            hasSteps
              ? `<div class="cm-exec-card">
                  <button type="button" class="cm-exec-summary" data-action="toggle-exec" data-dispatch-id="${escapeHtml(round.dispatch_id)}">
                    <span class="cm-exec-summary-left status-${escapeHtml(round.status)}">
                      ${round.status === 'running' ? `<span class="cm-dot running"></span>` : ICONS.sparkle}
                      <span>${escapeHtml(summaryTitle)}</span>
                    </span>
                    <span class="cm-exec-summary-right">
                      ${tokenPill}
                      <span>${execExpanded ? ICONS.chevronDown : ICONS.chevronRight}</span>
                    </span>
                  </button>
                  ${
                    execExpanded
                      ? `<div class="cm-exec-body">
                          ${stepsHtml || `<div class="cm-step-note">${targetName} 已启动，正在等待首条输出事件...</div>`}
                          ${warningsHtml}
                          ${round.error_message ? `<div class="cm-error-banner">${escapeHtml(round.error_message)}</div>` : ''}
                        </div>`
                      : round.error_message || warningsHtml
                        ? `<div class="cm-exec-body">${warningsHtml}${round.error_message ? `<div class="cm-error-banner">${escapeHtml(round.error_message)}</div>` : ''}</div>`
                        : ''
                  }
                </div>`
              : ''
          }

          ${
            round.final_reply
              ? (() => {
                  const replyExpanded = this.expandedReplies.has(round.dispatch_id);
                  const replyLines = round.final_reply.split(/\r?\n/).length;
                  return `<div class="cm-reply-card ${replyExpanded ? 'is-expanded' : 'is-collapsed'}">
                    <button type="button" class="cm-reply-head cm-reply-toggle" data-action="toggle-reply"
                      data-dispatch-id="${escapeHtml(round.dispatch_id)}" aria-expanded="${replyExpanded ? 'true' : 'false'}">
                      <span class="cm-reply-head-left">
                        ${providerIcon(prov, true)}<span>${targetName} 最终回复（原文）</span>
                        <span class="cm-reply-meta">${replyLines} 行${round.final_reply_truncated ? ' · 预览' : ''}</span>
                      </span>
                      <span class="cm-reply-head-right">
                        <span>${replyExpanded ? '收起' : '展开原文'}</span>
                        <span>${replyExpanded ? ICONS.chevronDown : ICONS.chevronRight}</span>
                      </span>
                    </button>
                    ${
                      replyExpanded
                        ? `<div class="cm-reply-body">${replyHtml(round.final_reply)}${
                            round.final_reply_truncated
                              ? `<div class="cm-step-note" style="margin-top:8px">${
                                  round.output_file
                                    ? '回复预览已截断，请点击下方「打开原始报告」查看完整原文。'
                                    : '回复预览已截断，此处仅展示预览片段。'
                                }</div>`
                              : ''
                          }</div>`
                        : ''
                    }
                    <div class="cm-reply-foot">
                      <span class="cm-reply-foot-left">${round.thread_id ? `session ${escapeHtml(round.thread_id.slice(0, 12))}...` : escapeHtml(round.dispatch_id)}</span>
                      <div class="cm-reply-foot-actions">
                        ${
                          round.output_file
                            ? `<button type="button" class="cm-btn cm-btn-ghost" data-action="open-file" data-file-path="${escapeHtml(round.output_file)}">
                                ${ICONS.file}<span>打开原始报告</span>
                              </button>`
                            : ''
                        }
                        <button type="button" class="cm-btn cm-btn-ghost" data-action="copy"
                          data-copy-text="${escapeHtml(round.final_reply)}" data-copy-label="${round.final_reply_truncated ? `${targetName} 回复预览` : `${targetName} 回复`}">
                          ${ICONS.copy}<span>${round.final_reply_truncated ? '复制预览' : '复制回复'}</span>
                        </button>
                      </div>
                    </div>
                  </div>`;
                })()
              : ''
          }
        </div>
      </div>
    `;
  }

  private renderStep(dispatchId: string, step: ExecutionStep, idx: number): string {
    if (step.kind === 'commentary' || step.kind === 'reasoning') {
      return `<div class="cm-step-note">${escapeHtml(step.text)}</div>`;
    }

    if (step.kind === 'command') {
      return this.renderCommandStep(dispatchId, step, idx);
    }

    if (step.kind === 'tool') {
      return this.renderToolStep(dispatchId, step, idx);
    }

    if (step.kind === 'web_search') {
      const label = step.query || step.url || '网页检索';
      const badge = step.status === 'in_progress' ? '检索中...' : step.action_type === 'open_page' ? '打开网页' : '已检索';
      return `
        <div class="cm-web-item">
          <div class="cm-web-left">
            ${ICONS.globe}
            <span class="cm-web-query" title="${escapeHtml(label)}">${escapeHtml(label)}</span>
          </div>
          <span class="cm-cmd-badge ${step.status === 'in_progress' ? 'run' : 'ok'}">${escapeHtml(badge)}</span>
        </div>
      `;
    }

    if (step.kind === 'file_change') {
      const tag = step.change_type === 'add' ? '新增' : step.change_type === 'delete' ? '删除' : '修改';
      return `
        <div class="cm-file-item">
          <div class="cm-file-left">
            ${ICONS.file}
            <span class="cm-file-path" data-action="open-file" data-file-path="${escapeHtml(step.path)}" title="${escapeHtml(step.path)}">${escapeHtml(step.path)}</span>
          </div>
          <span class="cm-cmd-badge ${step.change_type === 'delete' ? 'err' : 'ok'}">${tag}</span>
        </div>
      `;
    }

    if (step.kind === 'error') {
      return `<div class="cm-error-banner">${escapeHtml(step.message)}</div>`;
    }

    return '';
  }

  private renderToolStep(dispatchId: string, step: ToolStep, idx: number): string {
    const cmdKey = `${dispatchId}:tool:${step.id || idx}`;
    const isExpanded = this.expandedCommands.has(cmdKey);
    const badgeClass = step.status === 'in_progress' ? 'run' : step.status === 'failed' ? 'err' : 'ok';
    const dur = formatMs(step.duration_ms);
    const badgeText =
      step.status === 'in_progress'
        ? '执行中...'
        : step.status === 'failed'
          ? `受限/失败${dur ? ` · ${dur}` : ''}`
          : `完成${dur ? ` · ${dur}` : ''}`;
    const body = step.error || step.output || '(无详细输出)';
    return `
      <div class="cm-cmd-item">
        <button type="button" class="cm-cmd-row" data-action="toggle-cmd" data-cmd-key="${escapeHtml(cmdKey)}">
          <span class="cm-cmd-text" title="${escapeHtml(step.summary || step.tool_name)}">${ICONS.file} ${escapeHtml(step.summary || step.tool_name)}</span>
          <span class="cm-cmd-badge ${badgeClass}">${escapeHtml(badgeText)}</span>
        </button>
        ${
          isExpanded
            ? `<div class="cm-cmd-output">${escapeHtml(body)}${step.output_truncated ? '\n... (输出已截断)' : ''}</div>`
            : ''
        }
      </div>
    `;
  }

  private renderCommandStep(dispatchId: string, step: CommandStep, idx: number): string {
    const cmdKey = `${dispatchId}:${step.id || idx}`;
    const isExpanded = this.expandedCommands.has(cmdKey);
    const cleanCmd = stripShellWrapper(step.command);

    const badgeClass = step.status === 'in_progress' ? 'run' : step.exit_code === 0 ? 'ok' : 'err';
    const dur = formatMs(step.duration_ms);
    const badgeText =
      step.status === 'in_progress'
        ? '运行中...'
        : `退出 ${step.exit_code ?? '?'}${dur ? ` · ${dur}` : ''}`;

    return `
      <div class="cm-cmd-item">
        <button type="button" class="cm-cmd-row" data-action="toggle-cmd" data-cmd-key="${escapeHtml(cmdKey)}">
          <span class="cm-cmd-text" title="${escapeHtml(cleanCmd)}"><span class="cm-cmd-dollar">$</span>${escapeHtml(cleanCmd)}</span>
          <span class="cm-cmd-badge ${badgeClass}">${escapeHtml(badgeText)}</span>
        </button>
        ${
          isExpanded
            ? `<div class="cm-cmd-output">${escapeHtml(step.output || '(无终端输出)')}${step.output_truncated ? '\n... (输出已截断)' : ''}</div>
               <div class="cm-cmd-output-bar">
                 <span>${escapeHtml(cleanCmd.slice(0, 72))}${cleanCmd.length > 72 ? '...' : ''}</span>
                 <button type="button" class="cm-btn cm-btn-ghost" data-action="copy"
                   data-copy-text="${escapeHtml(cleanCmd)}" data-copy-label="命令">
                   ${ICONS.copy}<span>复制命令</span>
                 </button>
               </div>`
            : ''
        }
      </div>
    `;
  }
}
