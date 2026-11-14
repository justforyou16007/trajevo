const $ = id => document.getElementById(id);
const state = {runs: [], selected: null, detail: null, tab: 'overview', node: null, view: 'timeline', file: '', directory: '', polling: false,
  closed: new Set(), treeSignature: ''};
const labels = {new:'待启动',producing:'正在生产',completed:'已完成',incomplete:'未达目标',interrupted:'已中断',stopped:'已停止',budget_exhausted:'预算耗尽'};
const STATUS = {running:'进行中',new:'启动中',blocked:'等总控答复',evaluating:'等测评结果',accepted:'已通过',unfinished:'未通过',cancelled:'已取消'};
const KIND = {build:'父题',derive:'派生',adopt:'种子',desk:'总控'};
const REVISION = {accepted:'通过',rejected:'被拒',unscored:'未评分',evaluating:'测评中'};
let toastTimer, timelineLoading = false, threadLoading = false;

function toast(message) { $('toast').textContent=message; $('toast').hidden=false; clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('toast').hidden=true,4500); }
async function api(path) {
  const response=await fetch(path);
  const text=await response.text(); let data;
  try { data=JSON.parse(text); } catch { data={error:text}; }
  if(!response.ok) throw new Error(data.error || `请求失败 (${response.status})`);
  return data;
}
function el(tag, text, className) {const node=document.createElement(tag); if(text!==undefined)node.textContent=text; if(className)node.className=className; return node;}
function badge(run) {return run.active && ['new','interrupted','stopped','incomplete'].includes(run.status)?'运行中':labels[run.status]||run.status;}
function tone(run) {return run.active?'running':run.status==='completed'?'completed':['incomplete','interrupted','budget_exhausted'].includes(run.status)?'failed':'';}
function duration(seconds) {if(!seconds)return '—'; const s=Math.floor(seconds); return s>=3600?`${Math.floor(s/3600)}h ${Math.floor(s%3600/60)}m`:`${Math.floor(s/60)}m ${s%60}s`;}
async function copy(text) {try {await navigator.clipboard.writeText(text); toast('已复制');}catch {toast('复制失败，请手动选择文本。');}}

function renderRuns() {
  const query=$('search').value.toLowerCase(); $('runs').replaceChildren();
  for(const run of state.runs.filter(r=>`${r.name} ${r.prompt}`.toLowerCase().includes(query))) {
    const item=el('button',undefined,`run-item${run.id===state.selected?' selected':''}`); item.type='button';
    item.append(el('strong',run.name)); const small=el('small'); small.append(el('span','', 'live-dot'),el('span',badge(run)),el('span',new Date(run.created_at*1000).toLocaleDateString('zh-CN',{month:'2-digit',day:'2-digit'}),'date')); item.append(small);
    item.onclick=()=>select(run.id); $('runs').append(item);
  }
  if(!state.runs.length)$('runs').append(el('p','还没有生产记录','empty-note'));
}
async function select(id) {
  state.selected=id; state.node=null; state.file=''; state.directory=''; state.treeSignature=''; state.closed=new Set();
  showNode(null);
  $('file-list').replaceChildren();$('file-content').textContent='';$('file-name').textContent='选择文件预览';$('copy-file').hidden=true;
  location.hash=id; renderRuns(); await refreshDetail();if(state.tab==='files')await loadFiles('');if(state.tab==='logs')await loadConsole();
}
function showTab(name, load=true) {
  state.tab=name;
  document.querySelectorAll('.tab').forEach(node=>{node.classList.toggle('active',node.dataset.tab===name);node.setAttribute('aria-selected',String(node.dataset.tab===name));});
  document.querySelectorAll('.tab-panel').forEach(node=>node.hidden=node.id!==name);
  if(name==='files' && state.selected && load)loadFiles(state.file||state.directory);
  if(name==='logs' && state.selected)loadConsole();
  if(name==='tasks'){renderTree();loadSession();}
}

