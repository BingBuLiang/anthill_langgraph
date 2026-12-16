const $=id=>document.getElementById(id), D=JSON.parse($('data').textContent), E=D.events
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const short=s=>s.length>22?s.slice(0,15)+'…'+s.slice(-4):s
const badge=a=>'<span class="tag '+esc(a)+'">'+esc(a)+'</span>'
const jump=i=>'<button class="jump" data-step="'+i+'">#'+i+'</button>'
const empty=s=>'<p class="muted">'+s+'</p>'
const pretty=x=>x===undefined?'未记录':typeof x==='string'?x:JSON.stringify(x,null,2)
const fold=(title,x,open=false)=>`<details${open?' open':''}><summary>${esc(title)}</summary><div class="row"><input type="search" placeholder="搜索文本"><small></small><button data-copy>复制</button></div><pre><span>${esc(pretty(x)).replaceAll('\r','&#13;')}</span></pre></details>`
const keyButton=(c,title=label(c))=>`<button class="${c.step===n?c.op:''}" data-key="${esc(c.key)}">${esc(title)}</button>`
const refButton=k=>state.has(k)?keyButton(state.get(k)):esc(short(k))
const group=g=>[...state.values()].filter(c=>c.group===g&&(c.op!=='remove'||c.step===n))
const historyOf=k=>changes.filter(c=>c.key===k)
const names={node:'节点',edge:'边',obs:'观测',claim:'命题',hyp:'假设',eval:'评价',rel:'论证关系',span:'证据片段'}
const tabs=['观测回显','Evidence Pool','topology pool','E-C-H graph','agent 通信','RCA']
let n,cur,past,state,evidence,changes,selected=0,timer,filtered
const title=e=>D.runtime?(e.read?.join(' · ')||e.tool?.name||e.message?.[0]||e.raw.name||e.kind):e.raw.payload.action_kind&&e.kind==='verification_action_result'?e.raw.payload.action_kind+' · '+e.result:e.read?.join(' · ')||e.tool?.name||e.message?.[0]||e.failure||
  (e.kind==='llm_finished'?'模型返回 · '+(e.attempts?.map(t=>t.name).join(' / ')||e.result):
  e.kind==='llm_started'?'模型请求 '+e.call:e.kind==='cognition_committed'?'认识提交 · '+e.raw.payload.revision:
  e.submission?'提交 RCA':e.kind==='diagnosis_stopped'?'终止 · '+e.result:e.kind)
