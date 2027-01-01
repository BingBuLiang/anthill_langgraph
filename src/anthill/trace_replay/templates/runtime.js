function mailCard(e){
  const receipt=past.find(a=>a.receipts?.includes(e.step))
  const request=past.find(a=>a.mail?.message_id===e.mail.request_id)
  const summary=e.mail.verdict?esc([e.mail.verdict,e.mail.coverage,e.mail.hypothesis].join(' · ')):''
  return '<div class="card">'+jump(e.step)+badge(e.message[1])+' → '+badge(e.message[2])+' '+esc(e.message[0])+
    (receipt?' 已确认投递 '+jump(receipt.step):' 未见投递确认')+(request?' 关联请求 '+jump(request.step):'')+
    '<p>'+summary+'</p>'+fold('消息与引用',e.mail)+'</div>'
}
function runtimeRca(){
  const end=past.find(e=>['finished','stopped'].includes(e.kind))
  const records=past.filter(e=>e.submission||e.kind==='result_proposed')
  return (end?'<h2>'+jump(end.step)+esc(end.decision||end.result)+' '+esc(end.answer)+'</h2>'+
    (end.final?end.final.results.map(row=>'<p>'+esc(row.result_id+' · '+row.summary)+'</p>').join('')+fold('最终选择与证据绑定',end.final):fold('停止记录',end.raw)):empty('尚无正式终态'))+
    empty('save_diagnosis 保存候选结果。只有终态实际选中的结果计入最终诊断。')+
    records.map(e=>'<div class="card">'+jump(e.step)+esc(e.raw.name||e.kind)+' '+esc(e.result)+
      (e.tool?fold('模型提交',e.tool):'')+fold('Host 记录',e.raw)+'</div>').join('')+verification()
}

let workspaceActor='全局'
function workspaceView(){
  const global=workspaceActor==='全局'
  const visible=e=>global||e.agent===workspaceActor
  const actions=past.filter(e=>e.files&&visible(e))
  const files=new Map()
  function file(snapshot,path){
    const key=JSON.stringify([snapshot,path])
    if(!files.has(key))files.set(key,{snapshot,path,access:[]})
    return files.get(key)
  }
  for(const c of group('obs')){
    const v=c.value
    if(v.workspace_path)file(v.snapshot_id,v.workspace_path).obs=c
  }
  for(const e of actions){
    for(const path of Object.keys(e.files))file(actionResult(e.raw)?.snapshot_id,path).access.push(e)
  }
  const entries=[...files.values()].filter(f=>global||f.access.length).sort((a,b)=>b.access.length-a.access.length||a.path.localeCompare(b.path))
  const receipts=past.filter(e=>visible(e)&&e.kind==='material_delivered'&&e.raw.raw_spans?.length)
  const unknown=actions.filter(e=>e.runtime_facts?.accessed==null).length
  return perspectiveControls(workspaceActor,agents)+'<h2>Workspace · 截至 #'+n+'</h2>'+
    (global?'':empty('仅列该实例有访问记录的文件，按快照和路径统计。'))+
    (unknown?empty('有 '+unknown+' 次 Bash 访问清单未知。'):'')+
    empty('仅列归档可定位的文件与访问。目录查询、未记录的访问和私有文件历史无法从最终目录恢复。访问不代表获得原文凭证。')+
    '<details open><summary>文件与快照 · '+entries.length+'</summary>'+
    '<input id="fileFilter" placeholder="筛选路径、设备或观测 ID" aria-label="筛选文件">'+
    entries.map(({path,obs,access,snapshot})=>{
      const spans=obs?group('span').filter(c=>c.value.observation_id===obs.key&&(visible(c)||evidence.get(c.key)?.agents.has(workspaceActor))):[]
      return '<details class="file"><summary><b>'+access.length+' 次</b> '+esc(path)+' '+esc(obs?.key)+'</summary>'+
        '<small>快照 '+esc(snapshot||'未知')+'</small><div>'+access.map(e=>badge(e.agent)+jump(e.step)).join(' ')+'</div>'+
        (obs?keyButton(obs,'原始观测 '+obs.key)+spans.map(c=>keyButton(c)).join(''):empty('无已关联的文件原文，请查看对应工具输出。'))+'</details>'
    }).join('')+'</details>'+
    '<h3>Host 原文交付 · '+receipts.length+' 条记录</h3>'+
    receipts.slice().reverse().map(e=>'<div>'+badge(e.agent)+jump(e.step)+e.raw.raw_spans.map(k=>refButton(k)).join(' · ')+'</div>').join('')+
    '<h3>Bash · '+actions.length+' 次</h3>'+actions.slice().reverse().map(e=>
      '<div class="card">'+badge(e.agent)+jump(e.step)+esc(e.tool?.args?.command)+fileAccess(e)+'</div>').join('')
}
function fileAccess(e){
  if(!e.files)return ''
  const facts=e.runtime_facts||{}
  const paths=Object.entries(e.files)
  const request=past.find(r=>r.step>e.step&&r.agent===e.agent&&e.tool?.id&&
    r.request?.messages.some(m=>Array.isArray(m.content)&&m.content.some(b=>b.type==='tool_result'&&b.tool_use_id===e.tool.id)))
  return '<p>'+esc(facts.duration_ms==null?'耗时未知':Math.round(facts.duration_ms)+' ms')+' · '+
    (facts.accessed==null?'访问清单未知':'记录访问 '+paths.length+' 个文件')+' · '+
    (request?'SDK 含该工具回执 '+jump(request.step):'未见对应 SDK 回执')+'</p>'+
    paths.map(([path,id])=>'<div>'+esc(path)+' '+(id?refButton(id):'')+'</div>').join('')
}
function executionView(){
  if(['finished','stopped'].includes(cur.kind))return runtimeRca()
  const call=cur.call||past.findLast(e=>e.call)?.call
  if(!call)return empty('尚无模型调用')
  const events=past.filter(e=>e.call===call)
  return '<h2>调用 '+call+' · '+badge(events[0].agent)+'</h2>'+events.map(e=>
    '<div class="card">'+jump(e.step)+' <b>'+esc(title(e))+'</b> '+esc(e.result)+
    (e.request?fold('SDK 请求',e.request):'')+(e.response?fold('模型输出',e.response,true):'')+
    (e.usage?fold('Token 用量',e.usage):'')+
    (e.tool?actionPurpose(e,true)+(commandView(e)||fold('工具参数',e.tool.args)+fold('工具结果',actionResult(e.raw),true))+fileAccess(e):'')+
    (e.changes.length?'<p>'+delta(e)+'</p>':'')+'</div>').join('')
}
function ledgerView(){
  const rows=past.filter(e=>e.kind.startsWith('ledger_')||e.tool?.name==='update_ledger')
  return '<h2>Ledger · '+rows.length+' 条记录</h2>'+rows.slice().reverse().map(e=>
    '<div class="card">'+jump(e.step)+badge(e.agent)+' '+esc([title(e),e.raw.item_id,e.raw.device,e.raw.feature,e.raw.status].filter(Boolean).join(' · '))+
    fold('账本事件',e.raw)+'</div>').join('')
}
