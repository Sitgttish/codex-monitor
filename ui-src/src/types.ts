export type DispatchProvider = 'codex' | 'claude_agy' | 'claude_cli' | 'gemini_agy';

export type DispatchStatus =
  | 'pending_approval'
  | 'running'
  | 'completed'
  | 'failed'
  | 'rejected'
  | 'cancelled';

export type SandboxMode = 'read-only' | 'workspace-write';

export type EffortLevel = 'low' | 'medium' | 'high' | 'xhigh' | 'max' | 'ultra';

export type ViewMode = 'overview' | 'detail';

export type SurfaceMode = 'pane' | 'global' | 'inline' | 'offer';

export interface OfferPayload {
  surface?: 'offer' | 'human_review';
  summary: string;
  task_tier: string;
  task_tier_label: string;
  authored_by?: string | null;
  independent_reviewer_available?: boolean;
  provider: DispatchProvider;
  model: string;
  effort: EffortLevel;
  sandbox: SandboxMode;
  fast_mode?: boolean;
  routing_reason: string;
  quota_summary?: string;
  advisory?: string;
  work_dir?: string;
  resume_session_id?: string | null;
  context_hint?: string;
}

export interface UpdateInfo {
  current_version: string;
  latest_version: string;
  update_available: boolean;
  checked_at: string;
  repo_url: string;
  cached?: boolean;
  error?: string | null;
}

export type InlineState = 'loading' | 'ready' | 'error' | 'cancelled';

export interface ProviderInfo {
  id: DispatchProvider;
  label: string;
  subscription_label: string;
  available: boolean;
  unavailable_reason?: string | null;
  supports_fast_mode: boolean;
  efforts: EffortLevel[];
}

export interface SurfaceInfo {
  surface: SurfaceMode;
  canNotifyConversation: boolean;
  inlineDispatchId?: string | null;
  inlineState?: InlineState;
  inlineMessage?: string;
  boundDispatchId?: string | null;
  boundSessionKey?: string | null;
}

export interface NoticeBanner {
  dispatchId: string;
  tone: 'success' | 'neutral' | 'warn';
  title: string;
  detail: string;
  copyText?: string;
}

export interface QuotaWindow {
  label: string;
  window_minutes: number;
  used_percent: number;
  remaining_percent: number;
  resets_at: number | null;
  reset_expired?: boolean;
  reset_state?: string;
}

export interface QuotaSnapshot {
  available: boolean;
  provider?: DispatchProvider;
  source: 'live_rpc' | 'rollout_snapshot' | 'cached_rpc' | 'live_cli' | 'cached_cli' | 'live_event' | 'cached_event' | 'unavailable';
  plan_type: string | null;
  limit_id: string | null;
  primary: QuotaWindow | null;
  secondary: QuotaWindow | null;
  credits?: {
    has_credits: boolean;
    unlimited: boolean;
    balance: string;
  } | null;
  ordinary_usage_allowed?: boolean | null;
  captured_at: string | null;
  stale?: boolean;
  error?: string | null;
  note?: string | null;
  quota_by_provider?: Partial<Record<DispatchProvider, QuotaSnapshot>>;
}

export interface UsageAggregate {
  input_tokens: number;
  cached_input_tokens: number;
  uncached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens?: number;
  total_tokens: number;
  cache_hit_rate: number;
  round_count: number;
}

export interface QuotaTokenEstimate {
  basis_window_label: string;
  basis_used_percent: number;
  basis_remaining_percent: number;
  estimated_remaining_total_tokens: number;
  estimated_remaining_uncached_tokens: number;
  estimated_remaining_output_tokens: number;
  estimated_remaining_runs: number;
  caveat: string;
}

export interface UsageSummary {
  all_time: UsageAggregate | null;
  current_window: UsageAggregate | null;
  estimate: QuotaTokenEstimate | null;
}

export interface ModelOption {
  slug: string;
  display_name: string;
  description: string;
  default_effort?: EffortLevel;
  efforts: EffortLevel[];
  provider?: DispatchProvider;
}

export interface SessionSummary {
  session_key: string;
  provider?: DispatchProvider;
  thread_id: string | null;
  project_name: string;
  work_dir: string;
  title: string;
  human_summary?: string;
  source_conversation?: string | null;
  latest_activity?: string | null;
  elapsed_seconds?: number | null;
  command_count?: number;
  web_search_count?: number;
  file_change_count?: number;
  tool_count?: number;
  latest_dispatch_id?: string | null;
  latest_pid?: number | null;
  usage?: UsageAggregate | null;
  status: DispatchStatus;
  model: string;
  resolved_model?: string | null;
  effort: string;
  sandbox: string;
  fast_mode?: boolean;
  round_count: number;
  created_at: string;
  updated_at: string;
  has_pending_approval: boolean;
  pending_dispatch_id: string | null;
  source: 'bridge_interactive' | 'bridge_script' | 'bridge_historical';
}

export interface ProjectGroup {
  project_name: string;
  work_dir: string;
  session_count: number;
  pending_count: number;
  running_count: number;
  usage?: UsageAggregate | null;
  usage_by_provider?: Partial<Record<DispatchProvider, UsageAggregate | null>>;
  sessions: SessionSummary[];
}

export interface PendingDispatchCard {
  dispatch_id: string;
  provider?: DispatchProvider;
  session_key: string;
  resume_session_id: string | null;
  project_name: string;
  work_dir: string;
  objective: string;
  human_summary?: string;
  source_conversation?: string | null;
  context_summary: string;
  context_files: string[];
  prompt: string;
  prompt_line_count: number;
  model: string;
  resolved_model?: string | null;
  effort: EffortLevel;
  sandbox: SandboxMode;
  fast_mode?: boolean;
  task_tier?: string | null;
  routing_reason?: string;
  authored_by?: string[] | string | null;
  requires_independent_review?: boolean;
  gemini_model: string;
  created_at: string;
  status: DispatchStatus;
}

