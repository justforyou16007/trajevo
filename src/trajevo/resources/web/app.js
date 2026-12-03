const $ = id => document.getElementById(id);

const state = {
  runs: [],
  selected: null,
  detail: null,
  tree: null,
  tab: 'overview',
  node: null,
  view: 'timeline',
  file: '',
  directory: '',
  polling: false,
  closed: new Set(),
  treeSignature: '',
};

const labels = {
  new: '待启动',
  producing: '正在生产',
  completed: '已完成',
  incomplete: '未达目标',
  interrupted: '已中断',
  stopped: '已停止',
  budget_exhausted: '预算耗尽',
};

const STATUS = {
  running: '进行中',
  new: '启动中',
  blocked: '等总控答复',
  evaluating: '等测评结果',
  accepted: '已通过',
  unfinished: '未通过',
  cancelled: '已取消',
};

const KIND = {
  build: '父题',
  derive: '派生',
  salvage: '抢救',
  adopt: '种子',
  desk: '总控',
  reuse: '重用',
};

const REVISION = {
  accepted: '通过',
  rejected: '被拒',
  unscored: '未评分',
  evaluating: '测评中',
};

let toastTimer;
let timelineLoading = false;
let threadLoading = false;
let treeLoading = false;

function toast(message) {
  $('toast').textContent = message;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    $('toast').hidden = true;
  }, 4500);
}

async function api(path) {
  const response = await fetch(path);
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    data = { error: text };
  }
  if (!response.ok) {
    throw new Error(data.error || `请求失败 (${response.status})`);
  }
  return data;
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function badge(run) {
  if (run.active && ['new', 'interrupted', 'stopped', 'incomplete'].includes(run.status)) {
    return '运行中';
  }
  return labels[run.status] || run.status;
}

function tone(run) {
  if (run.active) return 'running';
  if (run.status === 'completed') return 'completed';
  if (['incomplete', 'interrupted', 'budget_exhausted'].includes(run.status)) return 'failed';
  return '';
}

function duration(seconds) {
  if (!seconds) return '—';
  const s = Math.floor(seconds);
  if (s >= 3600) {
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }
  return `${Math.floor(s / 60)}m ${s % 60}s`;
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制');
  } catch {
    toast('复制失败，请手动选择文本。');
  }
}

// Sidebar & tabs

function renderRuns() {
  const query = $('search').value.toLowerCase();
  $('runs').replaceChildren();
  const matched = state.runs.filter(r => `${r.name} ${r.prompt}`.toLowerCase().includes(query));
  for (const run of matched) {
    const item = el('button', undefined, `run-item${run.id === state.selected ? ' selected' : ''}`);
    item.type = 'button';
    item.append(el('strong', run.name));
    const small = el('small');
    const dateText = new Date(run.created_at * 1000).toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' });
    small.append(el('span', '', 'live-dot'), el('span', badge(run)), el('span', dateText, 'date'));
    item.append(small);
    item.onclick = () => select(run.id);
    $('runs').append(item);
  }
  if (!state.runs.length) {
    $('runs').append(el('p', '还没有生产记录', 'empty-note'));
  }
}

async function select(id) {
  state.selected = id;
  state.node = null;
  state.tree = null;
  state.file = '';
  state.directory = '';
  state.treeSignature = '';
  state.closed = new Set();
  showNode(null);
  $('file-list').replaceChildren();
  $('file-content').textContent = '';
  $('file-name').textContent = '选择文件预览';
  $('copy-file').hidden = true;
  location.hash = id;
  renderRuns();
  await refreshDetail();
  if (state.tab === 'files') await loadFiles('');
  if (state.tab === 'logs') await loadConsole();
}

function showTab(name, load = true) {
  state.tab = name;
  document.querySelectorAll('.tab').forEach(node => {
    const active = node.dataset.tab === name;
    node.classList.toggle('active', active);
    node.setAttribute('aria-selected', String(active));
  });
  document.querySelectorAll('.tab-panel').forEach(node => {
    node.hidden = node.id !== name;
  });
  if (name === 'files' && state.selected && load) loadFiles(state.file || state.directory);
  if (name === 'logs' && state.selected) loadConsole();
  if (name === 'tasks') {
    renderTree();
    loadTree();
  }
}

// Overview: the run in numbers, each direction's progress and the latest run report.

