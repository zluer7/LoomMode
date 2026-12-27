'use strict';

const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="loommode-request"]').content;
const roleNames = ['Decision', 'Promoter', 'Constraint', 'Discussant', 'Executor'];
const labels = {
  RUNNING: '运行中', WAITING: '等待', NEW: '待启动', STOPPED: '已停在流程边界', COMPLETED: '已完成',
  CLOSED: '已关闭', FAILED: '运行异常', DRAINING: '等待安全退出', HUMAN_BLOCK: '暂停并等待处理',
  HUMAN_GATE: '等待 Owner 决定', RECOVERY_REQUIRED: '等待正式恢复决定',
  STAGE_REVIEW: '阶段独立审查', STAGE_PLANNING: '阶段规划', STAGE_PLAN_DECISION: '阶段计划决定',
  TASK_SELECTION: '选择任务', CONSTRAINT_DRAFT: '编写任务约束', DISCUSS_NORMAL: '讨论任务约束',
  CONSTRAINT_FINALIZE: '定稿任务约束', EXECUTOR_IMPLEMENT: '实施与测试', EXECUTOR_REPORT_READY: '登记执行报告',
  PROMOTER_RESULT_REVIEW: '审查任务成果', INDEPENDENT_REVIEW: '独立审查', COMMIT_AUTHORIZATION: '核验检查点授权',
  EXECUTOR_LOCAL_COMMIT: '建立任务检查点', TASK_COMPLETE: '任务收束', STAGE_ACCEPTANCE: '阶段独立验收',
  STAGE_ISSUE_TRIAGE: '阶段问题分流', STAGE_SETTLEMENT: '核对阶段成果', STAGE_MACHINE_CLOSE: '核验阶段收束条件',
  STAGE_KNOWLEDGE: '整理阶段知识', STAGE_CLOSE_SYNC: '同步正式记录', ROLE_MEMORY_CONSOLIDATION: '整理角色经验',
  DECISION_MEDIATION: 'Decision 协调', OWNER_SUMMARY: 'Decision 汇报', STAGE_START: '阶段入口',
  ACTIVE: '活动中', RETAINED: '已建立', RELEASED: '已释放', RETIRED: '已退役', RELEASABLE: '待释放',
  ACKNOWLEDGED: '归档已确认', REJECTED: '原生归档被拒', NOT_ATTEMPTED: '已记录逻辑退役',
  UNVERIFIED: '暂未核实', HELD: '持有',
  TASK_INTENT: '任务意图', FINAL_TASK_CONSTRAINT: '正式任务约束', EXECUTION_REPORT: '执行报告',
  INDEPENDENT_REVIEW: '独立审查报告', ACCEPTANCE: '验收记录', DECISION_NOTICE: 'Decision 正式通知',
  STAGE_RECORD: '阶段记录',
  COMPLETE_STAGE_REVIEW: '结束阶段审阅', APPROVE_STAGE: '接受当前阶段', REJECT_STAGE: '拒绝当前阶段',
  REQUEST_MORE_WORK: '要求补充工作', RESOLVE_HUMAN_BLOCK: '按正式依据解除阻断',
  existing_chatgpt_subscription_codex_app_server: 'Codex · 现有订阅', deepseek_chat: '独立 DeepSeek',
  codex_app_server_with_deepseek_executor: 'Codex 驱动 · DeepSeek Executor',
  COMMIT: '已核 Git 检查点', COMMIT_COMPLETE: '已核 Git 检查点', NO_DEV_CHANGE: '已核无改动',
  MANAGED_STARTED: 'Host 已接收 START', ALREADY_CONNECTED: '已连接原 Run',
  OWNER_STOP_LATCHED: 'Host 已接收暂停请求，等待实际边界', EVENT_QUEUED: 'Host 已登记请求，等待处理',
  AUTO_RUNNING: '已提交自动运行唤醒请求', SAFE_DIAGNOSTIC: '已收到 Host 关闭回执'
};
const translate = value => value ? (labels[value] || value) : '—';
const profileList = [];
let chosen = null;
let snapshot = null;
let connected = false;
let loading = false;
let working = false;
let dialogPending = null;