// Overview: the run in numbers, each direction's progress and the latest run report.
function renderDetail(run) {
  state.detail=run; $('empty').hidden=true; $('detail').hidden=false;
  $('run-name').textContent=run.name; $('run-badge').textContent=badge(run); $('run-badge').className=`badge ${tone(run)}`;
  $('copy-out').textContent=`${run.out}  ⧉`; $('run-prompt').textContent=run.prompt;
  const summary=run.summary||{}, accepted=run.directions.reduce((sum,d)=>sum+d.accepted,0), target=run.target;
  $('stat-tasks').replaceChildren(document.createTextNode(String(accepted)),el('small',` / ${target??'—'}`));
  $('progress').style.width=`${target?Math.min(100,accepted/target*100):0}%`;
  const exported=summary.n_trajectories||0, waiting=Math.max(0,accepted-exported);
  $('stat-export').textContent=`已导出 ${exported} 条轨迹 · ${summary.sft_records||0} 条 SFT`+(waiting?`（${waiting} 道等下次导出）`:'');
  const live=run.nodes.filter(n=>['new','running','blocked','evaluating'].includes(n.status)).length;
  $('stat-live').textContent=live; $('stat-load').textContent=run.load?`负载 ${run.load.producers} 个会话 · ${run.load.trials} 个试次`:'负载 —';
  $('stat-time').textContent=duration(run.elapsed_s);
  $('stat-started').textContent=run.created_at?`开始于 ${new Date(run.created_at*1000).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'})}`:'　';
  const average=run.elapsed_s&&accepted?accepted/(run.elapsed_s/3600):0, pace=run.pace||{};
  if(run.active&&pace.recent!==undefined){
    $('pace-title').textContent=`近 ${pace.window_h} 小时的速度`;
    $('stat-pace').replaceChildren(document.createTextNode(String(pace.per_hour)),el('small',' 道/时'));
    $('stat-rate').textContent=`全程平均 ${average.toFixed(1)} 道/时`;
    $('stat-eta').textContent=pace.left?(pace.eta_s?`照这个速度，剩下 ${pace.left} 道还需约 ${duration(pace.eta_s)}`:`剩 ${pace.left} 道，近 ${pace.window_h} 小时没有通过的题`):'已达到目标';
  } else {
    $('pace-title').textContent='全程平均速度';
    $('stat-pace').replaceChildren(document.createTextNode(average?average.toFixed(1):'—'),el('small',average?' 道/时':''));
    $('stat-rate').textContent='　'; $('stat-eta').textContent='　';
  }
  renderOutputs(summary);
  renderDirections(run);
  $('report').textContent=run.report?run.report.text:'生产中每隔一段时间推给总控一份运行概况，最新一份会显示在这里。';
  $('report-time').textContent=run.report?new Date(run.report.ts*1000).toLocaleString('zh-CN'):'';
  $('task-count').textContent=run.nodes.filter(n=>n.accepted).length;
  if(state.tab==='tasks')renderTree();
}
function renderDirections(run) {
  const box=$('directions'); box.replaceChildren();
  for(const d of run.directions) {
    const row=el('div',undefined,'direction'); const head=el('div',undefined,'direction-head');
    head.append(el('strong',d.id),el('span',`${d.accepted} / ${d.count}`,'direction-count'),el('small',`上限 ${d.cap}`));
    const bar=el('div',undefined,'progress'); const fill=el('i'); fill.style.width=`${d.count?Math.min(100,d.accepted/d.count*100):0}%`; bar.append(fill);
    const live=Object.entries(d.live).filter(([,n])=>n).map(([kind,n])=>`${KIND[kind]} ${n}`).join(' · ')||'无';
    const facts=el('p',`父题 ${d.parents} · 在跑 ${live} · 被拒 ${d.rejected}`,'muted');
    row.append(head,bar,facts);
    if(d.saturated)row.append(el('p',`饱和：${d.saturated}`,'warn'));
    if(d.paused)row.append(el('p',`暂停：${d.paused}`,'warn'));
    row.onclick=()=>{state.closed.delete(d.id);showTab('tasks');document.getElementById(`dir-${d.id}`)?.scrollIntoView({block:'start'});};
    box.append(row);
  }
  if(!run.directions.length)box.append(el('p','总控还没有规划方向。','empty-note'));
}