const ORIGIN = {
  reuse: '重用旧题',
  build: '父题',
  derive: '派生题',
  salvage: '抢救题',
  adopt: '种子',
  other: '其他',
};

const METRICS = [
  ['tool_calls', '工具调用 / 条'],
  ['assistant_turns', '回复轮次 / 条'],
  ['user_turns', '模拟用户轮次 / 条'],
  ['reasoning_per_reply', '推理字符 / 条回复'],
  ['tokens', '上下文 token / 条'],
  ['calls_over_reference', '工具调用 ÷ 参考解'],
];

function number(value) {
  if (value == null) return '—';
  if (Math.abs(value) >= 1000) return Math.round(value).toLocaleString('zh-CN');
  return String(Math.round(value * 100) / 100);
}

function renderProfile(profile) {
  $('profile-panel').hidden = !profile;
  if (!profile) return;
  const s = profile.sources;
  const tasks = Object.values(s.tasks).reduce((a, b) => a + b, 0);
  const records = Object.values(s.records).reduce((a, b) => a + b, 0);
  const facts = [
    [
      `${Object.values(s.directions).reduce((a, b) => a + b, 0)}`,
      '个方向',
      `自建世界 ${s.directions.own_world || 0} · 沿用项目库世界 ${s.directions.library_world || 0} · 重用旧题 ${s.directions.reuse || 0}`,
    ],
    [
      `${(s.environments.made || 0) + (s.environments.reused || 0)}`,
      '个环境版本',
      `本运行做的 ${s.environments.made || 0} · 项目库沿用 ${s.environments.reused || 0}`,
    ],
    [
      `${tasks}`,
      '道题有记录',
      Object.entries(s.tasks).map(([k, v]) => `${ORIGIN[k] || k} ${v}`).join(' · '),
    ],
    [
      `${records}`,
      '条训练记录',
      `平均每道题 ${s.records_per_task} 条`,
    ],
  ];
  $('profile-sources').replaceChildren(
    ...facts.map(([value, label, detail]) => {
      const box = el('div', undefined, 'profile-fact');
      box.append(el('strong', value), el('span', label), el('small', detail));
      return box;
    }),
  );

  const table = el('table', undefined, 'profile-table');
  const head = el('tr');
  const originKeys = Object.keys(profile.by_origin);
  ['', '中位', '均值', 'p90', '峰值', ...originKeys.map(k => `${ORIGIN[k] || k}（中位）`)].forEach(t => {
    head.append(el('th', t));
  });
  table.append(head);

  for (const [key, label] of METRICS) {
    const found = profile.spreads[key];
    if (!found) continue;
    const row = el('tr');
    row.append(
      el('th', label),
      el('td', number(found.median)),
      el('td', number(found.mean)),
      el('td', number(found.p90)),
      el('td', number(found.max)),
    );
    for (const name of originKeys) {
      row.append(el('td', number(profile.by_origin[name][key])));
    }
    table.append(row);
  }
  $('profile-table').replaceChildren(table);
  $('profile-note').textContent = '按已导出的训练记录统计；token 是 rollout 模型的服务自己计的数：一条轨迹达到的最大上下文';
  $('profile-charts').replaceChildren(
    ...METRICS
      .filter(([key]) => profile.spreads[key])
      .map(([key, label]) => histogram(label, profile.spreads[key], key === 'reasoning_per_reply' ? '条回复' : '条记录')),
  );
}

function histogram(label, found, unit) {
  const box = el('figure', undefined, 'histogram');
  const max = Math.max(1, ...found.bins.map(b => b[1]));
  const bars = el('div', undefined, 'bars');
  box.append(el('figcaption', label));
  for (const [bin, count] of found.bins) {
    const col = el('div', undefined, 'bar');
    col.title = `${bin}：${count} ${unit}（${Math.round((count / found.n) * 100)}%）`;
    col.tabIndex = 0;
    const fill = el('i');
    fill.style.height = `${count ? Math.max(2, (count / max) * 100) : 0}%`;
    col.append(fill, el('span', bin));
    bars.append(col);
  }
  const peak = found.max != null ? ` · 峰值 ${number(found.max)}` : '';
  box.append(
    bars,
    el('small', `共 ${found.n} ${unit} · 中位 ${number(found.median)} · p90 ${number(found.p90)}${peak}`, 'muted'),
  );
  return box;
}