function element(tag, value, cls) {
  const node = document.createElement(tag);
  if (value != null) node.textContent = value;
  if (cls) node.className = cls;
  return node;
}

function list(node, items, text) {
  node.replaceChildren(...(items.length ? items : [element('li', text, 'muted')]));
}

function facts(node, pairs) {
  node.replaceChildren(...pairs.flatMap(([key, value]) => [element('dt', key), element('dd', value || '—')]));
}

async function json(path, init = {}) {
  const result = await fetch(path, {cache: 'no-store', ...init});
  const body = await result.json();
  if (!result.ok) throw new Error(body.error || '无法核验请求结果。');
  return body;
}

function endpoint(path, args = {}) {
  return path + '?' + new URLSearchParams({profile: chosen.id, ...args});
}

function configuration() {
  $('project-name').textContent = chosen.project;
  $('workspace').textContent = chosen.workspace;
  const stageNames = chosen.stages?.join(' → ') || chosen.initial_stage;
  $('scope').replaceChildren(element('p', stageNames), element('p', chosen.tasks?.join(' · ') || '现有 Host 绑定'));
  const windows = Object.entries(chosen.soft_windows || {}).filter(([, on]) => on).map(([name]) => name);
  const limits = Object.entries({...chosen.limits, ...chosen.business_limits}).map(([key, value]) => `${key} = ${value}`);
  facts($('settings'), [
    ['运行路线', translate(chosen.runtime)], ['Codex 版本', chosen.codex_versions?.join('、')],
    ['API 模型', Object.values(chosen.api_models || {}).join('、') || '本配置未选择'],
    ['会话策略', {stage: '阶段内复用', fresh: '每次独立', compatible: '兼容模式'}[chosen.role_policy]],
    ['软窗口', chosen.scope ? (windows.join('、') || '关闭') : '随原 Host 配置'],
    ['明确限额', chosen.scope ? (limits.join('、') || '无附加限额') : '随原 Host 配置'],
    ['授权有效期', chosen.valid_until ? new Date(chosen.valid_until).toLocaleString() : null]
  ]);
}