function modal(html){
  pause()
  $('detail').innerHTML=html
  document.querySelector('dialog').showModal()
  document.querySelector('dialog').scrollTop=0
}
function inspect(k,revision){
  const c=revision?historyOf(k).findLast(a=>a.step===Number(revision)):state.get(k), v=c.value
  if(c.group==='span')return modal(evidenceCard(evidence.get(k),true))
  const versions=historyOf(k)
  const refs=group('span').filter(a=>a.value.observation_id===(v.observation_id||k))
  const ids=new Set([k,...refs.map(s=>s.key)])
  const related=[...group('rel'),...group('eval')].filter(a=>a.group==='rel'?
    ids.has(a.value.source.ref)||ids.has(a.value.target.ref):
    ids.has(a.value.subject.ref)||a.value.basis.some(b=>ids.has(b.ref)))
  let html='<h2>'+names[c.group]+' · '+esc(label(c))+'</h2><code>'+esc(k)+'</code>'
  if(c.group==='hyp'||c.group==='claim'){
    html+=fold(names[c.group]+'原文 · v'+v.version,v.mechanism||v.statement,true)
    if(v.rationale)html+=fold('理由',v.rationale,true)
  }
  if(c.group==='rel'){
    html+='<p>'+esc(v.source.ref)+' → '+esc(v.relation)+' → '+esc(v.target.ref)+'</p>'
    if(v.reason)html+=fold('关系理由',v.reason,true)
  }
  if(c.group==='hyp'){
    html+=verification()+fold('原始故障',D.question)
    if(versions.length>1)html+='<div class="grid">'+versions.map(a=>'<div class="card">'+jump(a.step)+' '+esc(a.value.evidence_assessment||'未评价')+'<p>'+esc(a.value.mechanism)+'</p>'+esc(a.value.rationale)+'</div>').join('')+'</div>'
  }
  if(v.observation_id&&v.observation_id!==k)html+='<p>原始观测 '+refButton(v.observation_id)+'</p>'
  html+=refs.map(a=>keyButton(a)).join('')+related.map(a=>keyButton(a,a.group==='eval'?'评价 → '+short(a.value.subject.ref):label(a))).join('')
  if(v.supports)html+=v.supports.flatMap(s=>s.sources).map(refButton).join('')
  if(v.sources)html+=v.sources.flatMap(s=>s.refs).map(refButton).join('')
  if(c.group==='eval')html+=refButton(v.subject.ref)+v.basis.map(b=>refButton(b.ref)).join('')
  if(c.group==='rel')html+=refButton(v.source.ref)+refButton(v.target.ref)
  for(const a of versions){
    html+='<h3>'+jump(a.step)+badge(a.agent)+' '+(a.op==='add'?'首次记录':'修订')+'</h3>'
    if(D.runtime&&a.group==='hyp')html+=fold('对应模型提议',past.find(e=>e.response&&e.call===E[a.step-1].call)?.attempts)
    if(!D.runtime&&a.group==='hyp')html+=fold('对应模型提议',E[a.step-1].raw.payload.tool_call_id?past.find(e=>e.tool&&e.raw.payload.call_id===E[a.step-1].raw.payload.tool_call_id)?.tool:null)
    html+=a.group==='obs'?fold('观测详情',a.value):'<pre>'+esc(pretty(a.value))+'</pre>'
  }
  if(v.streams)html+=fold('原始 stdout',v.streams.stdout)
  modal(html)
}
function observations(){
  const cards=group('obs').map(c=>{
    const obs=c.value
    const spans=group('span').filter(s=>s.value.observation_id===c.key)
    const access=past.filter(e=>/access|delivered|reused|action|read_context/.test(e.kind)&&
      JSON.stringify(e.raw).includes(JSON.stringify(c.key)))
    return `<div class="card">${jump(c.step)} ${badge(c.agent)} ${keyButton(c)}
      <p><b>${esc(obs.device)}</b> · ${esc(obs.payload.executed_command)} · ${esc(obs.payload.cli_status||obs.status)}</p>
      <h3>访问、交付与结果引用</h3>${access.map(e=>jump(e.step)).join('')}
      <div>${spans.map(s=>keyButton(s,s.key+' · 字节 ['+s.value.start+', '+s.value.end+')')).join('')||empty('暂无证据片段')}</div>
      ${fold('原始 stdout',obs.streams.stdout)}</div>`
  })
  return empty('访问步骤包含明确引用该观测 ID 的事件。')+(cards.join('')||empty('尚无记录'))
}
// Only confirmed raw receipts and committed graph edges count at the selected step.
function evidenceAt(events,spans,relations){
  const rows=new Map(spans.map(c=>[c.key,{c,agents:new Map(),links:[]}]))
  for(const e of events){
    const refs=e.kind==='material_delivered'?e.raw.raw_spans:
      e.kind==='evidence_window_delivered'?[e.raw.payload.evidence_ref]:[]
    for(const ref of refs||[]){
      const row=rows.get(ref)
      if(row&&row.c.step<=e.step&&!row.agents.has(e.agent))row.agents.set(e.agent,e.step)
    }
  }
  for(const link of relations){
    const refs=link.group==='rel'?[link.value.source]:link.value.basis
    for(const {ref} of refs)rows.get(ref)?.links.push(link)
  }
  return rows
}
function evidenceCard({c,agents,links},detail=false){
  const v=c.value, obs=state.get(v.observation_id).value
  const raw=v.version?v:obs.raw_output_refs.find(r=>r.stream===v.stream)
  const size=raw?.captured_bytes
  const integrity=raw?.truncated||obs.truncated?'已截断':raw?.capture_complete?'完整':raw?.capture_complete===false?'不完整':'完整性未知'
  const coverage=v.start===0&&v.end===size?'全部归档字节':'部分归档字节'
  const deliveries=[...agents].map(([agent,step])=>badge(agent)+jump(step)).join(' ')
  const citations=links.map(a=>{
    const target=a.value.target||a.value.subject
    return jump(a.step)+keyButton(a,a.value.relation||'评价依据')+' → '+refButton(target.ref)+' '+esc(target.version?'v'+target.version:'')
  })
  return `<div class="card" data-span="${esc(c.key)}">
    <div class="row">${detail?esc(c.key):keyButton(c)} ${refButton(v.observation_id)} <b>${esc(v.device??obs.device)}</b> <code>${esc(v.command??obs.payload.executed_command??obs.request?.command)}</code></div>
    <p>采集 ${esc(v.version?.observed_at||obs.collected_at||'时间未知')} · ${D.runtime?'首次注册':'首次记录'} ${jump(c.step)}</p>
    <p>${esc(v.stream)} · ${integrity} · ${size??'未知'} 字节<br>
    <code>[${v.start}, ${v.end})</code> · ${v.end-v.start} 字节 · ${coverage}</p>
    ${v.version?`<p>来源 ${esc(v.origin)} · 采集完整 ${v.capture_complete??'未知'} · 截断 ${v.truncated}<br>
    覆盖域 ${esc(v.coverage.domain)} · ${esc(v.coverage.completeness)} · ${esc(v.coverage.negative_proof)}<br>
    发起 ${esc(v.initiator??'未知')} · 执行 ${esc(v.executor??'未知')} · 任务 ${esc(v.task_ref??'未记录')}</p>`:''}
    <div class="row">确认交付 ${deliveries||'暂无回执'}</div>
    <div>图引用 ${citations.join('<br>')||'暂无引用'}</div>
    ${v.text===undefined?'<p class="bad">原文缺失或校验失败</p>':fold('片段原文',v.text,detail)}
    ${v.version?fold('采集版本',v.version):''}
  </div>`
}
function evidencePool(){
  const rows=[...evidence.values()]
  const counts='<div class="delivery-counts">已确认交付 <b>'+rows.filter(r=>r.agents.size).length+
    '</b>　图已引用 <b>'+rows.filter(r=>r.links.length).length+'</b></div>'
  if(!rows.length)return counts+empty('截至第 '+n+' 步，尚无证据片段。')
  return counts+empty('截至第 '+n+' 步，按证据 ID 去重。交付显示各角色首次确认的步骤，图引用显示已提交的关系及目标版本。')+
    rows.map(row=>evidenceCard(row)).join('')
}
function verification(){
  if(D.runtime)return past.filter(e=>e.mail?.primitive==='REPORT').map(mailCard).join('')
  return past.filter(e=>e.kind==='verification_report').map(e=>{
    const p=e.raw.payload
    const delivered=past.find(a=>a.kind==='verification_report_delivered'&&a.raw.payload.report_ref===p.report_ref)
    return '<div class="card">'+badge('HVA')+jump(e.step)+esc(p.conclusion+' · '+p.coverage+' · v'+p.target_version)+(delivered?' 已交付 '+jump(delivered.step):' 未见交付')+
      fold('独立验证及保留意见',p)+'</div>'
  }).join('')
}
function rca(){
  if(D.runtime)return runtimeRca()
  const accepted=past.find(e=>e.submission?.startsWith('ACCEPTED'))
  const proposal=accepted?.raw.payload.proposal
  const decision=proposal?'<div class="card"><b>'+esc(accepted.submission)+'</b>'+jump(accepted.step)+
    proposal.anchors.map(a=>'<p>'+esc(a.device+' · '+a.localization)+'</p>').join('')+
    proposal.hypothesis_bindings.map(b=>refButton(b.ref)+' 快照 '+b.version+' · 机制 v'+proposal.mechanism_versions[b.ref]).join('')+
    '<p>提交时未决 '+esc(pretty(proposal.unresolved))+'</p>'+fold('提交内容与证据绑定',proposal)+'</div>':''
  const requests=past.filter(e=>e.submission||e.tool?.name==='respond')
  const final=past.find(e=>e.kind==='diagnosis_stopped')
  return decision+(final?'<h2>'+esc(final.raw.payload.diagnostic_decision)+' · '+esc(final.answer)+'</h2><p>'+esc(final.raw.payload.reason)+'</p>'+fold('最终选择、锚点、证据与 Host 准入',final.final):empty('尚未记录最终结果'))+
    requests.map(e=>jump(e.step)+fold(e.submission||'模型提议',e.tool||e.raw.payload)).join('')+
    group('hyp').map(c=>'<p>'+keyButton(c)+' '+esc(c.value.evidence_assessment||'未评价')+' · '+esc(c.value.fault_targets)+'</p>').join('')+
    verification()+past.filter(e=>e.kind==='scoping_result'||e.kind==='verification_report').map(e=>'<h3>'+jump(e.step)+' 当时未决</h3>'+ (e.raw.payload.unresolved||e.raw.payload.unresolved_conditions||[]).map(x=>'<p>'+esc(x)+'</p>').join('')).join('')
}
function panel(){
  const metrics=[
    [['观测',group('obs').length]],
    [[D.runtime?'已持久化片段':'交付窗口',evidence.size]],
    [['节点',group('node').length],['边',group('edge').length]],
    [['假设 Hypothesis',group('hyp').length],['命题 Claims',group('claim').length]]
  ]
  $('tabs').innerHTML=tabs.map((s,i)=>`<div class="tab-group">
    <button data-tab="${i}" class="${i===selected?'active':''}">${s}</button>
    ${metrics[i]?`<div class="metrics">${metrics[i].map(([name,count])=>
      `<button data-tab="${i}"><span>${name}</span><b>${count}</b></button>`).join('')}</div>`:''}
  </div>`).join('')
  $('view').innerHTML=((selected===2||selected===3)&&cur.call?'<p><button data-compare="'+(selected===2?'topology':'cognition')+'">比较决策前 Global / Agent / Diff ↗</button></p>':'')+[observations,evidencePool,topo,cognition,sequence,rca][selected]()
  if(selected===2||selected===3)connectGraph()
}
function delta(e){
  const counts={}
  for(const {group:g,op} of e.changes){
    const key=names[g]+(op==='add'?' +':op==='remove'?' 撤回 ':' 修订 ')
    counts[key]=(counts[key]||0)+1
  }
  return Object.entries(counts).map(([k,v])=>k+v).join(' · ')||'无知识写入'
}
function inspector(){
  const p=cur.raw.payload||cur.raw, round=cur.call?past.filter(e=>e.call===cur.call):[]
  const req=round.find(e=>e.request||e.kind==="provider_request"), res=round.find(e=>e.response)
  const delivered=past.flatMap(e=>e.receipts||[]).map(i=>E[i-1])
  const goal=D.runtime?delivered.findLast(e=>e.message[2]===cur.agent&&e.mail.primitive==='REQUEST')?.mail:past.find(e=>e.kind==='verification_assignment')?.raw.payload.goal
  const last=cur.call&&E.findLast(e=>e.call===cur.call)
  const context=past.find(e=>e.kind==='scoping_result')
  const serialized=JSON.stringify(p)
  const referenced=group('obs').filter(c=>serialized.includes(JSON.stringify(c.key)))
  const changesHere=cur.changes.map(c=>keyButton(c)).join('')
  const actions=round.filter(e=>e.tool||e.read||e.failure||e.message||e.changes.length||/turn|tool_result|action_result/.test(e.kind))
  return `<small>事件 #${n} · ${esc(cur.time?cur.time.slice(11,23)+" UTC":"未记录时间")}</small>
    <h2>${esc(title(cur))}</h2><b class="${cur.failure?'bad':''}">${esc(cur.result)}</b>
    ${fold('原始事件 · '+cur.kind,cur.raw)}
    ${cur.tool?'<pre>'+esc(pretty(cur.tool.args))+'</pre>':''}
    ${cur.read&&state.has(p.observation_id||p.result?.observation_id)?fold('原始回显',state.get(p.observation_id||p.result?.observation_id).value.streams.stdout):''}
    ${referenced.map(c=>keyButton(c,c.value.device+' · '+c.value.payload.executed_command)).join('')}
    <h3>本步变更</h3><p>${delta(cur)}</p>
    ${cur.kind==='material_delivered'?(cur.raw.raw_spans||[]).filter(k=>evidence.get(k)?.agents.get(cur.agent)===n).map(k=>keyButton(state.get(k),'首次交付 '+cur.agent+' · '+k)).join(''):''}
    ${changesHere?'<details><summary>变更对象</summary>'+changesHere+'</details>':''}
    ${cur.mail?mailCard(cur):cur.receipts?.length?cur.receipts.map(i=>mailCard(E[i-1])).join(''):cur.message?fold('通信内容',p):''}
    <h3>任务与模型</h3>${fold('任务原文',goal||D.question)}
    ${cur.agent==='GDA'&&past.some(e=>e.kind==='scoping_diagnosis_context')&&context?fold('Scoping 返回记录',context.raw.payload):''}
    ${last&&last.step>n?'跳至本轮末条关联记录 '+jump(last.step):''}
    ${req?jump(req.step)+fold((req.request?'SDK 请求 · ':'请求元数据 · ')+req.call,req.request||req.raw):''}
    ${res?jump(res.step)+fold('模型完整输出',res.response)+res.attempts.map(t=>fold('提议 · '+t.name,t.args)).join(''):''}
    ${actions.length?'<h3>本轮已记录操作</h3>'+actions.map(e=>'<div>'+jump(e.step)+esc(title(e))+' '+esc(e.result)+(e.changes.length?'<br><small>'+delta(e)+'</small>':'')+'</div>').join(''):''}`
}
function matches(e){
  if($('agent').value&&$('agent').value!==e.agent)return false
  const model=['llm_started','provider_request'].includes(e.kind), tool=!!e.tool, knowledge=e.changes.length||e.raw.raw_spans?.length
  return [model||['llm_finished','response','finished','stopped','result_proposed'].includes(e.kind)||e.receipts?.length||tool||knowledge||e.message||e.failure||e.submission||e.kind==='diagnosis_stopped',
    true,model||['llm_finished','response','provider_response'].includes(e.kind),tool,e.read,e.message||e.receipts?.length,e.changes.length,e.failure][$('filter').selectedIndex]
}
function show(step){
  n=Math.min(E.length,Math.max(1,Number(step)||1))
  cur=E[n-1];past=E.slice(0,n)
  changes=past.flatMap(e=>e.changes.map(c=>({...c,step:e.step,agent:e.agent})))
  state=new Map(changes.map(c=>[c.key,c]))
  evidence=evidenceAt(past,group('span'),[...group('rel'),...group('eval')])
  $('step').value=$('seek').value=n
  filtered=E.filter(matches)
  $('list').innerHTML=(filtered.length?'':empty('没有匹配事件，保留当前步骤'))+E.filter(e=>e.step===n||matches(e)).map(e=>
    `<button class="event ${e.step===n?'current':''}" data-step="${e.step}"><small>#${e.step}　${badge(e.agent)}<span>${esc(e.time.slice(11,19))}</span></small>${esc(e.step>n?e.kind:title(e))}</button>`).join('')
  document.querySelector('.current').scrollIntoView({block:'nearest'})
  $('prev').disabled=!filtered.some(e=>e.step<n)
  $('next').disabled=!filtered.some(e=>e.step>n)
  $('summary').innerHTML=badge(cur.agent)+' '+(cur.call?'本角色第 '+cur.turn+' 轮 · 全局调用 '+cur.call:'')+'　'+esc(cur.kind)
  if(!$('contextPane').hidden){contextPanel();$('contextPane').scrollTop=0;return}
  panel()
  $('inspector').innerHTML=inspector()
  $('inspector').scrollTop=0
}
function pause(){clearInterval(timer);timer=null;$('play').textContent='▶ 播放'}
function move(dir){
  const e=dir>0?filtered.find(e=>e.step>n):filtered.findLast(e=>e.step<n)
  if(e)show(e.step);else pause()
}
function play(){
  pause()
  $('play').textContent='Ⅱ 暂停'
  timer=setInterval(()=>move(1),1000/parseFloat($('speed').value))
}
$('play').onclick=()=>timer?pause():play()
$('speed').onchange=()=>{if(timer)play()}
$('prev').onclick=()=>{pause();move(-1)}
$('next').onclick=()=>{pause();move(1)}
$('seek').oninput=$('step').onchange=e=>{pause();show(Math.round(+e.target.value))}
$('agent').onchange=$('filter').onchange=()=>{pause();show(E.find(e=>e.step>=n&&matches(e))?.step||E.find(matches)?.step||n)}
$('close').onclick=()=>document.querySelector('dialog').close()
$('question').onclick=()=>modal('<h2>故障原题</h2><pre>'+esc(pretty(D.question))+'</pre>')
$('stats').onclick=()=>modal(analysis())
document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-step],[data-tab],[data-key],[data-copy]')
  if(!b)return
  const d=b.dataset
  if(d.step){pause();document.querySelector('dialog').close();show(d.step)}
  if(d.tab!==undefined){selected=+d.tab;panel();$('view').scrollTop=0}
  if(d.key)inspect(d.key,d.revision)
  if(d.copy!==undefined){
    const pre=b.closest('details').querySelector('pre')
    try{await navigator.clipboard.writeText(pre.textContent);b.textContent='已复制'}
    catch{getSelection().selectAllChildren(pre);b.textContent='已选中，请复制'}
  }
})
document.addEventListener('input',e=>{
  if(e.target.type!=='search')return
  const pre=e.target.closest('details').querySelector('pre'), query=e.target.value
  const text=pre.textContent, parts=query?text.split(query):[text]
  pre.innerHTML=parts.map(esc).join('<mark>'+esc(query)+'</mark>')
  e.target.nextElementSibling.textContent=parts.length-1+' 处'
  pre.scrollTop=0
  pre.querySelector('mark')?.scrollIntoView({block:'nearest'})
})
$('caseName').textContent=D.name
$('step').max=$('seek').max=E.length
$('total').textContent='/ '+E.length
connectContext()
show(E.find(e=>e.read)?.step||1)