function renderDetail(run) {
  state.detail = run;
  $('empty').hidden = true;
  $('detail').hidden = false;
  $('run-name').textContent = run.name;
  $('run-badge').textContent = badge(run);
  $('run-badge').className = `badge ${tone(run)}`;
  $('copy-out').textContent = `${run.out}  ⧉`;
  $('run-prompt').textContent = run.prompt;

  const summary = run.summary || {};
  const accepted = run.directions.reduce((sum, d) => sum + d.accepted, 0);
  const target = run.target;
  $('stat-tasks').replaceChildren(document.createTextNode(String(accepted)), el('small', ` / ${target ?? '—'}`));
  $('progress').style.width = `${target ? Math.min(100, (accepted / target) * 100) : 0}%`;

  const exported = summary.n_trajectories || 0;
  const waiting = Math.max(0, accepted - exported);
  $('stat-export').textContent = `已导出 ${exported} 条轨迹 · ${summary.sft_records || 0} 条 SFT` + (waiting ? `（${waiting} 道等下次导出）` : '');
  $('stat-live').textContent = run.live;
  $('stat-load').textContent = run.load ? `负载 ${run.load.producers} 个会话 · ${run.load.trials} 个试次` : '负载 —';
  $('stat-time').textContent = duration(run.elapsed_s);
  $('stat-started').textContent = run.created_at
    ? `开始于 ${new Date(run.created_at * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })}`
    : '　';

  const average = run.elapsed_s && accepted ? accepted / (run.elapsed_s / 3600) : 0;
  const pace = run.pace || {};
  if (run.active && pace.recent !== undefined) {
    $('pace-title').textContent = `近 ${pace.window_h} 小时的速度`;
    $('stat-pace').replaceChildren(document.createTextNode(String(pace.per_hour)), el('small', ' 道/时'));
    $('stat-rate').textContent = `全程平均 ${average.toFixed(1)} 道/时`;
    $('stat-eta').textContent = pace.left
      ? (pace.eta_s ? `照这个速度，剩下 ${pace.left} 道还需约 ${duration(pace.eta_s)}` : `剩 ${pace.left} 道，近 ${pace.window_h} 小时没有通过的题`)
      : '已达到目标';
  } else {
    $('pace-title').textContent = '全程平均速度';
    $('stat-pace').replaceChildren(document.createTextNode(average ? average.toFixed(1) : '—'), el('small', average ? ' 道/时' : ''));
    $('stat-rate').textContent = '　';
    $('stat-eta').textContent = '　';
  }

  renderOutputs(summary);
  renderProfile(summary.profile);
  renderDirections(run);
  $('report').textContent = run.report ? run.report.text : '生产中每隔一段时间推给总控一份运行概况，最新一份会显示在这里。';
  $('report-time').textContent = run.report ? new Date(run.report.ts * 1000).toLocaleString('zh-CN') : '';
  $('task-count').textContent = run.accepted_nodes;
}

function renderDirections(run) {
  const box = $('directions');
  box.replaceChildren();
  for (const d of run.directions) {
    const row = el('div', undefined, 'direction');
    const head = el('div', undefined, 'direction-head');
    head.append(el('strong', d.id), el('span', `${d.accepted} / ${d.count}`, 'direction-count'), el('small', `上限 ${d.cap}`));
    const bar = el('div', undefined, 'progress');
    const fill = el('i');
    fill.style.width = `${d.count ? Math.min(100, (d.accepted / d.count) * 100) : 0}%`;
    bar.append(fill);
    const live = Object.entries(d.live).filter(([, n]) => n).map(([kind, n]) => `${KIND[kind]} ${n}`).join(' · ') || '无';
    const facts = el('p', `父题 ${d.parents} · 在跑 ${live} · 被拒 ${d.rejected}`, 'muted');
    row.append(head, bar, facts);
    if (d.saturated) row.append(el('p', `饱和：${d.saturated}`, 'warn'));
    if (d.paused) row.append(el('p', `暂停：${d.paused}`, 'warn'));
    row.onclick = () => {
      state.closed.delete(d.id);
      showTab('tasks');
      document.getElementById(`dir-${d.id}`)?.scrollIntoView({ block: 'start' });
    };
    box.append(row);
  }
  if (!run.directions.length) {
    box.append(el('p', '总控还没有规划方向。', 'empty-note'));
  }
}

