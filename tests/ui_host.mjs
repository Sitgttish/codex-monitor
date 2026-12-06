// Exercise the production bundle and its real MCP Apps SDK transport. The host
// and the few DOM methods MonitorView uses are in-memory test doubles.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';

console.debug = () => {};
const argMode = process.argv[2] || 'global';
const pane = argMode === 'pane';
const paneCross = argMode === 'pane-cross-session';
const paneUnbound = argMode === 'pane-unbound';
const inline = argMode === 'inline' || argMode === 'claude-inline';
const claudeInline = argMode === 'claude-inline';
const claudeGlobal = argMode === 'claude-global';
const inlineSafety = argMode === 'inline-safety';
const threadLaunch = argMode === 'global-thread';
const globalOverview = !pane && !paneCross && !paneUnbound && !inline && !inlineSafety && !threadLaunch;
const hasMessage = pane || paneCross || paneUnbound || inline || inlineSafety;
const elements = new Map();
const log = [];
let focused = '';
class Element {
  constructor(key) {
    this.key = key;
    this.dataset = {};
    const inlineStyles = new Map();
    this.style = {
      get length() { return inlineStyles.size; },
      item: index => [...inlineStyles.keys()][index],
      setProperty: (name, val) => { inlineStyles.set(name, val); this.style[name] = val; },
      removeProperty: name => { inlineStyles.delete(name); delete this.style[name]; },
    };
    this.classList = { add() {}, remove() {}, toggle() {} };
    this.listeners = new Map();
    this.attributes = new Map();
  }
  querySelector(key) { return element(key); }
  addEventListener(name, fn) { this.listeners.set(name, fn); }
  setAttribute(name, val) {
    this.attributes.set(name, val);
    if (name === 'data-theme') this.dataset.theme = val;
  }
  focus() { focused = this.key; }
  scrollIntoView() {}
  getBoundingClientRect() { return { height: 700 }; }
}
function element(key) {
  if (!elements.has(key)) elements.set(key, new Element(key));
  return elements.get(key);
}
globalThis.document = { querySelector: element, documentElement: element('html'), body: element('body') };
if (inline || inlineSafety) {
  document.documentElement.dataset.bootSurface = 'inline';
}
globalThis.CSS = { escape: s => s };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.requestAnimationFrame = fn => setImmediate(fn);

let listener;
const timers = new Map();
const tick = () => timers.get(800)();
const quotaTick = () => timers.get(300_000)();
globalThis.window = {
  innerWidth: 900, addEventListener: (name, fn) => { if (name === 'message') listener = fn; },
  removeEventListener() {}, setTimeout: () => 10, clearTimeout() {},
  clearInterval: ms => timers.delete(ms),
  setInterval(fn, ms) { assert.ok([800, 300_000].includes(ms)); timers.set(ms, fn); return ms; },
};

const quota = { available: true, source: 'rollout_snapshot', plan_type: 'prolite', limit_id: 'codex',
  primary: {label:'周限额（7天）',window_minutes:10080,used_percent:5,remaining_percent:95,resets_at:null},
  secondary: null, captured_at: '2026-12-03T20:00:00Z' };
const claudeQuota = { available: true, provider: 'claude_agy', source: 'cached_cli', plan_type: 'google_subscription', limit_id: 'claude_and_gpt',
  primary: {label:'5小时限额',window_minutes:300,used_percent:4,remaining_percent:96,resets_at:null,reset_state:'not_started'},
  secondary: {label:'周限额（7天）',window_minutes:10080,used_percent:2,remaining_percent:98,resets_at:null,reset_state:'scheduled'},
  captured_at: '2026-12-06T10:56:00Z', stale: false };