// Tasks: each direction's assignments as a tree, a derived task under the one it derives from.
function icon(node) {
  if(node.accepted)return '✓';
  return {running:'⟳',new:'⟳',evaluating:'…',blocked:'⏸',unfinished:'✗',cancelled:'—'}[node.status]||'·';
}
function renderTree() {
  const run=state.detail; if(!run)return;
  const only=$('only-accepted').checked;
  const signature=JSON.stringify([only,[...state.closed],state.node,run.nodes.map(n=>[n.id,n.status,n.accepted,n.task,n.minutes_left])]);
  if(signature===state.treeSignature)return; state.treeSignature=signature;
  const children={}; const byId=Object.fromEntries(run.nodes.map(n=>[n.id,n]));
  for(const n of run.nodes){const parent=n.parent&&byId[n.parent]?n.parent:'';(children[parent]||=[]).push(n);}
  const keep=n=>!only||n.accepted||(children[n.id]||[]).some(keep);
  const tree=$('tree'); tree.replaceChildren();
  const directions=[...run.directions.map(d=>d.id),...new Set(run.nodes.map(n=>n.direction).filter(id=>!run.directions.some(d=>d.id===id)))];
  for(const id of directions) {
    const roots=(children['']||[]).filter(n=>n.direction===id&&keep(n)); const d=run.directions.find(x=>x.id===id);
    const group=el('details',undefined,'tree-group'); group.id=`dir-${id}`; group.open=!state.closed.has(id);
    group.ontoggle=()=>{group.open?state.closed.delete(id):state.closed.add(id);};
    const summary=el('summary'); summary.append(el('strong',id),el('span',d?`${d.accepted}/${d.count}`:'','muted')); group.append(summary);
    const list=el('ul','', 'tree-list'); for(const n of roots)list.append(branch(n,children,keep)); group.append(list);
    if(!roots.length)group.append(el('p',only?'还没有通过的题。':'还没有派单。','empty-note'));
    tree.append(group);
  }
}
function branch(node, children, keep) {
  const item=el('li'); const row=el('button',undefined,`tree-node${node.id===state.node?' active':''}${node.accepted?' ok':''}`); row.type='button';
  const name=node.task||(node.kind==='build'?'建环境、出父题中…':node.kind==='derive'?`从 ${node.parent_task} 派生中…`:node.kind==='adopt'?`接入种子 ${node.seed}`:'—');
  const counted=node.revisions.find(r=>r.counted)||node.revisions[node.revisions.length-1];
  row.append(el('span',icon(node),'tree-icon'),el('span',KIND[node.kind]||node.kind,`kind ${node.kind}`),el('span',name,'tree-name'));
  const meta=[node.id.replace(`${node.direction}-`,''), node.revisions.length?`${node.revisions.length} 版`:'', counted&&counted.tool_calls!=null?`${counted.tool_calls} 次调用`:'', node.minutes_left!=null?`剩 ${node.minutes_left} 分`:''].filter(Boolean).join(' · ');
  row.append(el('small',meta,'tree-meta')); row.onclick=()=>chooseNode(node.id); item.append(row);
  const kids=(children[node.id]||[]).filter(keep);
  if(kids.length){const list=el('ul','', 'tree-list');for(const k of kids)list.append(branch(k,children,keep));item.append(list);}
  return item;
}
function chooseNode(id) {state.node=id; state.treeSignature=''; renderTree(); showNode(state.detail.nodes.find(n=>n.id===id)); loadSession();}
function showNode(node) {
  $('task-hint').hidden=!!node; $('task-panel').hidden=!node; $('session-tabs').hidden=!(node&&node.session);
  $('actor-log').hidden=true; $('thread-panel').hidden=true;
  if(!node)return;
  $('task-title').textContent=node.task||node.id; $('task-kind').textContent=`${KIND[node.kind]||node.kind} · ${node.accepted?'已通过':STATUS[node.status]||node.status||''}`;
  $('task-kind').className=`badge ${node.accepted?'completed':node.status==='unfinished'?'failed':['running','new','evaluating'].includes(node.status)?'running':''}`;
  const meta=[`派单 ${node.id}`, node.parent_task?`父题 ${node.parent_task}`:'', node.seed?`种子 ${node.seed}`:'', node.minutes_left!=null?`剩 ${node.minutes_left} 分钟兜底时间`:'', node.note?`结束原因：${node.note}`:'', node.workspace?`工作区 ${node.workspace}`:''].filter(Boolean);
  $('task-meta').textContent=meta.join(' · ');
  const box=$('revisions'); box.replaceChildren();
  for(const r of node.revisions.slice().reverse()) {
    const row=el('div',undefined,'revision'); const head=el('div',undefined,'revision-head');
    head.append(el('code',r.key),el('span',(REVISION[r.status]||r.status)+(r.counted?' · 计入':'')+(r.seed?' · 种子':'')+(r.student_pass_rate!=null?` · student ${Math.round(r.student_pass_rate*100)}%`:''),`badge ${r.status==='accepted'?'completed':r.status==='rejected'?'failed':''}`));
    if(r.tool_calls!=null)head.append(el('small',`solver ${r.tool_calls} 次工具调用`,'muted'));
    row.append(head); if(r.why)row.append(el('p',r.why)); if(r.error)row.append(el('p',r.error));
    const open=el('button','查看证据 ↗','text-button'); open.onclick=async()=>{showTab('files',false);await loadFiles('');await loadFiles(`evidence/evaluations/${r.key}/report.json`);}; row.append(open);
    box.append(row);
  }
  if(!node.revisions.length)box.append(el('p','还没有提交。','empty-note'));
}
function showView(view) {
  state.view=view; document.querySelectorAll('.subtab').forEach(b=>b.classList.toggle('active',b.dataset.view===view)); loadSession();
}
function loadSession() {
  const node=state.detail&&state.detail.nodes.find(n=>n.id===state.node);
  const visible=state.tab==='tasks'&&node&&node.session;
  $('actor-log').hidden=!(visible&&state.view==='timeline'); $('thread-panel').hidden=!(visible&&state.view==='thread');
  if(!visible)return; state.view==='timeline'?loadTimeline():loadThread();
}
async function loadTimeline() {
  if(timelineLoading||state.tab!=='tasks'||state.view!=='timeline'||!state.node)return;
  const run=state.selected, id=state.node; timelineLoading=true;
  try {const data=await api(`/api/runs/${run}/actors/${encodeURIComponent(id)}/timeline`); if(run===state.selected&&id===state.node){const box=$('actor-log'),bottom=box.scrollHeight-box.scrollTop-box.clientHeight<45;box.textContent=data.text||'等待会话输出…';if(bottom)box.scrollTop=box.scrollHeight;}}
  catch(error){if(id===state.node)$('actor-log').textContent=error.message;}
  finally{timelineLoading=false;}
}
const kinds={brief:'开始',report:'评估报告',user:'总控的消息',nudge:'宿主提醒',reminder:'提交提醒',deadline:'兜底提醒',validation:'修正要求',done:'结束',resume:'服务中断后继续'};
async function loadThread() {
  if(!state.selected||!state.node||state.tab!=='tasks'||state.view!=='thread'||threadLoading)return;
  const run=state.selected, actor=state.node; threadLoading=true;
  try {
    const data=await api(`/api/runs/${run}/actors/${encodeURIComponent(actor)}/thread`);
    if(run!==state.selected||actor!==state.node)return;
    $('thread').replaceChildren();
    for(const message of data.messages.slice().reverse()) {
      const item=el('li',undefined,`thread-item ${message.kind}`);
      const delivered=message.phase==='sent'||message.phase==='sending';
      const head=el('div',undefined,'thread-head'); head.append(el('strong',kinds[message.kind]||message.kind),el('span',`#${message.seq} · ${new Date(message.ts*1000).toLocaleString('zh-CN')}`),el('span',delivered?'已送达':message.phase==='failed'?'送达失败，将重试':'等待送达',`badge ${delivered?'completed':''}`));
      item.append(head,el('pre',message.body,'thread-body')); $('thread').append(item);
    }
    if(!data.messages.length)$('thread').append(el('p','还没有消息。','empty-note'));
    const declared=data.declared; $('thread-status').textContent=declared?(declared.status==='done'?'出题会话已放弃':'出题会话受阻，等总控回复')+(declared.note?`：${declared.note}`:''):'';
  }catch(error){if(run===state.selected)$('thread-status').textContent=error.message;}
  finally{threadLoading=false;}
}
setInterval(()=>{if(state.view==='timeline')loadTimeline();else loadThread();},8000);