// Tasks: each direction's assignments as a tree, a derived task under the one it derives from. The
// tree, with every revision and try, is fetched only while this tab is open.

async function loadTree() {
  if (treeLoading || !state.selected || state.tab !== 'tasks') return;
  const id = state.selected;
  treeLoading = true;
  try {
    const tree = await api(`/api/runs/${id}/tree`);
    if (state.selected !== id) return;
    state.tree = tree;
    renderTree();
    const node = state.node && tree.nodes.find(n => n.id === state.node);
    if (node) {
      showNode(node);
      loadSession();
    }
  } catch (error) {
    toast(error.message);
  } finally {
    treeLoading = false;
  }
}

function icon(node) {
  if (node.accepted) return '✓';
  return { running: '⟳', new: '⟳', evaluating: '…', blocked: '⏸', unfinished: '✗', cancelled: '—' }[node.status] || '·';
}

function isLive(node) {
  return ['running', 'new', 'blocked', 'evaluating'].includes(node.status);
}

function renderTree() {
  const run = state.tree;
  if (!run) {
    $('tree').replaceChildren(el('p', '正在读取题目…', 'empty-note'));
    return;
  }
  const onlyAccepted = $('only-accepted').checked;
  const onlyRunning = $('only-running').checked;
  const hideCancelled = $('hide-cancelled').checked;
  const signature = JSON.stringify([
    onlyAccepted,
    onlyRunning,
    hideCancelled,
    [...state.closed],
    state.node,
    run.nodes.map(n => [n.id, n.status, n.accepted, n.task, n.minutes_left]),
  ]);
  if (signature === state.treeSignature) return;
  state.treeSignature = signature;

  const children = {};
  const byId = Object.fromEntries(run.nodes.map(n => [n.id, n]));
  for (const n of run.nodes) {
    const parent = n.parent && byId[n.parent] ? n.parent : '';
    (children[parent] ||= []).push(n);
  }
  const match = n => {
    if (onlyRunning) return isLive(n);
    if (onlyAccepted) return n.accepted;
    return !(hideCancelled && n.status === 'cancelled' && !n.revisions.length);
  };
  const keep = n => match(n) || (children[n.id] || []).some(keep);

  const tree = $('tree');
  tree.replaceChildren();
  const directions = [
    ...run.directions.map(d => d.id),
    ...new Set(run.nodes.map(n => n.direction).filter(id => !run.directions.some(d => d.id === id))),
  ];
  let shownGroups = 0;
  for (const id of directions) {
    const roots = (children[''] || []).filter(n => n.direction === id && keep(n));
    const d = run.directions.find(x => x.id === id);
    if (onlyRunning && !roots.length) continue;
    shownGroups++;
    const group = el('details', undefined, 'tree-group');
    group.id = `dir-${id}`;
    group.open = !state.closed.has(id);
    group.ontoggle = () => {
      if (group.open) state.closed.delete(id);
      else state.closed.add(id);
    };
    const summary = el('summary');
    summary.append(el('strong', id), el('span', d ? `${d.accepted}/${d.count}` : '', 'muted'));
    group.append(summary);
    const list = el('ul', '', 'tree-list');
    for (const n of roots) list.append(branch(n, children, keep));
    group.append(list);
    if (!roots.length) {
      group.append(el('p', onlyAccepted ? '还没有通过的题。' : '还没有派单。', 'empty-note'));
    }
    tree.append(group);
  }
  if (onlyRunning && !shownGroups) {
    tree.append(el('p', '当前没有正在运行中的派单。', 'empty-note'));
  }
}

function nodeLabel(node) {
  if (node.task) return node.task;
  const live = isLive(node);
  if (node.kind === 'build') return live ? '建环境、出父题中…' : '未提交父题';
  if (node.kind === 'derive') return live ? `从 ${node.parent_task} 派生中…` : `从 ${node.parent_task} 派生（未提交）`;
  if (node.kind === 'salvage') return live ? `接力抢救 ${node.salvage_from} 中…` : `抢救 ${node.salvage_from}（未提交）`;
  if (node.kind === 'adopt') return `接入种子 ${node.seed}`;
  return '—';
}