const round = claudeInline
  ? { dispatch_id: 'approved-id', provider: 'claude_agy', round_number: 1, status: 'pending_approval', prompt: 'claude fixture prompt',
      objective: 'Claude architecture review', human_summary:'Check dual-engine isolation', source_conversation:'Claude review',
      prompt_line_count: 1, model: 'claude-opus-5-5', resolved_model: 'claude-opus-5-5-high', effort: 'high', sandbox: 'read-only', fast_mode: false, work_dir: '/workspace',
      context_files: [], steps: [], command_count: 0, web_search_count: 0, file_change_count: 0, tool_count: 0, final_reply: '' }
  : { dispatch_id: 'approved-id', round_number: 1, status: 'pending_approval', prompt: 'technical fixture prompt',
      objective: 'Check the report', human_summary:'Show what changed in the report', source_conversation:'Report review',
      prompt_line_count: 1, model: 'gpt-test', effort: 'high', sandbox: 'read-only', work_dir: '/workspace',
      context_files: [], steps: [], command_count: 0, web_search_count: 0, file_change_count: 0, final_reply: '' };
const olderRound = { ...round, dispatch_id: 'older-id', round_number: 1, status: 'completed',
  objective: 'Earlier completed round', final_reply: 'done earlier' };
const thread = '01234567-1234-7123-8123-0123456789ab';
const detail = { session_key: 'session/approved-id', provider: claudeInline ? 'claude_agy' : 'codex', thread_id: thread, project_name: 'Report project', work_dir: '/workspace',
  model: round.model, sandbox: 'read-only', title: round.objective, status: 'pending_approval', effort: 'high',
  rounds: inline ? [olderRound, { ...round, round_number: 2 }] : [round] };
const summary = { ...detail, rounds: undefined, updated_at:'', has_pending_approval: true, pending_dispatch_id:round.dispatch_id,
  human_summary: round.human_summary, source_conversation: round.source_conversation, latest_activity: '等待你审批' };
const otherRound = { ...round, dispatch_id: 'other-pending-id', round_number: 1, status: 'pending_approval',
  objective: 'Other project pending task', human_summary: 'Another conversation task', work_dir: '/web' };
const otherDetail = { session_key: 'session/second-id', thread_id: null, project_name: 'Website project', work_dir: '/web',
  model: 'gpt-test', sandbox: 'read-only', title: otherRound.objective, status: 'pending_approval', effort: 'high',
  rounds: [otherRound] };
const other = { ...summary, session_key:'session/second-id', project_name:'Website project', work_dir:'/web',
  status: paneCross ? 'pending_approval' : 'running',
  has_pending_approval: paneCross, pending_dispatch_id: paneCross ? otherRound.dispatch_id : null,
  elapsed_seconds:10 };
const state = { fingerprint:'a', updated_at:'',
  pending_dispatches: inlineSafety || paneCross ? [{ ...otherRound, session_key: otherDetail.session_key, project_name: 'Website project', context_summary: '', gemini_model: 'Gemini', created_at: '' }] : [],
  available_models:[],
  projects: [summary, other].map(session => ({project_name:session.project_name, work_dir:session.work_dir,
    sessions:[session], session_count:1, pending_count:Number(session.has_pending_approval),
    running_count:Number(session.status === 'running')})),
  ...(pane ? {} : {quota}),
  ...(claudeGlobal || claudeInline ? {
    quota_by_provider: { codex: quota, claude_agy: claudeQuota },
    providers: [
      { id: 'codex', label: 'OpenAI Codex', subscription_label: 'ChatGPT Pro', available: true, supports_fast_mode: true, efforts: ['low','medium','high','xhigh','max','ultra'] },
      { id: 'claude_agy', label: 'Claude (Antigravity)', subscription_label: 'Google 订阅', available: true, supports_fast_mode: false, efforts: ['low','medium','high'] },
    ],
    available_models_by_provider: {
      codex: [{ slug: 'gpt-test', display_name: 'GPT-Test', description: '', efforts: ['low','medium','high','xhigh','max','ultra'], provider: 'codex' }],
      claude_agy: [
        { slug: 'claude-opus-5-5', display_name: 'Claude Opus 5.5', description: '', efforts: ['low','medium','high'], default_effort: 'high', provider: 'claude_agy' },
        { slug: 'claude-sonnet-5-5', display_name: 'Claude Sonnet 5.5', description: '', efforts: ['low','medium','high'], default_effort: 'high', provider: 'claude_agy' },
      ],
    },
  } : {}),
  total_sessions:2, pending_count: paneCross ? 2 : 1, running_count: paneCross ? 0 : 1 };
