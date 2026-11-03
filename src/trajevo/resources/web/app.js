const $ = id => document.getElementById(id);
const state = {runs: [], selected: null, detail: null, tab: 'overview', actor: null, file: '', directory: '', config: '', polling: false};
const labels = {new:'准备启动',analyzing:'宿主分析中',prepared:'分析完成',producing:'正在生产',evaluating:'正在验证',completed:'已完成',incomplete:'未达目标',interrupted:'已中断',infrastructure_error:'运行服务异常，可恢复',stopped:'已停止',budget_exhausted:'预算耗尽',waiting_permission:'等待权限'};
let timelineUrl = null, timelineLoading = false;
const actorLog = el('pre', '', 'console'); actorLog.hidden=true; $('paseo').after(actorLog);
let toastTimer;
let actorRequest = 0;
function toast(message) { $('toast').textContent=message; $('toast').hidden=false; clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('toast').hidden=true,4500); }
async function api(path, body) {
  const response=await fetch(path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const text=await response.text(); let data;
  try { data=JSON.parse(text); } catch { data={error:text}; }
  if(!response.ok) throw new Error(data.error || `请求失败 (${response.status})`);
  return data;
}
function el(tag, text, className) {const node=document.createElement(tag); if(text!==undefined)node.textContent=text; if(className)node.className=className; return node;}
function badge(run) {return run.active && ['new','prepared','interrupted','stopped'].includes(run.status)?'运行中':run.returncode && run.status==='new'?'启动失败':labels[run.status]||run.status;}
function tone(run) {return run.active?'running':run.status==='completed'?'completed':['incomplete','interrupted','budget_exhausted','waiting_permission'].includes(run.status)||run.returncode?'failed':'';}
function duration(seconds) {if(!seconds)return '—'; const s=Math.floor(seconds); return s>=3600?`${Math.floor(s/3600)}h ${Math.floor(s%3600/60)}m`:`${Math.floor(s/60)}m ${s%60}s`;}
function currentUrl(suffix='') {return `/api/runs/${state.selected}${suffix}`;}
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
  $('resume').disabled=run.active; $('stop').disabled=run.status==='stopped'&&!run.active; $('fork').disabled=!run.scenes.length;
  $('resume').textContent=target===null?(run.status==='prepared'?'开始生产':'继续分析'):'继续运行';
  let stage=run.status==='completed'?4:run.submissions.length?2:run.actors.some(a=>a.id!=='analysis')?1:0;
  $('stage-text').textContent=badge(run); $('stages').replaceChildren();
  ['宿主分析输入，准备场景和素材','持久作者工作区创作与修订','Harbor 求解与内部验收','导出合格的真实求解轨迹'].forEach((text,index)=>{const row=el('li',undefined,index<stage?'done':index===stage?'current':''); row.append(el('span',index<stage?'✓':String(index+1).padStart(2,'0')),el('span',text));$('stages').append(row);});
  $('submissions').replaceChildren();
  for(const sub of run.submissions) {
    const row=el('div',undefined,'submission'); let status=sub.accepted?'已接受':sub.status==='infrastructure_error'?'运行服务异常，可恢复':sub.check&&!sub.check.passed?'来源检查未通过':sub.attempts.length?'验证未通过':'等待评估';
    const detail=sub.check&&!sub.check.passed?(sub.check.reasons||[]).join('；'):sub.attempts.map((a,i)=>`求解 ${i+1}：${a.graded?(a.passed?'通过':`得分 ${a.score}`):'未评分'}${a.trajectory_problems?.length?' · '+a.trajectory_problems.join('；'):''}`).join(' / ')||'提交后将运行参考解、空操作和真实求解。';
    row.append(el('strong',sub.id),el('span',status,`badge ${sub.accepted?'completed':''}`),el('p',detail)); $('submissions').append(row);
  }
  if(!run.submissions.length)$('submissions').append(el('p','作者正在准备任务，提交后将在这里显示检查和验证结果。','empty-note'));
  $('actor-count').textContent=run.actors.length;
  if(state.tab==='authors')renderActors();
}
async function refreshDetail() {if(!state.selected)return; const id=state.selected; const run=await api(`/api/runs/${id}`); if(state.selected===id)renderDetail(run);}
function safeLocalUrl(value) {const url=new URL(value); if(!['http:','https:'].includes(url.protocol)||!['127.0.0.1','localhost','[::1]'].includes(url.hostname))throw new Error('会话地址必须是本地地址。');return url;}
function renderActors() {
  if(!state.detail)return; $('actors').replaceChildren();
  for(const actor of state.detail.actors) {const button=el('button',actor.id==='analysis'?(actor.location==='host'?'输入分析 · 宿主':'输入分析'):actor.id,actor.id===state.actor?'active':'');button.onclick=()=>chooseActor(actor.id);$('actors').append(button);}
  if(!state.detail.actors.length){$('author-controls').hidden=true;$('author-hint').textContent='宿主分析或作者会话启动后，会显示在这里。';return;}
  if(!state.actor){const actor=state.detail.actors.find(a=>a.id!=='analysis'&&a.url)||state.detail.actors.find(a=>a.url);if(actor)chooseActor(actor.id);else{$('author-controls').hidden=true;$('author-hint').textContent='会话服务正在启动…';}}
}
async function chooseActor(id) {
  const actor=state.detail.actors.find(a=>a.id===id); if(!actor)return;
  const request=++actorRequest, run=state.selected; state.actor=id;
  timelineUrl=null; actorLog.hidden=true;
  $('paseo').hidden=true; $('paseo').removeAttribute('src'); $('paseo-link').removeAttribute('href');
  $('author-controls').hidden=false; $('author-hint').textContent='正在自动连接作者会话…'; renderActors();
  $('thread-panel').hidden=false; $('rewind').hidden=$('rewind-reset-label').hidden=id==='analysis'; loadThread();
  try {
    const data=await api(`/api/runs/${run}/actors/${encodeURIComponent(id)}/connection`);
    if(request!==actorRequest || state.selected!==run)return;
    if(data.timeline) {
      timelineUrl=data.timeline; actorLog.hidden=false; $('paseo-link').hidden=true;
      $('author-hint').textContent=`宿主分析 · 会话记录自动更新。工作区：${actor.workspace}`;
      await loadTimeline(); return;
    }
    if(data.released) {
      $('paseo-link').hidden=true;
      $('author-hint').textContent=state.detail.active?'作者容器正在启动…':'运行已结束，容器已清理。消息记录仍可查看，继续运行会恢复这个会话。';
      return;
    }
    $('paseo-link').hidden=false;
    const url=safeLocalUrl(data.url);
    $('paseo-link').href=url.href; $('paseo').src=url.href; $('paseo').hidden=false;
    $('author-hint').textContent=`${actor.location==='host'?'宿主分析':'持久作者容器'} · 已自动配置连接。工作区：${actor.workspace}`;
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
const kinds={brief:'开始',report:'评估报告',user:'你的消息',nudge:'宿主提醒',validation:'修正要求',done:'生产结束'};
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
    const declared=data.declared; $('thread-status').textContent=data.waiting_permission?'会话里有待确认的权限或问题，请在 Paseo 页面处理':declared?(declared.status==='done'?'作者已声明完成':'作者已声明受阻')+(declared.note?`：${declared.note}`:''):'';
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
async function poll(){if(state.polling)return;state.polling=true;try{state.runs=await api('/api/runs');renderRuns();if(state.selected){await refreshDetail();if(state.tab==='logs')await loadConsole();} $('connection-status').textContent='已连接';}catch(error){$('connection-status').textContent='连接中断';}finally{state.polling=false;}}
function showError(id,error){$(id).textContent=error.message;$(id).hidden=false;}
function newRun(){ $('out').value=`runs/production-${new Date().toISOString().replace(/[-:]/g,'').replace('T','-').slice(0,15)}`;$('create-error').hidden=true;$('create-dialog').showModal();$('prompt').focus(); }
async function configPreview(){try{const data=await api('/api/settings?'+new URLSearchParams({config:$('config').value}));$('config-preview').textContent=data.config_error||`求解：${data.model} · ${data.solver}`;}catch(error){$('config-preview').textContent=error.message;}}
$('new-run').onclick=newRun;$('empty-create').onclick=newRun;$('close-create').onclick=()=>$('create-dialog').close();
$('search').oninput=renderRuns;$('config').onchange=configPreview;$('copy-out').onclick=()=>copy(state.detail.out);
document.querySelectorAll('.tab').forEach(button=>button.onclick=()=>showTab(button.dataset.tab));
document.querySelectorAll('[data-file]').forEach(button=>button.onclick=async()=>{showTab('files',false);await loadFiles('');await loadFiles(button.dataset.file);});
$('files-root').onclick=()=>loadFiles('');$('copy-file').onclick=()=>copy(`${state.detail.out}/${state.file}`);
$('reconnect-author').onclick=()=>chooseActor(state.actor);
$('create-form').onsubmit=async event=>{event.preventDefault();$('start-production').disabled=true;$('create-error').hidden=true;try{
  const run=await api('/api/runs',{prompt:$('prompt').value,target:Number($('target').value),out:$('out').value,config:$('config').value});
  $('create-dialog').close();await select(run.id);await poll();toast('生产已启动');
}catch(error){showError('create-error',error);}finally{$('start-production').disabled=false;}};
$('attach').onclick=()=>{$('attach-error').hidden=true;$('attach-dialog').showModal();};$('close-attach').onclick=()=>$('attach-dialog').close();
$('attach-form').onsubmit=async event=>{event.preventDefault();try{const run=await api('/api/attach',{out:$('attach-out').value});$('attach-dialog').close();await select(run.id);await poll();}catch(error){showError('attach-error',error);}};
$('resume').onclick=()=>{$('resume-config').value=state.detail.config_path;$('resume-target').value=state.detail.target||1;const needsTarget=state.detail.target===null&&state.detail.status==='prepared';$('resume-target').disabled=!needsTarget;$('resume-target').parentElement.hidden=state.detail.target===null&&!needsTarget;$('resume-error').hidden=true;$('resume-dialog').showModal();};
$('close-resume').onclick=()=>$('resume-dialog').close();
$('resume-form').onsubmit=async event=>{event.preventDefault();const button=event.submitter;button.disabled=true;try{await api(currentUrl('/resume'),{config:$('resume-config').value,target:Number($('resume-target').value)});$('resume-dialog').close();await poll();toast('已继续运行');}catch(error){showError('resume-error',error);}finally{button.disabled=false;}};
$('stop').onclick=async()=>{try{await api(currentUrl('/stop'),{});toast('已请求停止；正在执行的验证会先完成收尾。');await poll();}catch(error){toast(error.message);}};
$('message-form').onsubmit=async event=>{event.preventDefault();const text=$('message-text').value.trim();if(!text||!state.actor)return;$('send-message').disabled=true;
  try{await api(currentUrl(`/actors/${encodeURIComponent(state.actor)}/thread`),{text});$('message-text').value='';toast(state.detail.active?'已加入队列，agent 空闲时送达':'已加入队列，下次继续运行时送达');await loadThread();}
  catch(error){toast(error.message);}finally{$('send-message').disabled=false;}};
$('rewind').onclick=async()=>{const scene=state.actor;if(!scene||scene==='analysis')return;const reset=$('rewind-reset').checked;
  if(!confirm(`重开场景 ${scene}？当前会话会结束，新会话从笔记继续${reset?'，工作区会归档后重新交接材料':''}。已有提交和评估证据保留。`))return;
  try{await api(currentUrl('/rewind'),{scene,reset_workspace:reset});$('rewind-reset').checked=false;toast(`已重开 ${scene}`);await poll();}catch(error){toast(error.message);}};
$('fork').onclick=()=>{$('fork-out').value=`${state.detail.out.replace(/[\\/]+$/,'')}-fork-${new Date().toISOString().replace(/[-:]/g,'').replace('T','-').slice(0,15)}`;$('fork-target').value=state.detail.target||1;$('fork-config').value=state.detail.config_path;$('fork-error').hidden=true;$('fork-dialog').showModal();};
$('close-fork').onclick=()=>$('fork-dialog').close();
$('fork-form').onsubmit=async event=>{event.preventDefault();const button=event.submitter;button.disabled=true;try{
  const run=await api(currentUrl('/fork'),{out:$('fork-out').value,target:Number($('fork-target').value),config:$('fork-config').value});
  $('fork-dialog').close();await poll();await select(run.id);toast('已复用分析开始新运行');
}catch(error){showError('fork-error',error);}finally{button.disabled=false;}};
window.addEventListener('hashchange',()=>{const id=location.hash.slice(1);if(id&&id!==state.selected&&state.runs.some(run=>run.id===id))select(id).catch(error=>toast(error.message));else if(!id){state.selected=null;state.detail=null;$('detail').hidden=true;$('empty').hidden=false;$('paseo').removeAttribute('src');renderRuns();}});
(async()=>{try{const settings=await api('/api/settings');state.config=settings.config;$('config').value=settings.config;$('cwd').textContent=settings.cwd;$('cwd').title=settings.cwd;await configPreview();await poll();const id=location.hash.slice(1);if(state.runs.some(r=>r.id===id))await select(id);}catch(error){toast(error.message);}setInterval(poll,2500);})();