function branch(node, children, keep) {
  const item = el('li');
  const row = el('button', undefined, `tree-node${node.id === state.node ? ' active' : ''}${node.accepted ? ' ok' : ''}`);
  row.type = 'button';
  const counted = node.revisions.find(r => r.counted) || node.revisions[node.revisions.length - 1];
  row.append(
    el('span', icon(node), 'tree-icon'),
    el('span', KIND[node.kind] || node.kind, `kind ${node.kind}`),
    el('span', nodeLabel(node), 'tree-name'),
  );
  const meta = [
    node.id.replace(`${node.direction}-`, ''),
    node.revisions.length ? `${node.revisions.length} 版` : '',
    counted && counted.tool_calls != null ? `${counted.tool_calls} 次调用` : '',
    node.minutes_left != null ? `剩 ${node.minutes_left} 分` : '',
  ].filter(Boolean).join(' · ');
  row.append(el('small', meta, 'tree-meta'));
  row.onclick = () => chooseNode(node.id);
  item.append(row);

  const kids = (children[node.id] || []).filter(keep);
  if (kids.length) {
    const list = el('ul', '', 'tree-list');
    for (const k of kids) list.append(branch(k, children, keep));
    item.append(list);
  }
  return item;
}

function chooseNode(id) {
  state.node = id;
  state.treeSignature = '';
  renderTree();
  showNode(state.tree.nodes.find(n => n.id === id));
  loadSession();
}

function showNode(node) {
  $('task-hint').hidden = !!node;
  $('task-panel').hidden = !node;
  $('session-tabs').hidden = !(node && node.session);
  $('no-session').hidden = !(node && !node.session);
  if (node && !node.session) {
    $('no-session').textContent = node.kind === 'reuse'
      ? '这道题是项目库里的旧题，由宿主原样交给本运行的模型重做，没有出题会话。上面列出了模型每次尝试的结果，点“转写”查看完整过程。'
      : '这道题由总控直接交上来，没有出题会话。';
  }
  $('actor-log').hidden = true;
  $('thread-panel').hidden = true;
  if (!node) return;

  $('task-title').textContent = node.task || node.id;
  $('task-kind').textContent = `${KIND[node.kind] || node.kind} · ${node.accepted ? '已通过' : STATUS[node.status] || node.status || ''}`;
  const kindTone = node.accepted
    ? 'completed'
    : node.status === 'unfinished'
      ? 'failed'
      : ['running', 'new', 'evaluating'].includes(node.status)
        ? 'running'
        : '';
  $('task-kind').className = `badge ${kindTone}`;

  const meta = [
    `派单 ${node.id}`,
    node.parent_task ? `父题 ${node.parent_task}` : '',
    node.salvage_from ? `接力自 ${node.salvage_from}` : '',
    node.session_actor && node.session_actor !== node.id ? `复用会话 ${node.session_actor}` : '',
    node.seed ? `种子 ${node.seed}` : '',
    node.minutes_left != null ? `剩 ${node.minutes_left} 分钟兜底时间` : '',
    node.note ? `结束原因：${node.note}` : '',
    node.workspace ? `工作区 ${node.workspace}` : '',
  ].filter(Boolean);
  $('task-meta').textContent = meta.join(' · ');

  const box = $('revisions');
  box.replaceChildren();
  for (const r of node.revisions.slice().reverse()) {
    const row = el('div', undefined, 'revision');
    const head = el('div', undefined, 'revision-head');
    const statusText = (REVISION[r.status] || r.status)
      + (r.counted ? ' · 计入' : '')
      + (r.seed ? ' · 种子' : '')
      + (r.tries ? ` · 模型通过 ${r.passed}/${r.tries}` : '');
    const revTone = r.status === 'accepted' ? 'completed' : r.status === 'rejected' ? 'failed' : '';
    head.append(el('code', r.key), el('span', statusText, `badge ${revTone}`));
    if (r.golden != null) head.append(el('small', `参考解 ${r.golden} 次工具调用`, 'muted'));
    row.append(head);
    if (r.why) row.append(el('p', r.why));
    if (r.error) row.append(el('p', r.error));

    if ((r.attempts || []).length) {
      const list = el('ol', undefined, 'attempts');
      r.attempts.forEach((a, i) => {
        const item = el('li', undefined, `attempt ${a.passed ? 'passed' : a.graded ? 'failed' : ''}`);
        const facts = [
          a.passed ? '通过' : a.graded ? '未通过' : '未评分',
          a.score != null && !a.passed ? `得分 ${Math.round(a.score * 100)}%` : '',
          a.tool_calls != null ? `${a.tool_calls} 次工具调用` : '',
          a.assistant_turns ? `${a.assistant_turns} 轮回复` : '',
          a.reasoning_chars != null ? `推理 ${a.reasoning_chars.toLocaleString('zh-CN')} 字符` : '',
          a.stop_reason === 'tool_budget' ? '用完了工具调用上限' : '',
        ].filter(Boolean);
        item.append(el('span', `尝试 ${i + 1}：${facts.join(' · ')}`));
        const link = el('button', '转写 ↗', 'text-button');
        link.onclick = async () => {
          showTab('files', false);
          await loadFiles('');
          await loadFiles(a.transcript);
        };
        item.append(link);
        list.append(item);
      });
      row.append(list);
    }

    const open = el('button', '查看证据 ↗', 'text-button');
    open.onclick = async () => {
      showTab('files', false);
      await loadFiles('');
      await loadFiles(`evidence/evaluations/${r.key}/report.json`);
    };
    row.append(open);
    box.append(row);
  }
  if (!node.revisions.length) {
    box.append(el('p', '还没有提交。', 'empty-note'));
  }
}