function render() {
  const data = snapshot || {};
  const live = connected && data.connection === 'LIVE';
  const safety = connected && data.connection === 'SAFETY_ONLY';
  const stale = !live && !safety && Boolean(data.run);
  const selectable = connected ? data.controls || {} : {};
  $('connection').textContent = live ? '已连接原 Host' : (safety ? '已连接安全诊断' : (stale ? '连接中断 · 显示上次观测' : '未连接 Host'));
  $('connection').classList.toggle('live', live);
  $('observed').textContent = data.observed_at ? `观测于 ${new Date(data.observed_at).toLocaleTimeString()}` : '';
  for (const action of ['start', 'pause', 'resume', 'close']) $(action).disabled = working || !selectable[action];
  $('refresh').disabled = working;
  facts($('current'), [
    ['Run', data.run], ['Stage', data.stage || (!data.run ? chosen?.initial_stage : null)], ['Task', data.task],
    ['目标', data.goal], ['活动', translate(data.node)], ['责任角色', data.role],
    ['运行状态', live || safety ? translate(data.status === 'COMPLETED' ? data.status : data.phase || data.status) : (stale ? '上次观测' : '尚未取得运行状态')],
    ['Writer', translate(data.writer)]
  ]);
  $('notice').textContent = data.notice?.verification === 'VERIFIED' ? data.notice.body : '当前尚无已核的 Decision 汇报。';
  $('attention').hidden = !data.attention;
  $('attention').textContent = data.attention || '';
  const gates = selectable.gate || [];
  const form = $('gate-form');
  form.hidden = !gates.length;
  const priorGate = $('gate-choice').value;
  $('gate-choice').replaceChildren(...gates.map(event => {
    const option = element('option', translate(event));
    option.value = event;
    return option;
  }));
  if (gates.includes(priorGate)) $('gate-choice').value = priorGate;

  const sessions = data.sessions || [];
  const retired = sessions.filter(row => ['RELEASED', 'RETIRED', 'RELEASABLE'].includes(row.state));
  $('session-count').textContent = sessions.length ? `${sessions.length} 条已观察会话` : '';
  $('team').replaceChildren(...roleNames.map(role => {
    const isActive = live && data.role === role && data.activity === 'IN_FLIGHT';
    const card = element('div', null, isActive ? 'role active' : 'role');
    const candidates = sessions.filter(row => row.stage === data.stage && (row.role === role || (role === 'Executor' && row.role === 'Review')));
    const row = candidates.findLast(item => !retired.includes(item)) || candidates.at(-1);
    card.append(element('strong', role), element('span', isActive ? '当前活动' : (row ? translate(row.state) : '待观察'), 'muted'));
    if (row) {
      card.append(element('p', row.model), element('p', row.thread_id, 'mono'));
      if (row.turn_id) card.append(element('p', 'turn ' + row.turn_id, 'mono'));
    }
    return card;
  }));
  $('archives').hidden = !retired.length;
  $('archive-list').replaceChildren(...retired.map(row => element('div',
    `${row.stage} · ${row.role} · ${translate(row.archive || row.state)} · ${row.thread_id}`, 'archive-row mono')));

  const phases = data.completed_stages || [];
  const progress = phases.map(row => element('li', `${row.stage} 已收束 · ${row.tasks.length} 个 Task`));
  for (const [task, disposition] of Object.entries(data.checkpoints || {})) {
    progress.push(element('li', `${task} · ${translate(disposition)}`));
  }
  if (data.claims != null) progress.push(element('li', `已核派发 ${data.claims} 次`, 'muted'));
  list($('progress'), progress, '尚无已观察的检查点。');
  const events = [...(data.events || [])].reverse();
  $('timeline-details').hidden = !events.length;
  list($('timeline'), events.slice(0, 16).map(row => element('li', `${row.sequence} · ${translate(row.node)}`)), '');
  list($('reports'), (data.reports || []).map(report => {
    const item = element('li');
    const button = element('button', translate(report.label));
    button.type = 'button';
    button.disabled = !live;
    button.addEventListener('click', () => evidence(report));
    item.append(button, element('span', report.reference.split('#sha256=')[0], 'path'));
    return item;
  }), '尚无可核的正式记录。');
}

async function refresh() {
  if (!chosen || loading) return;
  const id = chosen.id;
  loading = true;
  try {
    const data = await json(endpoint('/api/status'));
    if (chosen.id !== id) return;
    connected = data.connection !== 'STATUS_UNAVAILABLE';
    if (['LIVE', 'SAFETY_ONLY'].includes(data.connection) || !snapshot?.run) snapshot = data;
    if (data.connection === 'NOT_CONNECTED' && snapshot?.run) connected = false;
  } catch {
    if (chosen.id === id) connected = false;
  } finally {
    loading = false;
    render();
    if (chosen?.id !== id) void refresh();
  }
}

async function dialog(title, body, confirmLabel = '') {
  while (dialogPending) await dialogPending;
  const view = $('dialog');
  $('dialog-title').textContent = title;
  $('dialog-body').textContent = body;
  $('confirm').textContent = confirmLabel;
  $('confirm').hidden = !confirmLabel;
  view.returnValue = 'cancel';
  view.showModal();
  dialogPending = new Promise(resolve =>
    view.addEventListener('close', () => resolve(view.returnValue === 'confirm'), {once: true}));
  try {
    return await dialogPending;
  } finally {
    dialogPending = null;
  }
}

async function evidence(report) {
  try {
    const value = await json(endpoint('/api/report', {id: report.id}));
    await dialog(translate(value.label), `${value.content}${value.truncated ? '\n\n预览已截断' : ''}`);
  } catch (error) {
    await dialog('原件暂不可预览', `${error.message}\n\n${report.reference}`);
  }
}