let inFlight = 0;
let dispatchInFlight = 0;
let maximum = 0;
let waitForDetail = false;
let waitForQuota = false;
let quotaFailure = false;
const prefs = {auto_follow: false, theme_override: 'system'};
function notify(method, params) {
  listener({ source: window.parent, data: structuredClone({jsonrpc: '2.0', method, params}) });
}
function response(id, result) {
  listener({ source: window.parent, data: structuredClone({jsonrpc: '2.0', id, result}) });
}
function tool(name, args) {
  switch (name) {
    case 'app_get_preferences': return prefs;
    case 'app_save_preferences': return Object.assign(prefs, args);
    case 'app_list_state': return state;
    case 'app_get_session':
      if (args.session_key === otherDetail.session_key || args.session_key === otherRound.dispatch_id) return otherDetail;
      assert.ok([detail.session_key, round.dispatch_id, thread].includes(args.session_key));
      return detail;
    case 'app_get_fingerprint': return {fingerprint:state.fingerprint};
    case 'app_get_quota': return quota;
    case 'app_refresh_quota':
      if (args?.provider === 'claude_agy') {
        return { ...claudeQuota, source: 'live_cli', captured_at: '2026-12-06T11:00:00Z',
          quota_by_provider: { codex: quota, claude_agy: { ...claudeQuota, source: 'live_cli', captured_at: '2026-12-06T11:00:00Z' } } };
      }
      return quotaFailure ? {...quota, error:'offline'} : {
        ...quota, source:'live_rpc', captured_at:'2026-12-03T20:01:00Z',
      };
    case 'app_approve_dispatch':
      for (const r of [...detail.rounds, ...otherDetail.rounds]) if (r.dispatch_id === args.dispatch_id) { r.status = 'running'; r.pid = 123; }
      if (args.dispatch_id === round.dispatch_id) { round.status = 'running'; round.pid = 123; }
      return {status:'running'};
    case 'app_cancel_dispatch':
      for (const r of [...detail.rounds, ...otherDetail.rounds]) if (r.dispatch_id === args.dispatch_id) { r.status = 'cancelled'; r.final_reply = 'detailed audit output'; }
      if (args.dispatch_id === round.dispatch_id) { round.status = 'cancelled'; round.final_reply = 'detailed audit output'; }
      return {status:'cancelled'};
    case 'app_reject_dispatch':
      for (const r of [...detail.rounds, ...otherDetail.rounds]) if (r.dispatch_id === args.dispatch_id) { r.status = 'rejected'; }
      if (args.dispatch_id === round.dispatch_id) round.status = 'rejected';
      return {status:'rejected'};
    case 'app_check_update':
      return {current_version:'2.3.0', latest_version:'2.3.0', update_available:false, checked_at:'2026-12-06T20:00:00Z', repo_url:'https://github.com/Sitgttish/codex-monitor', cached:true, error:null};
    case 'app_install_update':
      return {ok:true, previous_version:'2.3.0', new_version:'2.4.0', message:'updated'};
    default: assert.fail('Unexpected tool ' + name);
  }
}