function showView(view) {
  state.view = view;
  document.querySelectorAll('.subtab').forEach(b => b.classList.toggle('active', b.dataset.view === view));
  loadSession();
}

function loadSession() {
  const node = state.tree && state.tree.nodes.find(n => n.id === state.node);
  const visible = state.tab === 'tasks' && node && node.session;
  $('actor-log').hidden = !(visible && state.view === 'timeline');
  $('thread-panel').hidden = !(visible && state.view === 'thread');
  if (!visible) return;
  if (state.view === 'timeline') loadTimeline();
  else loadThread();
}

async function loadTimeline() {
  if (timelineLoading || state.tab !== 'tasks' || state.view !== 'timeline' || !state.node) return;
  const run = state.selected;
  const id = state.node;
  const node = state.tree && state.tree.nodes.find(n => n.id === id);
  const actor = (node && node.session_actor) || id;
  timelineLoading = true;
  try {
    const data = await api(`/api/runs/${run}/actors/${encodeURIComponent(actor)}/timeline`);
    if (run === state.selected && id === state.node) {
      const box = $('actor-log');
      const bottom = box.scrollHeight - box.scrollTop - box.clientHeight < 45;
      box.textContent = data.text || '等待会话输出…';
      if (bottom) box.scrollTop = box.scrollHeight;
    }
  } catch (error) {
    if (id === state.node) $('actor-log').textContent = error.message;
  } finally {
    timelineLoading = false;
  }
}

const kinds = {
  brief: '开始',
  report: '评估报告',
  user: '总控的消息',
  nudge: '宿主提醒',
  reminder: '提交提醒',
  deadline: '兜底提醒',
  validation: '修正要求',
  done: '结束',
  resume: '服务中断后继续',
};

async function loadThread() {
  if (!state.selected || !state.node || state.tab !== 'tasks' || state.view !== 'thread' || threadLoading) return;
  const run = state.selected;
  const id = state.node;
  const node = state.tree && state.tree.nodes.find(n => n.id === id);
  const actor = (node && node.session_actor) || id;
  threadLoading = true;
  try {
    const data = await api(`/api/runs/${run}/actors/${encodeURIComponent(actor)}/thread`);
    if (run !== state.selected || id !== state.node) return;
    $('thread').replaceChildren();
    for (const message of data.messages.slice().reverse()) {
      const item = el('li', undefined, `thread-item ${message.kind}`);
      const delivered = message.phase === 'sent' || message.phase === 'sending';
      const head = el('div', undefined, 'thread-head');
      const phaseText = delivered ? '已送达' : message.phase === 'failed' ? '送达失败，将重试' : '等待送达';
      head.append(
        el('strong', kinds[message.kind] || message.kind),
        el('span', `#${message.seq} · ${new Date(message.ts * 1000).toLocaleString('zh-CN')}`),
        el('span', phaseText, `badge ${delivered ? 'completed' : ''}`),
      );
      item.append(head, el('pre', message.body, 'thread-body'));
      $('thread').append(item);
    }
    if (!data.messages.length) {
      $('thread').append(el('p', '还没有消息。', 'empty-note'));
    }
    const declared = data.declared;
    $('thread-status').textContent = declared
      ? (declared.status === 'done' ? '出题会话已放弃' : '出题会话受阻，等总控回复') + (declared.note ? `：${declared.note}` : '')
      : '';
  } catch (error) {
    if (run === state.selected) $('thread-status').textContent = error.message;
  } finally {
    threadLoading = false;
  }
}