export interface CommandStep {
  id: string;
  kind: 'command';
  command: string;
  output: string;
  output_truncated?: boolean;
  exit_code: number | null;
  status: 'in_progress' | 'completed' | 'failed';
  duration_ms: number | null;
}

export interface ToolStep {
  id: string;
  kind: 'tool';
  tool_name: string;
  summary: string;
  output: string;
  output_truncated?: boolean;
  status: 'in_progress' | 'completed' | 'failed';
  duration_ms?: number | null;
  error?: string | null;
}

export interface AgentNoteStep {
  id: string;
  kind: 'commentary' | 'reasoning';
  text: string;
}

export interface WebSearchStep {
  id: string;
  kind: 'web_search';
  query: string;
  action_type: string;
  url?: string | null;
  status: 'in_progress' | 'completed';
  snippets?: Array<{ domain?: string; snippet?: string }>;
}

export interface FileChangeStep {
  id: string;
  kind: 'file_change';
  path: string;
  change_type: 'add' | 'modify' | 'delete' | 'unknown';
  diff?: string;
}

export interface ErrorStep {
  id: string;
  kind: 'error';
  message: string;
}

export type ExecutionStep =
  | CommandStep
  | ToolStep
  | AgentNoteStep
  | WebSearchStep
  | FileChangeStep
  | ErrorStep;

export interface TokenUsage {
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens?: number;
  cache_hit_rate?: number;
}

export interface DispatchRound {
  dispatch_id: string;
  provider?: DispatchProvider;
  round_number: number;
  status: DispatchStatus;
  created_at: string;
  approved_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  duration_seconds?: number | null;
  gemini_model: string;
  model: string;
  resolved_model?: string | null;
  effort: string;
  sandbox: SandboxMode | string;
  fast_mode?: boolean;
  task_tier?: string | null;
  routing_reason?: string;
  authored_by?: string[] | string | null;
  requires_independent_review?: boolean;
  quota_delta?: { used_5h_delta?: number; used_7d_delta?: number } | null;
  work_dir: string;
  objective: string;
  human_summary?: string;
  source_conversation?: string | null;
  context_summary?: string;
  context_files?: string[];
  prompt: string;
  prompt_file?: string;
  prompt_line_count: number;
  thread_id: string | null;
  resume_session_id?: string | null;
  steps: ExecutionStep[];
  command_count: number;
  web_search_count: number;
  file_change_count: number;
  tool_count?: number;
  usage?: TokenUsage | null;
  final_reply: string;
  final_reply_truncated?: boolean;
  output_file?: string | null;
  events_file?: string | null;
  exit_code?: number | null;
  reject_reason?: string | null;
  error_message?: string | null;
  failure_reason?: string | null;
  warnings?: string[];
  pid?: number | null;
}

export interface SessionDetail {
  session_key: string;
  provider?: DispatchProvider;
  thread_id: string | null;
  project_name: string;
  work_dir: string;
  title: string;
  human_summary?: string;
  source_conversation?: string | null;
  status: DispatchStatus;
  model: string;
  resolved_model?: string | null;
  effort: string;
  sandbox: string;
  fast_mode?: boolean;
  rounds: DispatchRound[];
}

export interface MonitorListState {
  fingerprint: string;
  updated_at: string;
  pending_dispatches: PendingDispatchCard[];
  projects: ProjectGroup[];
  available_models: ModelOption[];
  available_models_by_provider?: Partial<Record<DispatchProvider, ModelOption[]>>;
  providers?: ProviderInfo[];
  quota?: QuotaSnapshot | null;
  quota_by_provider?: Partial<Record<DispatchProvider, QuotaSnapshot>>;
  usage_summary?: UsageSummary | null;
  usage_summary_by_provider?: Partial<Record<DispatchProvider, UsageSummary>>;
  selected_session_key?: string | null;
  selected_dispatch_id?: string | null;
  total_sessions: number;
  pending_count: number;
  running_count: number;
}

export interface FingerprintState {
  fingerprint: string;
  pending_count: number;
  running_count: number;
  total_sessions: number;
  updated_at: string;
}

export interface Preferences {
  auto_follow: boolean;
  theme_override: 'system' | 'light' | 'dark';
}

export interface ApprovePayload {
  dispatch_id: string;
  provider?: DispatchProvider;
  model: string;
  effort: EffortLevel;
  sandbox: SandboxMode;
  fast_mode: boolean;
  session_key?: string | null;
}

export interface RejectPayload {
  dispatch_id: string;
  provider?: DispatchProvider;
  reason: string;
  session_key?: string | null;
}

export interface UiCallbacks {
  onSelectSession: (sessionKey: string, dispatchId?: string) => void;
  onApprove: (payload: ApprovePayload) => Promise<void>;
  onReject: (payload: RejectPayload) => Promise<void>;
  onCancel: (dispatchId: string) => Promise<void>;
  onToggleAutoFollow: (enabled: boolean) => void;
  onToggleTheme: () => void;
  onRefresh: () => void;
  onRefreshQuota?: (provider?: DispatchProvider | 'all') => Promise<void>;
  onViewModeChange?: (mode: ViewMode) => void;
  onOpenFile: (filePath: string) => void;
  onOpenExternalLink: (url: string) => void;
  onCopyText: (text: string, label: string) => void;
  onOfferAccept?: (offer: OfferPayload) => Promise<void>;
  onOfferDismiss?: (offer: OfferPayload) => Promise<void>;
  onInstallUpdate?: () => Promise<string>;
}