window.parent = { postMessage: req => {
  log.push(req);
  if (req.method === 'ui/initialize') {
    queueMicrotask(() => response(req.id, {protocolVersion:req.params.protocolVersion, hostInfo:{name:'Test host',version:'1'},
      hostCapabilities: { serverTools:{}, openLinks:{}, ...(hasMessage ? {message:{text:{}}} : {}) },
      hostContext: { theme:'dark', styles:{variables:{'--color-text-primary':'#fff'}},
        ...(inline ? {containerDimensions:{maxHeight:800}} : {}) }}));
  } else if (req.method === 'tools/call') {
    const name = req.params.name;
    const isDispatchCall = name !== 'app_refresh_quota';
    inFlight++;
    if (isDispatchCall) maximum = Math.max(maximum, ++dispatchInFlight);
    if (name === 'app_get_preferences') {
      // Host result arrives before preference loading finishes.
      if (inlineSafety) {
        // Withhold BOTH tool-input and tool-result until after initial startup completes!
      } else if (inline) {
        notify('ui/notifications/tool-input', {arguments:{objective:round.objective, prompt:round.prompt, work_dir:round.work_dir}});
        notify('ui/notifications/tool-result', {content:[], structuredContent:{
          dispatch_id:round.dispatch_id, session_key:detail.session_key, status:'pending_approval',
          surface:'inline_approval', selected_dispatch_id:round.dispatch_id, selected_session_key:detail.session_key,
        }});
      } else {
        const args = (pane || paneCross) ? {dispatch_id:round.dispatch_id} : threadLaunch ? {thread_id:thread} : {};
        notify('ui/notifications/tool-input', {arguments:args});
        notify('ui/notifications/tool-result', {content:[], structuredContent:{
          selected_dispatch_id:args.dispatch_id, selected_thread_id:args.thread_id,
          selected_session_key:detail.session_key, list_state:state,
        }});
      }
    }
    setTimeout(() => {
      inFlight--;
      if (isDispatchCall) dispatchInFlight--;
      response(req.id, {content:[{type:'text',text:'ok'}], structuredContent:tool(name, req.params.arguments)});
    }, waitForDetail && name === 'app_get_session' ? 30 : waitForQuota && name === 'app_refresh_quota' ? 100 : 1);
  } else if (req.method === 'com.google.antigravity/toggle-aux-pane') {
    queueMicrotask(() => listener({source:window.parent,data:{jsonrpc:'2.0',id:req.id,error:{code:-32601,message:'Unavailable'}}}));
  } else if (req.id != null) queueMicrotask(() => response(req.id, {}));
} };

async function until(predicate) {
  for (let i = 0; i < 250; i++) { if (predicate()) return; await delay(4); }
  throw new Error('Timed out, last request was ' + log.at(-1)?.method);
}
function click(action, data = {}) {
  const target = {dataset:{action, ...data}, closest: sel => sel === '[data-action]' ? target : null};
  element('.cm-shell').listeners.get('click')({target});
}
const calls = name => log.filter(r => r.method === 'tools/call' && r.params.name === name);
const html = readFileSync(new URL('../ui/app.html', import.meta.url),'utf8');
const js = html.match(/<script type="module">([\s\S]*?)<\/script>/)[1];
await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'));
assert.equal(document.documentElement.dataset.theme,'dark');
assert.equal(document.documentElement.dataset.surface, (inline || inlineSafety) ? 'inline' : hasMessage ? 'pane' : 'global');
assert.equal(document.documentElement.style['--color-text-primary'],'#fff');
const timeline = element('.cm-timeline-inner');
const mode = name => element(`[data-view="${name}"]`).attributes.get('aria-selected');

if (inlineSafety) {
  assert.equal(timers.has(300_000), false, 'Inline boot must never schedule 5-minute quota refreshes');
  assert.equal(calls('app_get_session').length, 0, 'Pre-input inline card must never fetch unrelated sessions');
  assert.doesNotMatch(timeline.innerHTML, /cm-approval-card/);
  assert.doesNotMatch(timeline.innerHTML, /other-pending-id/);
  assert.match(timeline.innerHTML, /正在生成待审批派单/);
  click('quota-pill');
  assert.equal(mode('detail'), 'true', 'Inline quota pill must not navigate to overview');
  notify('ui/notifications/tool-input', {arguments:{objective:round.objective, prompt:round.prompt, work_dir:round.work_dir}});
  assert.doesNotMatch(timeline.innerHTML, /cm-approval-card/);
  notify('ui/notifications/tool-result', {isError: true, content: [{type:'text', text:'Cross-dir rejected'}]});
  await until(() => timeline.innerHTML.includes('Cross-dir rejected'));
  assert.doesNotMatch(timeline.innerHTML, /cm-approval-card/);
  notify('ui/notifications/tool-cancelled', {reason: 'User aborted'});
  await until(() => timeline.innerHTML.includes('User aborted'));
  assert.doesNotMatch(timeline.innerHTML, /cm-approval-card/);
  assert.equal(calls('app_approve_dispatch').length, 0);
  process.exit(0);
}