setInterval(() => {
  if (state.view === 'timeline') loadTimeline();
  else loadThread();
}, 8000);

// Files: the run's training data first, then its directory with what each entry holds.

const OUTPUTS = [
  ['export/sft.jsonl', 'SFT 训练数据', '每行一段：messages、tools、meta'],
  ['export/trajectories.jsonl', '完整轨迹', '每行一条，含它的所有段'],
  ['export/rollouts.jsonl', 'solver 尝试', '导出的题的每次尝试：结束原因、调用数、得分、用时'],
  ['export/summary.json', '导出统计', '题数、轨迹数、各方向数量、被过滤的原因'],
  ['export/manifest.json', '导出清单', '版本、配置指纹和每个文件的哈希；没有它说明导出还没写完'],
  ['logs/usage.json', '模型用量', '各角色的调用数、失败数和 token 用量'],
];

const ENTRIES = {
  'run.json': '运行状态、派单和会话',
  'plan': '总控的规划：方向和份额、总目标、并发',
  'plan/directions.json': '方向和份额',
  'plan/target.json': '总目标',
  'plan/load.json': '并发设置',
  'references': '【参考】原题文本和总控的分析',
  'shared': '【参考】build 派单收集的材料和可复用组件',
  'shared/materials': '收集的材料和来源',
  'shared/components': '可复用组件',
  'work': '【参考】各方向的世界、笔记和派单工作区',
  'evidence': '【导出依据】写入后不再改：冻结的题目和环境、结论、测评证据、试次的模型调用、账本',
  'evidence/tasks': '每次提交冻结的题目快照',
  'evidence/environments': '冻结的自建线环境',
  'evidence/bases': '冻结的 Harbor 基础镜像上下文',
  'evidence/submissions': '每个修订的结论',
  'evidence/evaluations': '每个修订的测评证据、报告和 solver 转写',
  'evidence/model-calls': 'solver、模拟用户和评审的模型调用（轨迹从这里来）',
  'evidence/ledger.jsonl': '结论的哈希链账本',
  'export': '训练数据和它用到的题目、环境',
  'logs': '【日志】执行过程：监督进程日志、事件、消息、会话记录、作业日志、模型用量',
  'logs/supervisor.log': '监督进程的输出',
  'logs/events.jsonl': '推给总控的事件',
  'logs/threads': '发给出题会话的消息',
  'logs/sessions': '出题会话的 CLI 事件流',
  'logs/model-calls': '出题会话的模型调用',
  'logs/jobs': '测评进程和 Harbor 作业的日志',
  'logs/failed-trials': '重买前保留的失败试次',
  'logs/builds': '基础镜像的构建日志',
  'logs/checks': 'trajevo check 的输出',
  'logs/usage.json': '模型用量统计',
};

function renderOutputs(summary) {
  const box = $('outputs');
  if (!box) return;
  box.replaceChildren();
  for (const [path, title, what] of OUTPUTS) {
    const row = el('button', undefined, 'output-entry');
    row.append(el('strong', title), el('code', path), el('span', what, 'muted'));
    row.onclick = async () => {
      await loadFiles('export');
      await loadFiles(path);
    };
    box.append(row);
  }
}

