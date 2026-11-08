const $ = id => document.getElementById(id);
const state = {runs: [], selected: null, detail: null, tab: 'overview', actor: null, file: '', directory: '', polling: false};
const labels = {new:'待启动',producing:'正在生产',completed:'已完成',incomplete:'未达目标',interrupted:'已中断',stopped:'已停止',budget_exhausted:'预算耗尽'};
let timelineUrl = null, timelineLoading = false;
const actorLog = el('pre', '', 'console'); actorLog.hidden=true; $('paseo').after(actorLog);
let toastTimer;
let actorRequest = 0;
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
function tone(run) {return run.active?'running':run.status==='completed'?'completed':['incomplete','interrupted','budget_exhausted','waiting_permission'].includes(run.status)?'failed':'';}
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
  timelineUrl=null; actorLog.hidden=true; $('thread-panel').hidden=true;
  actorRequest++; state.selected=id; state.actor=null; state.file=''; state.directory=''; $('paseo').removeAttribute('src'); $('paseo').hidden=true;
  $('file-list').replaceChildren();$('file-content').textContent='';$('file-name').textContent='选择文件预览';$('copy-file').hidden=true;
  location.hash=id; renderRuns(); await refreshDetail();if(state.tab==='files')await loadFiles('');if(state.tab==='logs')await loadConsole();
}
function showTab(name, load=true) {
  state.tab=name;
  document.querySelectorAll('.tab').forEach(node=>{node.classList.toggle('active',node.dataset.tab===name);node.setAttribute('aria-selected',String(node.dataset.tab===name));});
  document.querySelectorAll('.tab-panel').forEach(node=>node.hidden=node.id!==name);
  if(name==='files' && state.selected && load)loadFiles(state.file||state.directory);
  if(name==='logs' && state.selected)loadConsole();
  if(name==='authors')renderActors();
}
function renderDetail(run) {
  state.detail=run; $('empty').hidden=true; $('detail').hidden=false;
  $('run-name').textContent=run.name; $('run-badge').textContent=badge(run); $('run-badge').className=`badge ${tone(run)}`;
  $('copy-out').textContent=`${run.out}  ⧉`; $('run-prompt').textContent=run.prompt;
  const summary=run.summary||{}, n=summary.n_trajectories||0, target=run.target;
  $('stat-trajectories').replaceChildren(document.createTextNode(String(n)),el('small',` / ${target??'—'}`));
  $('progress').style.width=`${target?Math.min(100,n/target*100):0}%`; $('stat-sft').textContent=summary.sft_records||0;
  $('stat-submissions').textContent=run.submissions.length; $('stat-time').textContent=duration(run.elapsed_s);
  let stage=run.status==='completed'?4:run.submissions.length?2:run.actors.length?1:0;
  $('stage-text').textContent=badge(run); $('stages').replaceChildren();
  ['总控理解需求并规划方向','出题会话建环境、写题、自测','提交测评：查重、评审、参考解、求解','导出合格的求解轨迹'].forEach((text,index)=>{const row=el('li',undefined,index<stage?'done':index===stage?'current':''); row.append(el('span',index<stage?'✓':String(index+1).padStart(2,'0')),el('span',text));$('stages').append(row);});
  $('submissions').replaceChildren();
  for(const sub of run.submissions) {
    const row=el('div',undefined,'submission'); let status=sub.accepted?'已接受':sub.status==='unscored'?'服务异常未评分，重新提交即可继续':sub.status==='evaluating'?'测评中':sub.check&&!sub.check.passed?'原题查重未通过':sub.attempts.length?'验证未通过':'未通过评审或参考解';
    const detail=sub.check&&!sub.check.passed?(sub.check.reasons||[]).join('；'):sub.attempts.map((a,i)=>`求解 ${i+1}：${a.graded?(a.passed?'通过':`得分 ${a.score}`):'未评分'}${a.trajectory_problems?.length?' · '+a.trajectory_problems.join('；'):''}`).join(' / ')||'提交后将运行参考解、空操作和真实求解。';
    row.append(el('strong',sub.id),el('span',status,`badge ${sub.accepted?'completed':''}`),el('p',detail)); $('submissions').append(row);
  }
  if(!run.submissions.length)$('submissions').append(el('p','出题会话正在准备任务，提交后将在这里显示测评结果。','empty-note'));
  $('actor-count').textContent=run.actors.length;
  if(state.tab==='authors')renderActors();
}
async function refreshDetail() {if(!state.selected)return; const id=state.selected; const run=await api(`/api/runs/${id}`); if(state.selected===id)renderDetail(run);}
function safeLocalUrl(value) {const url=new URL(value); if(!['http:','https:'].includes(url.protocol)||!['127.0.0.1','localhost','[::1]'].includes(url.hostname))throw new Error('会话地址必须是本地地址。');return url;}
const STATUS_LABEL={running:'进行中',blocked:'等总控答复',evaluating:'等测评结果',accepted:'已通过',unfinished:'未完成',cancelled:'已取消'};
function renderActors() {
  if(!state.detail)return; $('actors').replaceChildren();
  for(const actor of state.detail.actors) {const label=actor.kind?`${actor.id} · ${actor.kind==='derive'?'派生自 '+actor.parent_task:'建环境出父题'} · ${STATUS_LABEL[actor.status]||actor.status||''}${actor.minutes_left!=null&&['running','blocked'].includes(actor.status)?' · 剩 '+actor.minutes_left+' 分钟':''}`:actor.id; const button=el('button',label,actor.id===state.actor?'active':'');button.onclick=()=>chooseActor(actor.id);$('actors').append(button);}
  if(!state.detail.actors.length){$('author-controls').hidden=true;$('author-hint').textContent='出题会话启动后，会显示在这里。';return;}
  if(!state.actor){const actor=state.detail.actors.find(a=>['running','blocked'].includes(a.status))||state.detail.actors[state.detail.actors.length-1];chooseActor(actor.id);}
}
async function chooseActor(id) {
  const actor=state.detail.actors.find(a=>a.id===id); if(!actor)return;
  const request=++actorRequest, run=state.selected; state.actor=id;
  timelineUrl=null; actorLog.hidden=true;
  $('paseo').hidden=true; $('paseo').removeAttribute('src'); $('paseo-link').removeAttribute('href');
  $('author-controls').hidden=false; $('author-hint').textContent='正在读取出题会话…'; renderActors();
  $('thread-panel').hidden=false; loadThread();
  try {
    const data=await api(`/api/runs/${run}/actors/${encodeURIComponent(id)}/connection`);
    if(request!==actorRequest || state.selected!==run)return;
    if(data.timeline) {
      timelineUrl=data.timeline; actorLog.hidden=false; $('paseo-link').hidden=true;
      $('author-hint').textContent=`出题会话 · 记录自动更新。工作区：${actor.workspace}`;
      await loadTimeline(); return;
    }
    if(data.released) {
      $('paseo-link').hidden=true;
      $('author-hint').textContent='运行已结束。消息记录仍可查看；在总控对话里继续运行会恢复这个会话。';
      return;
    }
    $('paseo-link').hidden=false;
    const url=safeLocalUrl(data.url);
    $('paseo-link').href=url.href; $('paseo').src=url.href; $('paseo').hidden=false;
    $('author-hint').textContent=`出题会话 · 工作区：${actor.workspace}`;
  }catch(error){if(request===actorRequest){$('author-hint').textContent=error.message;toast(error.message);}}
}
async function loadTimeline() {
  if(!timelineUrl || timelineLoading || state.tab!=='authors')return;
  const url=timelineUrl; timelineLoading=true;
  try {const data=await api(url); if(url===timelineUrl)actorLog.textContent=data.text||'等待会话输出…';}
  catch(error){if(url===timelineUrl)actorLog.textContent=error.message;}
  finally{timelineLoading=false;}
}
setInterval(loadTimeline,10000);
const kinds={brief:'开始',report:'评估报告',user:'你的消息',nudge:'宿主提醒',validation:'修正要求',done:'生产结束',resume:'服务中断后继续'};
let threadLoading=false;
async function loadThread() {
  if(!state.selected||!state.actor||state.tab!=='authors'||threadLoading)return;
  const run=state.selected, actor=state.actor; threadLoading=true;
  try {
    const data=await api(`/api/runs/${run}/actors/${encodeURIComponent(actor)}/thread`);
    if(run!==state.selected||actor!==state.actor)return;
    $('thread').replaceChildren();
    for(const message of data.messages.slice().reverse()) {
      const item=el('li',undefined,`thread-item ${message.kind}`);
      const delivered=message.phase==='sent'||message.phase==='sending';
      const head=el('div',undefined,'thread-head'); head.append(el('strong',kinds[message.kind]||message.kind),el('span',`#${message.seq} · 第 ${message.epoch} 段会话 · ${new Date(message.ts*1000).toLocaleString('zh-CN')}`),el('span',delivered?'已送达':message.phase==='failed'?'送达失败，将重试':'等待 agent 空闲',`badge ${delivered?'completed':''}`));
      const body=el('pre',message.body,'thread-body'); item.append(head,body); $('thread').append(item);
    }
    if(!data.messages.length)$('thread').append(el('p','还没有消息。','empty-note'));
    const declared=data.declared; $('thread-status').textContent=data.waiting_permission?'会话里有待确认的权限或问题，请在 Paseo 页面处理':declared?(declared.status==='done'?'出题会话已声明完成':'出题会话受阻，等总控回复')+(declared.note?`：${declared.note}`:''):'';
  }catch(error){if(run===state.selected)$('thread-status').textContent=error.message;}
  finally{threadLoading=false;}
}
setInterval(loadThread,5000);
async function loadFiles(path='') {
  const id=state.selected; try {
    const data=await api(`/api/runs/${id}/files?${new URLSearchParams({path})}`); if(state.selected!==id)return;
    if(data.entries) {
      state.directory=path; state.file=''; $('breadcrumbs').textContent=path||'输出目录'; $('file-list').replaceChildren();
      if(path){const parent=el('button','↑ 上一级','file-entry');parent.onclick=()=>loadFiles(path.split('/').slice(0,-1).join('/'));$('file-list').append(parent);}
      for(const item of data.entries){const row=el('button',undefined,'file-entry');row.append(el('i',item.directory?'▱':'·'),el('span',item.name));row.onclick=()=>loadFiles(item.path);$('file-list').append(row);}
      if(!data.entries.length)$('file-list').append(el('p','目录为空','empty-note'));
    } else {
      state.file=path; $('file-name').textContent=path; $('file-content').textContent=data.content;
      $('copy-file').hidden=false;$('file-note').textContent=data.truncated?'文件较大，预览前 512 KiB；完整内容保存在输出目录。':'';
    }
  }catch(error){if(state.selected===id){$('file-note').textContent=error.message;$('file-content').textContent='';}}
}
async function loadConsole(){const id=state.selected;try{const data=await api(`/api/runs/${id}/console`);if(state.selected!==id)return;const box=$('console'),bottom=box.scrollHeight-box.scrollTop-box.clientHeight<45;box.textContent=data.text||'等待进程输出…';if(bottom)box.scrollTop=box.scrollHeight;}catch(error){toast(error.message);}}
async function poll(){if(state.polling)return;state.polling=true;try{const data=await api('/api/runs');state.runs=data.runs;$('cwd').textContent=data.cwd;$('cwd').title=data.cwd;renderRuns();if(state.selected){await refreshDetail();if(state.tab==='logs')await loadConsole();} $('connection-status').textContent='已连接';}catch(error){$('connection-status').textContent='连接中断';}finally{state.polling=false;}}
$('search').oninput=renderRuns;$('copy-out').onclick=()=>copy(state.detail.out);
document.querySelectorAll('.tab').forEach(button=>button.onclick=()=>showTab(button.dataset.tab));
document.querySelectorAll('[data-file]').forEach(button=>button.onclick=async()=>{showTab('files',false);await loadFiles('');await loadFiles(button.dataset.file);});
$('files-root').onclick=()=>loadFiles('');$('copy-file').onclick=()=>copy(`${state.detail.out}/${state.file}`);
$('reconnect-author').onclick=()=>chooseActor(state.actor);
window.addEventListener('hashchange',()=>{const id=location.hash.slice(1);if(id&&id!==state.selected&&state.runs.some(run=>run.id===id))select(id).catch(error=>toast(error.message));else if(!id){state.selected=null;state.detail=null;$('detail').hidden=true;$('empty').hidden=false;$('paseo').removeAttribute('src');renderRuns();}});
(async()=>{try{await poll();const id=location.hash.slice(1);if(state.runs.some(r=>r.id===id))await select(id);}catch(error){toast(error.message);}setInterval(poll,2500);})();