if (paneUnbound) {
  await until(() => timeline.innerHTML.includes('approved-id'));
  assert.match(timeline.innerHTML, /通用面板模式/);
  click('approve-dispatch', {dispatchId: round.dispatch_id});
  await until(() => calls('app_approve_dispatch').length === 1 && timeline.innerHTML.includes('cm-notice-banner'));
  assert.equal(log.filter(r => r.method === 'ui/message').length, 0, 'Unbound pane must not auto-message host chat');
  process.exit(0);
}

if (paneCross) {
  await until(() => timeline.innerHTML.includes('approved-id'));
  click('select-session', {sessionKey: otherDetail.session_key, dispatchId: otherRound.dispatch_id});
  await until(() => timeline.innerHTML.includes('other-pending-id'));
  assert.match(timeline.innerHTML, /跨会话浏览模式/);
  click('approve-dispatch', {dispatchId: otherRound.dispatch_id});
  await until(() => calls('app_approve_dispatch').length === 1 && timeline.innerHTML.includes('cm-notice-banner'));
  assert.equal(log.filter(r => r.method === 'ui/message').length, 0, 'Cross-session approval must not message host chat');
  assert.match(timeline.innerHTML, /复制回执给 Gemini/);
  process.exit(0);
}

assert.equal(calls('app_get_quota').length, pane ? 1 : 0);
assert.equal(mode(globalOverview ? 'overview' : 'detail'), 'true');
if (inline) {
  assert.equal(timers.has(300_000), false, 'Inline card must not schedule quota refresh timer');
  assert.doesNotMatch(timeline.innerHTML, /Earlier completed round/);
  click('quota-pill');
  assert.equal(mode('detail'), 'true');
}
if (claudeInline) {
  await until(() => timeline.innerHTML.includes('cm-approval-card'));
  assert.match(timeline.innerHTML, /Claude · Google 订阅/);
  assert.match(timeline.innerHTML, /claude-opus-5-5/);
  assert.match(timeline.innerHTML, /claude-sonnet-5-5/);
  assert.doesNotMatch(timeline.innerHTML, /gpt-6\.2-astra/, 'Claude draft must never leak Codex models');
  assert.doesNotMatch(timeline.innerHTML, /data-draft-field="fastMode"/, 'Claude draft must hide Fast Mode');
  assert.doesNotMatch(timeline.innerHTML, /value="ultra"/, 'Claude effort select must omit ultra');
  assert.match(timeline.innerHTML, /同意并派发给 Claude/);
  click('approve-dispatch', {dispatchId: round.dispatch_id});
  await until(() => calls('app_approve_dispatch').length === 1 && log.some(r => r.method === 'ui/message'));
  assert.equal(calls('app_approve_dispatch').at(-1).params.arguments.fast_mode, false);
  assert.match(log.find(r => r.method === 'ui/message').params.content[0].text, /批准 Claude（Google 订阅）派单 approved-id/);
  assert.match(timeline.innerHTML, /Claude 正在启动|Claude/);
  process.exit(0);
}

if (claudeGlobal) {
  await until(() => timeline.innerHTML.includes('Claude 剩余额度'));
  assert.match(timeline.innerHTML, /Google 订阅/);
  assert.match(timeline.innerHTML, /尚未开始计窗/);
  assert.match(timeline.innerHTML, /刷新 Claude/);
  click('refresh-quota', {provider: 'claude_agy'});
  await until(() => element('.cm-toast').textContent === 'Claude 额度已实时校准');
  assert.equal(calls('app_refresh_quota').at(-1).params.arguments.provider, 'claude_agy');
  process.exit(0);
}