async function loadFiles(path = '') {
  const id = state.selected;
  try {
    const data = await api(`/api/runs/${id}/files?${new URLSearchParams({ path })}`);
    if (state.selected !== id) return;
    if (data.entries) {
      state.directory = path;
      state.file = '';
      $('breadcrumbs').textContent = path || '运行目录';
      $('file-list').replaceChildren();
      if (path) {
        const parent = el('button', '↑ 上一级', 'file-entry');
        parent.onclick = () => loadFiles(path.split('/').slice(0, -1).join('/'));
        $('file-list').append(parent);
      }
      for (const item of data.entries) {
        const row = el('button', undefined, 'file-entry');
        const label = el('span', undefined, 'file-label');
        label.append(el('span', item.name));
        const note = ENTRIES[item.path];
        if (note) label.append(el('small', note, 'muted'));
        row.append(el('i', item.directory ? '▱' : '·'), label);
        row.onclick = () => loadFiles(item.path);
        $('file-list').append(row);
      }
      if (!data.entries.length) {
        $('file-list').append(el('p', '目录为空', 'empty-note'));
      }
    } else {
      state.file = path;
      $('file-name').textContent = path;
      $('file-content').textContent = data.content;
      $('copy-file').hidden = false;
      $('file-note').textContent = data.truncated ? '文件较大，预览前 512 KiB；完整内容在运行目录里。' : '';
    }
  } catch (error) {
    if (state.selected === id) {
      $('file-note').textContent = error.message;
      $('file-content').textContent = '';
    }
  }
}

// Console & polling

const PROBLEM = /error|exception|traceback|failed|could not|did not|refused|拒绝|失败/i;

async function loadConsole() {
  const id = state.selected;
  try {
    const data = await api(`/api/runs/${id}/console`);
    if (state.selected !== id) return;
    const box = $('console');
    const bottom = box.scrollHeight - box.scrollTop - box.clientHeight < 45;
    let text = data.text || '';
    if ($('only-problems').checked) {
      text = text.split('\n').filter(line => PROBLEM.test(line) || line.startsWith('--- start')).join('\n')
        || '这段时间没有出错或警告。';
    }
    box.textContent = text || '等待进程输出…';
    if (bottom) box.scrollTop = box.scrollHeight;
  } catch (error) {
    toast(error.message);
  }
}

async function refreshDetail() {
  if (!state.selected) return;
  const id = state.selected;
  const run = await api(`/api/runs/${id}`);
  if (state.selected !== id) return;
  renderDetail(run);
  if (state.tab === 'tasks') await loadTree();
}

async function poll() {
  if (state.polling) return;
  state.polling = true;
  try {
    const data = await api('/api/runs');
    state.runs = data.runs;
    $('cwd').textContent = data.cwd;
    $('cwd').title = data.cwd;
    renderRuns();
    if (state.selected) {
      await refreshDetail();
      if (state.tab === 'logs') await loadConsole();
    }
    $('connection-status').textContent = '已连接';
  } catch {
    $('connection-status').textContent = '连接中断';
  } finally {
    state.polling = false;
  }
}

// Event bindings & startup

$('search').oninput = renderRuns;
$('copy-out').onclick = () => copy(state.detail.out);
$('only-accepted').onchange = () => {
  if ($('only-accepted').checked) $('only-running').checked = false;
  state.treeSignature = '';
  renderTree();
};
$('only-running').onchange = () => {
  if ($('only-running').checked) $('only-accepted').checked = false;
  state.treeSignature = '';
  renderTree();
};
$('hide-cancelled').onchange = () => {
  state.treeSignature = '';
  renderTree();
};
document.querySelectorAll('.tab').forEach(button => {
  button.onclick = () => showTab(button.dataset.tab);
});
document.querySelectorAll('.subtab').forEach(button => {
  button.onclick = () => showView(button.dataset.view);
});
document.querySelectorAll('[data-file]').forEach(button => {
  button.onclick = async () => {
    showTab('files', false);
    await loadFiles('');
    await loadFiles(button.dataset.file);
  };
});
$('files-root').onclick = () => loadFiles('');
$('only-problems').onchange = loadConsole;
$('copy-file').onclick = () => copy(`${state.detail.out}/${state.file}`);

window.addEventListener('hashchange', () => {
  const id = location.hash.slice(1);
  if (id && id !== state.selected && state.runs.some(run => run.id === id)) {
    select(id).catch(error => toast(error.message));
  } else if (!id) {
    state.selected = null;
    state.detail = null;
    $('detail').hidden = true;
    $('empty').hidden = false;
    renderRuns();
  }
});

(async () => {
  try {
    await poll();
    const id = location.hash.slice(1);
    if (state.runs.some(r => r.id === id)) await select(id);
  } catch (error) {
    toast(error.message);
  }
  setInterval(poll, 5000);
})();