async function control(action) {
  if (working || !chosen) return;
  const profile = chosen;
  const state = snapshot || {};
  const frame = {profile: profile.id, action};
  if (action === 'start') {
    if (!(await dialog('启动已准备的委托', `${profile.label}\n${profile.stages?.join(' → ')}\n\n${profile.goal || ''}`, '确认启动'))) return;
    frame.fingerprint = profile.fingerprint;
  } else {
    frame.run = state.run;
    if (action !== 'close') frame.revision = state.revision;
    if (action === 'close' && !(await dialog('停止后台', `关闭 Run ${state.run}。Host 将停止后继派发并等待已在途活动的安全边界。`, '确认停止'))) return;
    if (action === 'pause') {
      if (!(await dialog('请求暂停', '暂停请求发送到当前原 Run。请根据 Host 回执和后续事实确认暂停边界。', '确认暂停'))) return;
      frame.direction = '通过本地控制台明确请求暂停当前 Run。';
    }
    if (action === 'gate') {
      frame.event = $('gate-choice').value;
      frame.direction = $('gate-direction').value;
      if (!(await dialog('提交 Owner 决定', `${translate(frame.event)}\n\n${frame.direction}`, '确认提交'))) return;
    }
  }
  working = true;
  $('control-status').textContent = '等待原 Host 回执。';
  render();
  try {
    const result = await json('/api/control', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-LoomMode-Request': token}, body: JSON.stringify(frame)});
    $('control-status').textContent = result.cleanup_proved && !result.writer_held ?
      `Writer 已释放。${result.workers_joined}/${result.workers_started} 个 Worker 已回收。` : translate(result.receipt);
    if (action === 'gate') $('gate-direction').value = '';
  } catch (error) {
    $('control-status').textContent = error.message;
  } finally {
    working = false;
    await refresh();
  }
}

function selectProfile() {
  chosen = profileList.find(row => row.id === $('profile').value);
  if (!chosen) return;
  snapshot = null;
  connected = false;
  sessionStorage.setItem('loommode-profile', chosen.id);
  $('control-status').textContent = '';
  configuration();
  render();
  resetMobile();
  void refresh();
}

function selectProject(previous) {
  $('profile').replaceChildren(...profileList.filter(row => row.workspace === $('project').value).map(row => {
    const option = element('option', row.label);
    option.value = row.id;
    return option;
  }));
  if ([...$('profile').options].some(option => option.value === previous)) $('profile').value = previous;
  selectProfile();
}

const mobileEvents = {
  task_completed: 'Task 完成', stage_completed: 'Stage 收束', owner_decision: 'Owner 决策',
  blocked: '确认阻断', delegation_completed: '委托完成', test: '测试通知'
};
const mobileResults = {
  SENDING: '后台发送中', ACCEPTED: '服务已接受 · 手机实收待确认', FAILED: '发送失败',
  CANCELED: '已放弃旧设置下的发送', UNCONFIRMED: '发送结果未确认', TLS_ERROR: 'TLS 错误',
  TIMEOUT: '超时 · 接受结果未知', NETWORK_ERROR: '网络异常', RESPONSE_INVALID: '响应无法核验',
  RATE_LIMITED: '发送限流', REDIRECT_REFUSED: '重定向被拒绝', HTTP_ERROR: 'HTTP 失败',
  SEND_FAILED: '服务返回发送失败', INVALID_RECEIVER: '接收端无效', DAILY_LIMIT: '服务达到日限额',
  PROVIDER_REJECTED: '服务未接受', SENDER_ERROR: '发送组件异常'
};
const mobileChecks = [...document.querySelectorAll('.mobile-events input')];
let mobile = null;
let mobileBusy = false;
let mobileDirty = false;
let mobileRead = 0;

function mobileControls() {
  $('mobile-fields').disabled = !mobile || mobileBusy;
  $('mobile-test').disabled = mobileBusy || mobileDirty || !mobile?.enabled || !mobile?.ready;
}

function resetMobile() {
  mobile = null;
  mobileDirty = false;
  $('mobile-feedback').textContent = '';
  $('mobile-state').textContent = '正在读取本机通知设置。';
  $('mobile-result').textContent = '';
  mobileControls();
  void refreshMobile(true);
}

async function refreshMobile(populate = false) {
  if (!chosen || (mobileBusy && !populate)) return;
  const id = chosen.id;
  const read = ++mobileRead;
  try {
    const state = await json(endpoint('/api/notifications'));
    if (chosen.id !== id || read !== mobileRead) return;
    if (populate || (!mobileDirty && !mobileBusy)) {
      mobile = state;
      $('mobile-enabled').checked = state.enabled;
      $('mobile-mode').value = state.mode;
      for (const input of mobileChecks) input.checked = state.events.includes(input.value);
    }
    $('mobile-state').textContent = !state.enabled ? '已关闭' :
      (state.ready ? '已开启 · 所选通道已配置' : '暂停发送 · 请重新确认本机接收端');
    const recent = state.recent;
    const attempts = recent?.attempts.map(row => {
      if (row.result !== 'ACCEPTED') return `${row.provider} · ${mobileResults[row.result]}`;
      return recent.status === 'ACCEPTED' && recent.attempts.length === 1 ? row.provider : `${row.provider} · 已接受`;
    }).join(' / ');
    $('mobile-result').textContent = recent ?
      `${new Date(recent.time * 1000).toLocaleString()} · ${mobileEvents[recent.event]} · ${mobileResults[recent.status]}${attempts ? '（' + attempts + '）' : ''}` :
      '暂无发送记录。';
  } catch (error) {
    if (chosen.id !== id || read !== mobileRead) return;
    mobile = null;
    $('mobile-state').textContent = error.message;
  }
  mobileControls();
}

async function mobileAction(test) {
  if (!chosen || !mobile || mobileBusy) return;
  const profile = chosen;
  const enabled = $('mobile-enabled').checked;
  const mode = $('mobile-mode').value;
  const frame = {profile: profile.id, revision: mobile.revision, confirmed: false};
  if (!test) Object.assign(frame, {enabled, mode, events: mobileChecks.filter(input => input.checked).map(input => input.value)});
  if (test || enabled) {
    const modeLabel = $('mobile-mode').selectedOptions[0].textContent;
    const detail = test ? `向已配置的 ${modeLabel} 接收端发送固定的测试文字。` :
      `允许通过 ${modeLabel} 发送所选事件的固定提示。测试发送需单独确认。`;
    if (!(await dialog(test ? '发送测试通知' : '确认通知设置', detail, test ? '确认发送' : '确认保存'))) return;
    frame.confirmed = true;
  }
  if (chosen !== profile) return;
  mobileBusy = true;
  mobileControls();
  try {
    const response = await json('/api/notifications/' + (test ? 'test' : 'settings'), {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-LoomMode-Request': token},
      body: JSON.stringify(frame)
    });
    if (chosen !== profile) return;
    $('mobile-feedback').textContent = test ? '测试通知已排队，请查看最近结果。' :
      (response.host_refreshed === false ? '设置已保存。未取得当前 Host 的更新回执。' : '设置已保存。');
    mobileDirty = false;
    await refreshMobile(true);
  } catch (error) {
    if (chosen === profile) $('mobile-feedback').textContent = error.message;
  } finally {
    mobileBusy = false;
    mobileControls();
  }
}

async function startPage() {
  render();
  try {
    profileList.push(...await json('/api/profiles'));
    const projects = new Map(profileList.map(row => [row.workspace, row.project]));
    $('project').replaceChildren(...[...projects].map(([workspace, name]) => {
      const option = element('option', name);
      option.value = workspace;
      return option;
    }));
    const previous = sessionStorage.getItem('loommode-profile');
    const last = profileList.find(row => row.id === previous);
    if (last) $('project').value = last.workspace;
    selectProject(previous);
  } catch (error) {
    $('control-status').textContent = error.message;
  }
}

for (const action of ['start', 'pause', 'resume', 'close']) $(action).addEventListener('click', () => control(action));
$('gate-form').addEventListener('submit', event => { event.preventDefault(); void control('gate'); });
$('project').addEventListener('change', () => selectProject());
$('profile').addEventListener('change', selectProfile);
$('refresh').addEventListener('click', refresh);
for (const input of [$('mobile-enabled'), $('mobile-mode'), ...mobileChecks]) {
  input.addEventListener('change', () => { mobileDirty = true; mobileControls(); });
}
$('mobile-save').addEventListener('click', () => void mobileAction(false));
$('mobile-test').addEventListener('click', () => void mobileAction(true));
setInterval(refresh, 5000);
setInterval(() => void refreshMobile(), 3000);
void startPage();