if (globalOverview) {
  assert.equal(focused, '');
  assert.equal(calls('app_get_session').length, 0);
  assert.match(timeline.innerHTML, /周限额（7天）/);
  assert.match(timeline.innerHTML, /刷新额度/);
  assert.match(timeline.innerHTML, /Report project/);
  assert.match(timeline.innerHTML, /Website project/);
  assert.match(timeline.innerHTML, /<article[^>]*data-action="select-session"\s+data-session-key="session\/approved-id"/);
  assert.equal(calls('app_refresh_quota').length, 0);
  click('refresh-quota');
  await until(() => element('.cm-toast').textContent === '额度已实时校准');
  assert.equal(calls('app_refresh_quota').length, 1);
  assert.match(timeline.innerHTML, /实时校准/);
  quotaFailure = true;
  click('refresh-quota');
  await until(() => element('.cm-toast').textContent === '已显示可用额度，校准或缓存未完成');
  assert.match(timeline.innerHTML, /本地快照/);
  quotaFailure = false;
  waitForQuota = true;
  const polls = calls('app_get_fingerprint').length;
  quotaTick();
  quotaTick();
  tick();
  await until(() => calls('app_get_fingerprint').length === polls + 1 && dispatchInFlight === 0);
  assert.equal(inFlight, 1, 'The fingerprint poll must complete during quota calibration');
  await until(() => inFlight === 0);
  assert.equal(calls('app_refresh_quota').length, 3);
  click('select-session', {sessionKey:detail.session_key, dispatchId:round.dispatch_id});
  await until(() => timeline.innerHTML.includes('cm-human-summary') && focused.includes('approved-id'));
  assert.equal(mode('detail'), 'true');
}
if (inline) {
  assert.equal(focused, '', 'Inline card must not steal focus or hijack outer chat scroll');
} else {
  assert.ok(focused.includes('approved-id'));
}
assert.equal(calls('app_get_session').at(-1).params.arguments.session_key,threadLaunch ? detail.session_key : round.dispatch_id);
assert.match(timeline.innerHTML,/cm-approval-card/);
assert.match(timeline.innerHTML,/Show what changed in the report/);
assert.match(timeline.innerHTML,/Report review/);
assert.match(timeline.innerHTML,/cm-tech-prompt-drawer/);
assert.doesNotMatch(timeline.innerHTML,/technical fixture prompt/);
click('toggle-tech-prompt', {dispatchId:round.dispatch_id});
assert.match(timeline.innerHTML,/technical fixture prompt/);
click('toggle-tech-prompt', {dispatchId:round.dispatch_id});
assert.doesNotMatch(timeline.innerHTML,/technical fixture prompt/);
click('toggle-theme');
await until(() => document.documentElement.dataset.themeSource === 'manual');
assert.equal(document.documentElement.dataset.theme, 'light');
assert.equal(document.documentElement.style['--color-text-primary'], undefined);
click('toggle-theme');
await until(() => document.documentElement.dataset.themeSource === 'host');
assert.equal(document.documentElement.style['--color-text-primary'], '#fff');
const nLists = calls('app_list_state').length;
const nDetails = calls('app_get_session').length;
const nFingerprints = calls('app_get_fingerprint').length;
tick(); tick(); tick();
await until(() => calls('app_get_fingerprint').length === nFingerprints + 1 && inFlight === 0);
assert.equal(calls('app_list_state').length,nLists);
await delay(1);
state.fingerprint = 'b';
waitForDetail = true;
tick();
await until(() => calls('app_list_state').length === nLists + 1);
tick();
await until(() => inFlight === 0 && calls('app_get_session').length === nDetails + 1);
assert.match(timeline.innerHTML,/data-draft-field="fastMode"/);
if (!hasMessage) assert.match(timeline.innerHTML,/全局视图模式/);
assert.doesNotMatch(timeline.innerHTML,/cm-fast-pill/);
timeline.listeners.get('change')({target:{dataset:{draftField:'fastMode',draftId:round.dispatch_id},value:'on'}});
assert.match(timeline.innerHTML,/cm-fast-pill/);
click('approve-dispatch',{dispatchId:round.dispatch_id});
await until(() => hasMessage ? log.some(r=>r.method==='ui/message') : element('.cm-toast').textContent?.includes('全局视图'));
assert.equal(calls('app_approve_dispatch').length, 1);
assert.equal(calls('app_approve_dispatch').at(-1).params.arguments.fast_mode, true);
// Running execution steps must be collapsed by default and expand only on explicit click.
assert.doesNotMatch(timeline.innerHTML, /cm-exec-body/);
click('toggle-exec', {dispatchId: round.dispatch_id});
assert.match(timeline.innerHTML, /cm-exec-body/);
click('toggle-exec', {dispatchId: round.dispatch_id});
assert.doesNotMatch(timeline.innerHTML, /cm-exec-body/);
if (hasMessage) {
  const msg = log.find(r=>r.method==='ui/message').params;
  assert.equal(msg.role,'user');
  assert.match(msg.content[0].text,/已在 Codex Monitor 批准派单 approved-id（模型 gpt-test \/ high \/ read-only · Fast Mode）/);
} else {
  assert.match(timeline.innerHTML, /cm-notice-banner/);
  assert.match(timeline.innerHTML, /复制回执给 Gemini/);
  click('dismiss-notice');
  assert.doesNotMatch(timeline.innerHTML, /cm-notice-banner/);
}
click('cancel-dispatch',{dispatchId:round.dispatch_id});
await until(() => element('.cm-toast').textContent === '已发送停止信号');
// Final reply must also be collapsed by default and expand only on explicit click.
assert.match(timeline.innerHTML, /cm-reply-toggle/);
assert.doesNotMatch(timeline.innerHTML, /cm-reply-body/);
click('toggle-reply', {dispatchId: round.dispatch_id});
assert.match(timeline.innerHTML, /cm-reply-body/);
assert.match(timeline.innerHTML, /detailed audit output/);
click('toggle-reply', {dispatchId: round.dispatch_id});
assert.doesNotMatch(timeline.innerHTML, /cm-reply-body/);
click('open-file',{filePath:'/tmp/a b#?.md'});
await until(() => element('.cm-toast').textContent === '当前视图无法打开此文件');
assert.deepEqual(log.find(r=>r.method==='com.google.antigravity/toggle-aux-pane').params,
  {tabType:'fileView',uri:'file:///tmp/a%20b%23%3F.md'});