// Files: the run's training data first, then its directory with what each entry holds.
const OUTPUTS=[['export/sft.jsonl','SFT 训练数据','每行一段：messages、tools、meta'],['export/trajectories.jsonl','完整轨迹','每行一条，含它的所有段'],
  ['export/rollouts.jsonl','solver 尝试','导出的题的每次尝试：结束原因、调用数、得分、用时'],['export/summary.json','导出统计','题数、轨迹数、各方向数量、被过滤的原因'],
  ['export/manifest.json','导出清单','版本、配置指纹和每个文件的哈希；没有它说明导出还没写完'],['logs/usage.json','模型用量','各角色的调用数、失败数和 token 用量']];
const ENTRIES={'run.json':'运行状态、派单和会话',
  'plan':'总控的规划：方向和份额、总目标、并发','plan/directions.json':'方向和份额','plan/target.json':'总目标','plan/load.json':'并发设置',
  'references':'【参考】原题文本和总控的分析','shared':'【参考】build 派单收集的材料和可复用组件','shared/materials':'收集的材料和来源','shared/components':'可复用组件',
  'work':'【参考】各方向的世界、笔记和派单工作区',
  'evidence':'【导出依据】写入后不再改：冻结的题目和环境、结论、测评证据、试次的模型调用、账本',
  'evidence/tasks':'每次提交冻结的题目快照','evidence/environments':'冻结的自建线环境','evidence/bases':'冻结的 Harbor 基础镜像上下文',
  'evidence/submissions':'每个修订的结论','evidence/evaluations':'每个修订的测评证据、报告和 solver 转写',
  'evidence/model-calls':'solver、student、模拟用户和评审的模型调用（轨迹从这里来）','evidence/ledger.jsonl':'结论的哈希链账本',
  'export':'训练数据和它用到的题目、环境',
  'logs':'【日志】执行过程：监督进程日志、事件、消息、会话记录、作业日志、模型用量',
  'logs/supervisor.log':'监督进程的输出','logs/events.jsonl':'推给总控的事件','logs/threads':'发给出题会话的消息',
  'logs/sessions':'出题会话的 CLI 事件流','logs/model-calls':'出题会话的模型调用','logs/jobs':'测评进程和 Harbor 作业的日志',
  'logs/failed-trials':'重买前保留的失败试次','logs/builds':'基础镜像的构建日志','logs/checks':'trajevo check 的输出','logs/usage.json':'模型用量统计'};
