const $=id=>document.getElementById(id), D=JSON.parse($('data').textContent), E=D.events
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const short=s=>s.length>22?s.slice(0,15)+'…'+s.slice(-4):s
const instances=new Map()
const instanceLabel=id=>instances.get(id)?.label||id
const badge=a=>'<span class="tag '+esc(instances.get(a)?.role||a)+'" title="'+esc(a)+'">'+esc(instanceLabel(a))+'</span>'
const jump=i=>'<button class="jump" data-step="'+i+'">#'+i+'</button>'
const empty=s=>'<p class="muted">'+s+'</p>'
const pretty=x=>x===undefined?'未记录':typeof x==='string'?x:JSON.stringify(x,null,2)
function fold(title,x,open=false,highlighted){
  const text=pretty(x)
  return `<details class="payload"${open?' open':''}><summary>${esc(title)}</summary>
    <div class="row"><input type="search" placeholder="搜索文本"><small></small><button data-zoom>放大 ↗</button><button data-copy>复制原文</button></div>
    <pre><span>${highlighted??esc(text).replaceAll('\r','&#13;')}</span></pre></details>`
}
// Decode only serialized objects and arrays. Keep the archived text for copy and raw view.
function jsonBranch(value,key='',depth=0,comma=''){
  if(typeof value==='string'&&/^\s*[{[]/.test(value))value=parsed(value)
  const label=key?'<span class="json-key">'+esc(key)+'</span>: ':''
  if(!value||typeof value!=='object')
    return '<div>'+label+esc(JSON.stringify(value))+comma+'</div>'
  const array=Array.isArray(value), entries=Object.entries(value)
  const [start,end]=array?'[]':'{}'
  if(!entries.length)return '<div>'+label+start+end+comma+'</div>'
  const children=entries.map(([k,v],i)=>jsonBranch(v,array?'':JSON.stringify(k),depth+1,i<entries.length-1?',':'')).join('')
  return `<details${depth<2?' open':''}><summary>${label}${start}<small> … ${entries.length} ${array?'项':'个字段'} ${end}${comma}</small></summary><div>${children}</div>${end}${comma}</details>`
}
document.addEventListener('toggle',e=>{
  const box=e.target
  if(!box.matches('details.payload[open]')||box.querySelector('.json-tree'))return
  const pre=box.querySelector('pre'), text=pre.textContent
  const highlighted=pre.querySelector('.evidence-selection')||pre.querySelector('.read-window')
  if(highlighted){
    pre.scrollTop=highlighted.getBoundingClientRect().top-pre.getBoundingClientRect().top+pre.scrollTop-35
    return
  }
  if(!/^\s*[{[]/.test(text))return
  const value=parsed(text)
  if(!value||typeof value!=='object')return
  pre.hidden=true
  pre.insertAdjacentHTML('afterend','<div class="json-tree">'+jsonBranch(value)+'</div>')
  box.querySelector('.row').insertAdjacentHTML('beforeend',
    '<button data-tree="expand">全部展开</button><button data-tree="collapse">全部折叠</button><button data-tree="raw">查看原文</button>')
},true)
function searchPayload(box){
  const pre=box.querySelector('pre'), input=box.querySelector('input')
  const area=pre.hidden?box.querySelector('.json-tree'):pre
  for(const mark of area.querySelectorAll('mark'))mark.replaceWith(mark.textContent)
  area.normalize()
  const query=input.value
  let count=0
  if(query){
    const walker=document.createTreeWalker(area,NodeFilter.SHOW_TEXT)
    const hits=[]
    while(walker.nextNode())if(walker.currentNode.data.includes(query))hits.push(walker.currentNode)
    for(const node of hits){
      const parts=node.data.split(query), fragment=document.createDocumentFragment()
      fragment.append(parts.shift())
      for(const part of parts){
        const mark=document.createElement('mark')
        mark.textContent=query
        fragment.append(mark,part)
        count++
      }
      for(let p=node.parentElement;p!==area;p=p.parentElement)if(p.matches('details'))p.open=true
      node.replaceWith(fragment)
    }
  }
  input.nextElementSibling.textContent=query?count+' 处':''
  area.scrollTop=0
  area.querySelector('mark')?.scrollIntoView({block:'nearest'})
}
const recordAttr=c=>(c.projected?'data-projected':'data-key')+'="'+esc(c.key)+'"'
const keyButton=(c,title=label(c))=>`<button class="${c.step===n&&!c.projected?c.op:''}" ${recordAttr(c)}>${esc(title)}</button>`
const refButton=k=>state.has(k)?keyButton(state.get(k)):esc(short(k))
const group=g=>[...state.values()].filter(c=>c.group===g&&(c.op!=='remove'||c.step===n))
const historyOf=k=>changes.filter(c=>c.key===k)
const names={node:'节点',edge:'边',obs:'观测',claim:'命题',hyp:'假设',eval:'评价',rel:'论证关系',span:'证据片段'}
const tabs=['观测回显','Evidence Pool','topology pool','E-C-H graph','agent 通信','RCA']
const workspaceRun=E.some(e=>e.kind==='harness_request'||e.files)
if(workspaceRun)tabs.push('执行过程','Workspace','Ledger')
let n,cur,past,state,evidence,activity,changes,selected=0,timer,filtered
const title=e=>D.runtime?(e.read?.join(' · ')||e.tool?.name||e.message?.[0]||e.raw.name||e.kind):e.raw.payload.action_kind&&e.kind==='verification_action_result'?e.raw.payload.action_kind+' · '+e.result:e.read?.join(' · ')||e.tool?.name||e.message?.[0]||e.failure||
  (e.kind==='llm_finished'?'模型返回 · '+(e.attempts?.map(t=>t.name).join(' / ')||e.result):
  e.kind==='llm_started'?'模型请求 '+e.call:e.kind==='cognition_committed'?'认识提交 · '+(e.raw.payload?.revision??'已提交'):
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
    html+=fold(a.group==='obs'?'观测详情':'原始 JSON',a.value,a.group!=='obs')
  }
  if(v.streams)html+=echoFold('原始 stdout',v.streams.stdout,k)
  modal(html)
}
// Tool feedback is stored in the current feedback field, with legacy result fallback.
const actionResult=raw=>raw.feedback&&typeof raw.feedback==='object'?raw.feedback:raw.result
const isJsonObject=value=>!!value&&typeof value==='object'&&!Array.isArray(value)
// Only executed actions in this call count. Delivery and presence in a prompt are insufficient.
function investigation(){
  const devices=new Map(), observations=new Map()
  for(const e of past){
    if(!cur.call||e.call!==cur.call||!['GDA','HVA'].includes(e.role||e.agent)||e.kind!=='action'||e.raw.outcome!=='EXECUTED')continue
    const {name}=e.raw, r=actionResult(e.raw)||{}, id=r.observation_id||e.observation_id, obs=state.get(id)?.value
    if(!obs?.device)continue
    const ranges=[], facts=e.raw.runtime_facts||{}, stream=facts.stream||r.stream||'stdout'
    if(name==='record_evidence'){
      for(const entry of r.evidence_refs||[]){
        const ref=typeof entry==='string'?entry:entry?.ref
        const span=state.get(ref)?.value
        if(span?.observation_id===id&&span.text)ranges.push(span)
      }
      if(!ranges.length)continue
    }else if(['read_cli','read_observation','read_evidence','inspect_evidence'].includes(name)){
      if(Array.isArray(r.segments)){
        const metas=facts.segments||[]
        r.segments.forEach((segment,i)=>{
          if(!segment?.text)return
          const lines=segment.line_range
          const meta=metas.find(m=>lines&&m.line_range&&m.line_range[0]===lines[0]&&m.line_range[1]===lines[1])||metas[i]||{}
          const start=segment.start_byte??segment.byte_range?.[0]??meta.start_byte
          const end=segment.end_byte??segment.byte_range?.[1]??meta.end_byte
          if(start>=0&&end>start)ranges.push({start,end,stream:segment.stream||stream,text:segment.text})
        })
      }else if(r.text){
        const start=r.start_byte??r.byte_range?.[0]??facts.start_byte
        const end=r.end_byte??r.byte_range?.[1]??facts.end_byte
        if(start>=0&&end>start)ranges.push({start,end,stream,text:r.text})
      }
      if(!ranges.length)continue
    }else continue
    if(!devices.has(obs.device))devices.set(obs.device,[])
    devices.get(obs.device).push(e)
    if(!ranges.length||!obs.streams?.stdout)continue
    const data=new TextEncoder().encode(obs.streams.stdout)
    const decoder=new TextDecoder('utf-8',{ignoreBOM:true})
    const slice=(a,b)=>decoder.decode(data.subarray(a,b))
    for(const range of ranges){
      const {start,end,stream,text}=range
      if(stream!=='stdout'||!(start>=0&&end>start&&end<=data.length)||slice(start,end)!==text)continue
      if(!observations.has(id))observations.set(id,{slice,length:data.length,ranges:[]})
      observations.get(id).ranges.push({start,end,step:e.step,selected:name==='record_evidence'})
    }
  }
  return {devices,observations}
}
function echoFold(title,text,id,open=false,step){
  const match=activity.observations.get(id)
  if(!match)return fold(title,text,open)
  const {slice,length}=match
  const ranges=step?match.ranges.filter(r=>r.step===step):match.ranges
  if(!ranges.length)return fold(title,text,open)
  const cuts=[...new Set([0,length,...ranges.flatMap(r=>[r.start,r.end])])].sort((a,b)=>a-b)
  let html=''
  for(let i=1;i<cuts.length;i++){
    const a=cuts[i-1],b=cuts[i], part=esc(slice(a,b)).replaceAll('\r','&#13;')
    const hits=ranges.filter(r=>r.start<=a&&r.end>=b)
    const kind=hits.some(r=>r.selected)?'evidence-selection':'read-window'
    html+=hits.length?'<span class="'+kind+'">'+part+'</span>':part
  }
  return fold(title,text,open,html)
}
function deviceActions(c){
  const device=c.value.id, actions=activity.devices.get(device)||[]
  const cards=actions.map(e=>{
    const {name}=e.raw, result=actionResult(e.raw)||{}, id=result.observation_id||e.observation_id, obs=state.get(id)?.value
    const source=name==='read_cli'?(result.reused?'复用已有回显':'执行命令'):
      name==='record_evidence'?'选取证据':name==='inspect_evidence'?'查看证据':'读取历史观测'
    const command=obs?.command||result.command||obs?.payload?.executed_command||result.request?.command||obs?.request?.command
    const refs=(result.evidence_refs||[]).map(entry=>typeof entry==='string'?entry:entry?.ref).filter(Boolean)
    if(result.evidence_id)refs.push(result.evidence_id)
    const note=['ALREADY_VISIBLE','UNCHANGED'].includes(result.status)?'该范围已在上下文中，本次没有返回新文本。':''
    return `<div class="card device-action">
      <div class="row">${badge(e.agent)} ${jump(e.step)} <b>${source}</b> ${esc(name)} · ${esc([id,...refs].filter(Boolean).join(' · '))}</div>
      <h3>${name==='read_cli'?'命令':'来源命令'}　<code>${esc(command||'未记录')}</code></h3>
      ${actionPurpose(e,true)}${note?empty(note):''}
      ${obs?.streams?.stdout!=null?echoFold('归档回显 · '+id,obs.streams.stdout,id,true,e.step):empty('未找到归档回显。')}
      ${fold('操作参数 JSON',e.tool?.args)}${isJsonObject(result)&&Object.keys(result).length?fold('执行反馈 JSON',result):''}
    </div>`
  })
  modal('<h2>'+esc(device)+' · 本轮操作 '+cards.length+'</h2>'+keyButton(c,'查看拓扑记录')+
    '<p>展示完整归档。<span class="read-window">淡红为该操作返回的范围</span>，<span class="evidence-selection">黄色为该操作选取的证据</span>。</p>'+cards.join(''))
}
let observationActor='全局'
function observationHistory(){
  const history=new Map()
  const actor=id=>badge(id)+(instances.has(id)?' <small>'+esc(id)+'</small>':'')
  for(const e of past){
    if(observationActor!=='全局'&&e.agent!==observationActor)continue
    const rows=new Map()
    const add=(id,text)=>{
      if(state.get(id)?.group==='obs'&&!rows.has(id))rows.set(id,text)
    }
    const who=actor(e.agent)
    const name=e.tool?.name||e.raw.name
    for(const id of Object.values(e.files||{}))add(id,who+' · Bash 访问文件')
    for(const c of e.changes){
      if(c.group==='span'&&name==='record_evidence')add(c.value.observation_id,who+' · 登记证据')
      if(c.group==='obs'&&e.kind==='topology_capture')add(c.key,who+' · 采集观测')
    }
    if(e.kind==='material_delivered'){
      for(const ref of e.raw.raw_spans||[]){
        const id=ref.match(/^window:([^:]+):/)?.[1]||state.get(ref)?.value.observation_id
        add(id,badge('Host')+' → '+who+' · 原文交付确认')
      }
    }
    if(e.kind==='action'){
      const result=actionResult(e.raw)
      const label=who+' · '+esc(name)+(e.failure?' · 失败或拒绝':'')
      add(e.observation_id||result?.observation_id||e.tool?.args?.observation_id,label)
      for(const entry of result?.evidence_refs||[])add(state.get(entry.ref||entry)?.value.observation_id,label)
    }
    if(e.kind==='evidence_window_delivered')add(e.raw.payload.observation_id,who+' · 原文交付')
    if(/access|delivered|reused|action|read_context/.test(e.kind)){
      for(const [,id] of JSON.stringify(e.raw).matchAll(/"(O[0-9]+)"/g))add(id,who+' · 记录引用')
    }
    for(const c of e.changes)if(c.group==='obs')add(c.key,who+' · 首次记录')
    for(const [id,text] of rows){
      if(!history.has(id))history.set(id,[])
      history.get(id).push('<div>'+jump(e.step)+' '+text+'</div>')
    }
  }
  return history
}
function observations(){
  const global=observationActor==='全局'
  const current=global||cur.agent===observationActor
  const active=c=>current&&activity.observations.has(c.key)
  const history=observationHistory()
  const cards=group('obs').filter(c=>global||history.has(c.key)).sort((a,b)=>active(b)-active(a)).map(c=>{
    const obs=c.value
    const spans=group('span').filter(s=>s.value.observation_id===c.key&&(global||s.agent===observationActor||evidence.get(s.key)?.agents.has(observationActor)))
    return `<div class="card${active(c)?' active-observation':''}">${keyButton(c)}
      <p><b>${esc(obs.device)}</b> · ${esc(obs.command??obs.payload?.executed_command)} · ${esc(obs.status??obs.payload?.cli_status)}</p>
      <h3>操作记录</h3>${(history.get(c.key)||[]).join('')}
      <div>${spans.map(s=>keyButton(s,spanRange(s))).join('')||empty('暂无证据片段')}</div>
      ${current?echoFold('原始 stdout',obs.streams.stdout,c.key,active(c)):fold('原始 stdout',obs.streams.stdout)}</div>`
  })
  return perspectiveControls(observationActor,['Host',...agents])+
    empty('截至当前步骤，关联观测 '+cards.length+' 条。视野按操作人或交付接收方筛选，展开的是归档原文，不代表该实例已读全文。')+
    (cards.join('')||empty('该视野暂无关联操作。'))
}
function spanRange(s){
  const v=s.value||{}
  if(Array.isArray(v.line_range)||v.start_line!=null){
    const [a,b]=v.line_range||[v.start_line,v.end_line]
    return s.key+' · 行 ['+a+', '+b+']'
  }
  return s.key+' · 字节 ['+v.start+', '+v.end+')'
}
function isRegistration(e){
  return e.kind==='action'&&e.raw.name==='record_evidence'
}
function createdRefs(e){
  return e.raw.outcome==='EXECUTED'?e.runtime_facts?.created_refs:[]
}
function registrationLog(){
  const calls=past.filter(e=>isRegistration(e)&&(perspective==='全局'||e.agent===perspective))
  const created=new Set(calls.flatMap(e=>createdRefs(e)||[]))
  const unknown=calls.some(e=>!createdRefs(e)&&actionResult(e.raw)?.status!=='UNCHANGED')
  return '<section id="registrations"><h3>record_evidence · '+calls.length+' 次调用 · '+
    (unknown?'已确认新增 '+created.size+' 条，部分调用缺少新增清单':'新增 '+created.size+' 条')+'</h3>'+
    calls.reverse().map(e=>{
      const args=e.tool?.args, result=actionResult(e.raw)
      const refs=createdRefs(e)||[]
      const source=args?.path||args?.observation_id||''
      return '<details class="registration"><summary>'+jump(e.step)+badge(e.agent)+' '+esc(e.agent)+
        (e.call?' · Call '+e.call:'')+' · '+esc(result?.status||e.raw.outcome)+' '+esc(source)+
        (refs.length?' · 新增 '+refs.map(refButton).join(' '):'')+'</summary>'+
        fold('调用参数',args,true)+fold('登记结果',result??e.raw,true)+'</details>'
    }).join('')+'</section>'
}
// Only confirmed raw receipts and committed graph edges count at the selected step.
function evidenceAt(events,spans,relations){
  const rows=new Map(spans.map(c=>[c.key,{c,agents:new Map(),links:[]}]))
  for(const e of events){
    if(isRegistration(e)){
      for(const id of createdRefs(e)||[]){
        const row=rows.get(id)
        if(row&&!row.registration)row.registration=e
      }
    }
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
function evidenceCard({c,agents,links,registration},detail=false){
  const v=c.value, obs=state.get(v.observation_id)?.value||{}
  const outputs=obs.outputs||obs.raw_output_refs||[]
  const raw=v.version?v:outputs.find(r=>r.stream===v.stream)||{}
  const size=raw?.captured_bytes
  const integrity=raw?.truncated||obs.truncated?'已截断':raw?.capture_complete?'完整':raw?.capture_complete===false?'不完整':'完整性未知'
  const lineRange=v.line_range||(v.start_line!=null&&v.end_line!=null?[v.start_line,v.end_line]:null)
  const byteRange=v.start!=null&&v.end!=null?[v.start,v.end]:null
  const coverage=lineRange?`第 ${lineRange[0]}–${lineRange[1]} 行`:
    (byteRange?(byteRange[0]===0&&byteRange[1]===size?'全部归档字节':'部分归档字节'):'范围未记录')
  const deliveries=[...agents].map(([agent,step])=>badge(agent)+jump(step)).join(' ')
  const citations=links.map(a=>{
    const target=a.value.target||a.value.subject
    return jump(a.step)+keyButton(a,a.value.relation||'评价依据')+' → '+refButton(target.ref)+' '+esc(target.version?'v'+target.version:'')
  })
  return `<div class="card" data-span="${esc(c.key)}">
    <div class="row">${detail?esc(c.key):keyButton(c)} ${refButton(v.observation_id)} <b>${esc(v.device??obs.device)}</b> <code>${esc(v.command??obs.command??obs.payload?.executed_command??obs.request?.command)}</code></div>
    <p>采集 ${esc(v.version?.observed_at||obs.collected_at||'时间未知')} · ${registration?badge(registration.agent)+' '+esc(registration.agent)+' 调用 record_evidence 登记 '+jump(registration.step):'首次记录 '+jump(c.step)}</p>
    <p>${esc(v.stream)} · ${integrity} · 总行 ${raw?.total_lines??obs.total_lines??'未知'} · ${size??'未知'} 字节<br>
    ${lineRange?`<code>行 [${lineRange[0]}, ${lineRange[1]}]</code> · `:''}${byteRange?`<code>字节 [${byteRange[0]}, ${byteRange[1]})</code> · ${byteRange[1]-byteRange[0]} 字节 · `:''}${esc(coverage)}</p>
    ${v.version?`<p>来源 ${esc(v.origin)} · 采集完整 ${v.capture_complete??'未知'} · 截断 ${v.truncated}
    ${v.coverage?`<br>覆盖域 ${esc(v.coverage.domain)} · ${esc(v.coverage.completeness)} · ${esc(v.coverage.negative_proof)}`:''}<br>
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
let perspective='全局', projectedRecords, graphTask
const agents=D.runtime?[...new Set(E.map(e=>e.agent).filter(a=>a&&a!=='Host'))]:['Scoping','GDA','HVA']
if(D.runtime){
  const counts=new Map()
  for(const {agent,role} of E){
    if(!role||agent==='Host'||agent===role||instances.has(agent))continue
    const number=(counts.get(role)||0)+1
    counts.set(role,number)
    instances.set(agent,{role,label:role+number})
  }
  $('agent').setAttribute('aria-label','实例')
  $('agent').replaceChildren(new Option('全部实例',''),...[...agents,'Host'].map(a=>new Option(instanceLabel(a),a)))
}
function projectedEvidence(data){
  const index=data.projection.evidence_index||[]
  const windows=data.windows
  const range=v=>v.byte_range?`[${v.byte_range.join(', ')}]`:v.line_range?`行 [${v.line_range.join(', ')}]`:
    (v.start_line!=null?`行 [${v.start_line}, ${v.end_line}]`:'范围未记录')
  const card=(label,v)=>'<div class="card"><b>'+esc(label)+'</b> · '+esc(v.device)+' '+esc(v.command)+
    '<p>'+esc(v.observation_id)+' · '+esc(v.stream)+' · '+esc(range(v))+'</p>'+
    (v.text!=null?fold('原文',v.text):'')+fold('投影 JSON',v)+'</div>'
  return '<h3>原文窗口 · '+windows.length+'</h3>'+windows.map(({row})=>card(row.material_ref||'原文',row)).join('')+
    '<h3>证据索引 · '+index.length+'</h3>'+empty('索引只说明本轮可见的证据条目。原文以请求中的实际窗口为准。')+
    index.map(v=>card(v.version_ref||v.evidence_id,v)).join('')+
    fold('观测摘要',data.projection.observation_summary||[])
}
function perspectiveControls(value,options){
  return '<div class="row"><b>视野</b>'+['全局',...options].map(a=>rowButton('perspective',a,value,instanceLabel(a))).join('')+'</div>'
}
function poolView(){
  projectedRecords=null
  const scopeName=['','materials','topology','cognition'][selected]
  const controls=perspectiveControls(perspective,agents)+(selected===1&&D.runtime?registrationLog():'')
  if(perspective==='全局')return controls+(selected===3&&graphTask?'<p>诊断任务 '+esc(graphTask)+'</p>':'')+(cur.call?'<button data-compare="'+scopeName+'">比较决策前 Global / Agent / Diff ↗</button>':'')+
    [null,evidencePool,topo,cognition][selected]()
  const requests=past.filter(e=>isRequest(e)&&e.agent===perspective)
  const request=requests.at(-1)
  if(!request)return controls+empty('截至当前步骤，该实例尚无模型请求。')
  const header=controls+'<div class="row">截至当前步骤的最近请求 '+jump(request.step)+
    '<select id="poolRequest" aria-label="跳转到该实例的请求">'+requests.map(e=>
      '<option value="'+e.step+'" '+(e===request?'selected':'')+'>第 '+e.turn+' 轮 · #'+e.step+'</option>').join('')+'</select></div>'
  if(selected===3&&(request.role||perspective)==='Scoping')return header+empty('Scoping 不可见 E-C-H graph。')
  const data=profile(request)
  if(!data?.user.projection)return header+empty('缺少 SDK 请求正文或结构化投影，无法核对本轮视野。')
  const p=data.projection
  if(selected===1)return header+projectedEvidence(data)
  const graph=selected===2?p.topology:p.cognition||p.cognition_graph
  if(!graph)return header+empty('本轮请求未包含该图。')
  projectedRecords=requestGraph(request,graph)
  const scopes={case_authorized:'案件授权范围',message_focus:'消息关联范围',assignment_authorized:'任务授权范围'}
  const scopeLabel=scopes[graph.scope]||graph.scope
  let count=(graph.nodes||[]).length+' 节点 · '+(graph.relations||[]).length+' 关系'
  if(selected===2){
    const shared=beforeRequest(request).filter(c=>!c.value.retracted)
    const total=g=>shared.filter(c=>c.group===g).length
    count='节点 '+graph.nodes.length+' / '+total('node')+' · 边 '+graph.edges.length+' / '+total('edge')+'（本轮输入 / 请求前全局）'
  }
  return header+'<p>'+esc(scopeLabel?scopeLabel+' · ':'')+count+' · 仅显示本轮输入字段</p>'+
    (selected===2?topo(projectedRecords):cognition(projectedRecords))+fold('本轮图投影 JSON',graph)
}
function panel(){
  const metrics=[
    [['观测',group('obs').length]],
    [[D.runtime?'已持久化片段':'交付窗口',evidence.size]],
    [['节点',group('node').length],['边',group('edge').length]],
    [['假设 Hypothesis',group('hyp').length],['命题 Claims',group('claim').length]]
  ]
  $('tabs').innerHTML=(workspaceRun?[6,7,0,1,2,3,8,4,5]:tabs.map((_,i)=>i)).map(i=>`<div class="tab-group">
    <button data-tab="${i}" class="${i===selected?'active':''}">${tabs[i]}</button>
    ${metrics[i]?`<div class="metrics">${metrics[i].map(([name,count])=>
      `<button data-tab="${i}"><span>${perspective!=='全局'&&selected>=1&&selected<=3?'全局 · ':''}${name}</span><b>${count}</b></button>`).join('')}</div>`:''}
  </div>`).join('')
  $('view').innerHTML=[observations,poolView,poolView,poolView,sequence,rca,executionView,workspaceView,ledgerView][selected]()
  if($('fileFilter'))$('fileFilter').oninput=e=>{
    const query=e.target.value.toLowerCase()
    for(const row of document.querySelectorAll('.file'))row.hidden=!row.textContent.toLowerCase().includes(query)
  }
  if($('poolRequest'))$('poolRequest').onchange=e=>{pause();show(e.target.value)}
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
function actionPurpose(e,inline=false){
  const purpose=e.tool?.args?.purpose||e.raw.payload?.action?.purpose||e.raw.purpose
  if(!purpose)return ''
  const content='<b>Purpose · 操作目的</b><br><span>'+esc(purpose)+'</span>'
  return inline?'<div class="purpose">'+content+'</div>':'<button class="purpose" data-purpose>'+content+'</button>'
}
function commandView(e){
  const {name,args}=e.tool||{}
  if(!['bash','read_cli'].includes(name))return ''
  const result=actionResult(e.raw)??e.raw
  const device=args?.device?' · '+args.device:''
  const output=result.output??result.text
  const status=[result.exit_code!=null?'exit '+result.exit_code:'',result.timed_out?'超时':'',result.truncated?'已截断':''].filter(Boolean)
  return fold('命令'+device,args?.command,true)+
    fold(['执行结果',...status].join(' · '),output===''?'（空输出）':output??result,true)
}
function inspector(){
  const p=cur.raw.payload||cur.raw, round=cur.call?past.filter(e=>e.call===cur.call):[]
  const req=round.find(e=>e.request||e.kind==="provider_request"), res=round.find(e=>e.response)
  const delivered=past.flatMap(e=>e.receipts||[]).map(i=>E[i-1])
  const goal=D.runtime?delivered.findLast(e=>e.message[2]===cur.agent&&e.mail.primitive==='REQUEST')?.mail:past.find(e=>e.kind==='verification_assignment')?.raw.payload.goal
  const last=cur.call&&E.findLast(e=>e.call===cur.call)
  const context=past.find(e=>e.kind==='scoping_result')
  const oid=cur.observation_id||p.observation_id||actionResult(cur.raw)?.observation_id||p.result?.observation_id
  const serialized=JSON.stringify(p)
  const referenced=group('obs').filter(c=>serialized.includes(JSON.stringify(c.key)))
  const changesHere=cur.changes.map(c=>keyButton(c)).join('')
  const actions=round.filter(e=>e.tool||e.read||e.failure||e.message||e.changes.length||/turn|tool_result|action_result/.test(e.kind))
  return `<small>事件 #${n} · ${esc(cur.time?cur.time.slice(11,23)+" UTC":"未记录时间")}</small>
    <h2>${esc(title(cur))}</h2><b class="${cur.failure?'bad':''}">${esc(cur.result)}</b>
    ${actionPurpose(cur)}${commandView(cur)}${fileAccess(cur)}
    ${fold('原始事件 · '+cur.kind,cur.raw)}
    ${cur.tool?fold('Action · '+cur.tool.name+' · 参数 JSON',cur.tool.args,!['bash','read_cli'].includes(cur.tool.name)):''}
    ${(cur.read||activity.observations.has(oid))&&state.has(oid)?echoFold('原始回显',state.get(oid).value.streams.stdout,oid):''}
    ${referenced.map(c=>keyButton(c,c.value.device+' · '+(c.value.command??c.value.payload?.executed_command??''))).join('')}
    <h3>本步变更</h3><p>${delta(cur)}</p>
    ${cur.kind==='material_delivered'?(cur.raw.raw_spans||[]).filter(k=>evidence.get(k)?.agents.get(cur.agent)===n).map(k=>keyButton(state.get(k),'首次交付 '+instanceLabel(cur.agent)+' · '+k)).join(''):''}
    ${changesHere?'<details><summary>变更对象</summary>'+changesHere+'</details>':''}
    ${cur.mail?mailCard(cur):cur.receipts?.length?cur.receipts.map(i=>mailCard(E[i-1])).join(''):cur.message?fold('通信内容',p):''}
    <h3>任务与模型</h3>${fold('任务原文',goal||D.question)}
    ${cur.agent==='GDA'&&past.some(e=>e.kind==='scoping_diagnosis_context')&&context?fold('Scoping 返回记录',context.raw.payload):''}
    ${last&&last.step>n?'跳至本轮末条关联记录 '+jump(last.step):''}
    ${req?jump(req.step)+fold((req.request?'SDK 请求 · ':'请求元数据 · ')+req.call,req.request||req.raw):''}
    ${res?jump(res.step)+fold('模型完整输出',res.response)+res.attempts.map(t=>fold('提议 · '+t.name,t.args)).join(''):''}
    ${actions.length?'<h3>本轮已记录操作</h3>'+actions.map(e=>'<div>'+jump(e.step)+esc(title(e))+' '+esc(e.result)+actionPurpose(e)+(e.changes.length?'<br><small>'+delta(e)+'</small>':'')+'</div>').join(''):''}`
}
function timelineTitle(e){
  if($('filter').selectedIndex!==8||!e.call)return e.step>n?e.kind:title(e)
  if(e.step>n)return '模型调用'
  const actions=past.filter(a=>a.call===e.call&&a.tool)
  return actions.map(a=>a.tool.name+(a.failure?' ×':'')).join(' · ')||title(e)
}
const callEnds=new Set([...new Map(E.filter(e=>e.call).map(e=>[e.call,e.step])).values()])
function matches(e){
  if($('agent').value&&$('agent').value!==e.agent)return false
  const model=['llm_started','provider_request'].includes(e.kind), tool=!!e.tool, knowledge=e.changes.length||e.raw.raw_spans?.length
  return [model||['llm_finished','response','finished','stopped','result_proposed'].includes(e.kind)||e.receipts?.length||tool||knowledge||e.message||e.failure||e.submission||e.kind==='diagnosis_stopped',
    true,model||['llm_finished','response','provider_response'].includes(e.kind),tool,e.read,e.message||e.receipts?.length,e.changes.length,e.failure,callEnds.has(e.step)||['finished','stopped'].includes(e.kind),!!e.files][$('filter').selectedIndex]
}
function show(step){
  n=Math.min(E.length,Math.max(1,Number(step)||1))
  cur=E[n-1];past=E.slice(0,n)
  graphTask=past.findLast(e=>e.task_id)?.task_id
  changes=past.flatMap(e=>e.changes.filter(c=>!c.task_id||c.task_id===graphTask).map(c=>({...c,step:e.step,agent:e.agent})))
  state=new Map(changes.map(c=>[c.key,c]))
  activity=investigation()
  evidence=evidenceAt(past,group('span'),[...group('rel'),...group('eval')])
  $('step').value=$('seek').value=n
  filtered=E.filter(matches)
  $('list').innerHTML=(filtered.length?'':empty('没有匹配事件，保留当前步骤'))+E.filter(e=>e.step===n||matches(e)).map(e=>
    `<button class="event ${e.step===n?'current':''}" data-step="${e.step}"><small>${$('filter').selectedIndex===8&&e.call?'Call '+e.call:'#'+e.step}　${badge(e.agent)}<span>${esc(e.time.slice(11,19))}</span></small>${esc(timelineTitle(e))}</button>`).join('')
  document.querySelector('.current').scrollIntoView({block:'nearest'})
  $('prev').disabled=!filtered.some(e=>e.step<n)
  $('next').disabled=!filtered.some(e=>e.step>n)
  $('summary').innerHTML=badge(cur.agent)+' '+(cur.call?'本实例第 '+cur.turn+' 轮 · 全局调用 '+cur.call:'')+'　'+esc(cur.kind)
  if(activity.devices.size)$('summary').innerHTML+='<div class="row"><b class="investigating">本轮读取或取证目标 · '+esc([...activity.devices.keys()].join('、'))+'</b>'+
    (activity.observations.size?'<button data-tab="0">查看回显</button><span class="read-window">工具返回范围</span><span class="evidence-selection">主动选作证据</span>':'')+'</div>'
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
$('question').onclick=()=>modal(fold('故障原题',D.question,true))
$('stats').onclick=()=>modal(analysis())
document.addEventListener('click',async e=>{
  const purpose=e.target.closest('[data-purpose]')
  if(purpose)return modal(fold('Purpose · 操作目的',purpose.querySelector('span').textContent,true))
  const control=e.target.closest('[data-tree]')
  if(control){
    const box=control.closest('.payload'), tree=box.querySelector('.json-tree')
    if(control.dataset.tree==='raw'){
      tree.hidden=!tree.hidden
      box.querySelector('pre').hidden=!tree.hidden
      control.textContent=tree.hidden?'查看结构':'查看原文'
      for(const b of box.querySelectorAll('[data-tree]'))if(b!==control)b.hidden=tree.hidden
      searchPayload(box)
    }else{
      for(const branch of tree.querySelectorAll('details'))branch.open=control.dataset.tree==='expand'
    }
    return
  }
  if(e.target.closest('.json-tree summary'))return
  const box=e.target.closest('main details pre,main [data-zoom],main .json-tree')
  if(box&&(box.matches('button')||!getSelection().toString())){
    const details=box.closest('.payload')
    const pre=details.querySelector('pre').cloneNode(true)
    for(const mark of pre.querySelectorAll('mark'))mark.replaceWith(mark.textContent)
    modal(fold(details.querySelector('summary').textContent,pre.textContent,true,pre.firstElementChild.innerHTML))
    return
  }
  const b=e.target.closest('[data-step],[data-tab],[data-key],[data-copy],[data-perspective],[data-projected]')
  if(!b)return
  const d=b.dataset
  if(d.step){pause();document.querySelector('dialog').close();show(d.step)}
  if(d.tab!==undefined){selected=+d.tab;panel();$('view').scrollTop=0}
  if(d.perspective){
    pause()
    if(selected===0)observationActor=d.perspective
    else if(selected===7)workspaceActor=d.perspective
    else perspective=d.perspective
    panel()
    $('view').scrollTop=0
  }
  if(b.matches('.topo-node.investigating'))return deviceActions(d.projected?projectedRecords.get(d.projected):state.get(d.key))
  if(d.projected){
    const c=projectedRecords.get(d.projected)
    modal(fold(instanceLabel(c.agent)+' · 请求 #'+c.step+' · '+label(c),c.value,true))
  }
  if(d.key)inspect(d.key,d.revision)
  if(d.copy!==undefined){
    const pre=b.closest('details').querySelector('pre')
    try{await navigator.clipboard.writeText(pre.textContent);b.textContent='已复制'}
    catch{if(pre.hidden)b.closest('.payload').querySelector('[data-tree=raw]').click();getSelection().selectAllChildren(pre);b.textContent='已选中，请复制'}
  }
})
document.addEventListener('input',e=>{
  if(e.target.type==='search')searchPayload(e.target.closest('.payload'))
})
$('caseName').textContent=D.name
$('step').max=$('seek').max=E.length
$('total').textContent='/ '+E.length
connectContext()
if(workspaceRun){
  selected=6
  $('filter').add(new Option('按调用回放'))
  $('filter').add(new Option('Bash'))
  $('filter').selectedIndex=8
}
show((workspaceRun?E.find(matches):E.find(e=>e.read))?.step||1)