for (const r of detail.rounds) if (r.dispatch_id === round.dispatch_id) r.status = 'pending_approval';
round.status = 'pending_approval';
notify('ui/notifications/tool-result',{content:[],structuredContent:{
  ...(inline ? {dispatch_id:'approved-id', session_key:detail.session_key, surface:'inline_approval'} : {list_state:state}),
  selected_dispatch_id:'approved-id',
}});
await until(() => element('.cm-timeline-inner').innerHTML.includes('cm-approval-card'));
click('toggle-reject',{dispatchId:round.dispatch_id});
element('.cm-timeline-inner').listeners.get('input')({target:{dataset:{draftField:'rejectReason',draftId:round.dispatch_id},value:'revise'}});
click('confirm-reject',{dispatchId:round.dispatch_id});
await until(() => calls('app_reject_dispatch').length && (hasMessage ? log.filter(r=>r.method==='ui/message').length===2 : element('.cm-toast').textContent==='已拒绝派单'));
assert.equal(calls('app_reject_dispatch').at(-1).params.arguments.reason, 'revise');
if (hasMessage) assert.match(log.filter(r=>r.method==='ui/message').at(-1).params.content[0].text,/拒绝派单 approved-id。原因：revise/);
else {
  assert.equal(log.filter(r=>r.method==='ui/message').length,0);
  assert.match(timeline.innerHTML, /cm-notice-banner/);
}
if (inline) {
  assert.equal(timers.has(800), false, 'Terminal inline card must stop 800ms polling');
}
assert.equal(maximum,1);