function renderOutputs(summary){
  const box=$('outputs'); if(!box)return; box.replaceChildren();
  for(const [path,title,what] of OUTPUTS){const row=el('button',undefined,'output-entry');row.append(el('strong',title),el('code',path),el('span',what,'muted'));row.onclick=async()=>{await loadFiles('export');await loadFiles(path);};box.append(row);}
}
async function loadFiles(path='') {
  const id=state.selected; try {
    const data=await api(`/api/runs/${id}/files?${new URLSearchParams({path})}`); if(state.selected!==id)return;
    if(data.entries) {
      state.directory=path; state.file=''; $('breadcrumbs').textContent=path||'运行目录'; $('file-list').replaceChildren();
      if(path){const parent=el('button','↑ 上一级','file-entry');parent.onclick=()=>loadFiles(path.split('/').slice(0,-1).join('/'));$('file-list').append(parent);}
      for(const item of data.entries){const row=el('button',undefined,'file-entry');const label=el('span',undefined,'file-label');label.append(el('span',item.name));const note=ENTRIES[item.path];if(note)label.append(el('small',note,'muted'));row.append(el('i',item.directory?'▱':'·'),label);row.onclick=()=>loadFiles(item.path);$('file-list').append(row);}
      if(!data.entries.length)$('file-list').append(el('p','目录为空','empty-note'));
    } else {
      state.file=path; $('file-name').textContent=path; $('file-content').textContent=data.content;
      $('copy-file').hidden=false;$('file-note').textContent=data.truncated?'文件较大，预览前 512 KiB；完整内容在运行目录里。':'';
    }
  }catch(error){if(state.selected===id){$('file-note').textContent=error.message;$('file-content').textContent='';}}
}
const PROBLEM=/error|exception|traceback|failed|could not|did not|refused|拒绝|失败/i;
async function loadConsole(){const id=state.selected;try{const data=await api(`/api/runs/${id}/console`);if(state.selected!==id)return;const box=$('console'),bottom=box.scrollHeight-box.scrollTop-box.clientHeight<45;
  let text=data.text||''; if($('only-problems').checked)text=text.split('\n').filter(line=>PROBLEM.test(line)||line.startsWith('--- start')).join('\n')||'这段时间没有出错或警告。';
  box.textContent=text||'等待进程输出…';if(bottom)box.scrollTop=box.scrollHeight;}catch(error){toast(error.message);}}
async function refreshDetail() {
  if(!state.selected)return; const id=state.selected; const run=await api(`/api/runs/${id}`); if(state.selected!==id)return;
  renderDetail(run); const node=state.node&&run.nodes.find(n=>n.id===state.node); if(node&&state.tab==='tasks'){showNode(node);loadSession();}
}
async function poll(){if(state.polling)return;state.polling=true;try{const data=await api('/api/runs');state.runs=data.runs;$('cwd').textContent=data.cwd;$('cwd').title=data.cwd;renderRuns();if(state.selected){await refreshDetail();if(state.tab==='logs')await loadConsole();} $('connection-status').textContent='已连接';}catch(error){$('connection-status').textContent='连接中断';}finally{state.polling=false;}}
$('search').oninput=renderRuns;$('copy-out').onclick=()=>copy(state.detail.out);
$('only-accepted').onchange=()=>{state.treeSignature='';renderTree();};
document.querySelectorAll('.tab').forEach(button=>button.onclick=()=>showTab(button.dataset.tab));
document.querySelectorAll('.subtab').forEach(button=>button.onclick=()=>showView(button.dataset.view));
document.querySelectorAll('[data-file]').forEach(button=>button.onclick=async()=>{showTab('files',false);await loadFiles('');await loadFiles(button.dataset.file);});
$('files-root').onclick=()=>loadFiles('');$('only-problems').onchange=loadConsole;$('copy-file').onclick=()=>copy(`${state.detail.out}/${state.file}`);
window.addEventListener('hashchange',()=>{const id=location.hash.slice(1);if(id&&id!==state.selected&&state.runs.some(run=>run.id===id))select(id).catch(error=>toast(error.message));else if(!id){state.selected=null;state.detail=null;$('detail').hidden=true;$('empty').hidden=false;renderRuns();}});
(async()=>{try{await poll();const id=location.hash.slice(1);if(state.runs.some(r=>r.id===id))await select(id);}catch(error){toast(error.message);}setInterval(poll,5000);})();
