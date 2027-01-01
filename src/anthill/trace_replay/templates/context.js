let contextTab='输入',scope='topology',viewMode='Diff View'
const fmt=value=>value==null?'未知':value.toLocaleString('en-US')
const estimate=size=>Math.ceil(size/4)
const percent=(part,total)=>total?(100*part/total).toFixed(1)+'%':'—'
const signed=num=>(num>0?'+':'')+fmt(num)
const metric=(label,value)=>'<div><small>'+esc(label)+'</small><b>'+esc(value)+'</b></div>'
const rowButton=(field,value,active,label=value)=>'<button data-'+field+'="'+esc(value)+'" class="'+(active===value?'active':'')+'">'+esc(label)+'</button>'
const rangeLabel=row=>{
  const lines=row?.line_range||(row?.start_line!=null&&row?.end_line!=null?[row.start_line,row.end_line]:null)
  if(lines)return '行 ['+lines[0]+', '+lines[1]+']'
  if(row?.start_byte!=null||row?.start!=null)return '['+(row.start_byte??row.start)+', '+(row.end_byte??row.end)+')'
  return '范围未记录'
}
function bySection(data){
  return [...data.sections].map(([name,items])=>({name,items,size:items.reduce((a,b)=>a+b.size,0)})).sort((a,b)=>b.size-a.size)
}
function composition(data){
  const sections=bySection(data)
  return '<div class="ctx-numbers">'+metric('本地合计 ≈ Token',fmt(estimate(data.total)))+
    metric('固定部分 ≈',fmt(estimate(data.fixed)))+metric('动态部分 ≈',fmt(estimate(data.total-data.fixed)))+
    metric('回显占比',percent(sections.find(s=>s.name==='原始回显')?.size||0,data.total))+'</div>'+
    '<p class="muted">本地粗估按每 4 个 UTF-8 字节约 1 Token。对归档内容拆分计重，忽略外层封装和转义开销。固定口径为系统指令与工具定义，版本仍可变化。百分比按未取整权重计算，不代表计费用量。</p>'+
    sections.map(s=>`<details><summary class="breakdown"><span>${esc(s.name)}</span><span class="meter"><i style="width:${percent(s.size,data.total)}"></i></span><b>≈ ${fmt(estimate(s.size))}</b><span>${percent(s.size,data.total)}</span></summary>
      ${s.items.map(p=>fold(p.path+' · ≈ '+fmt(estimate(p.size)),p.value)).join('')}</details>`).join('')
}
function inputView(request,data){
  return '<h3>可用工具 · '+(data.tools?.length||0)+'</h3><div class="row">'+
    (data.tools||[]).map(t=>'<span class="tag">'+esc(t.function?.name||t.name||t.type)+'</span>').join('')+'</div>'+
    empty('列出本次声明的工具。tool_choice 等约束见调用参数，工具的实际准入由 Host 决定。')+
    fold('调用参数',data.settings)+fold('Tool Schema',data.tools)+
    '<h3>结构化输入与空间分布</h3>'+composition(data)+
    '<h3>消息顺序 · '+data.messages.length+'</h3>'+
    data.messages.map((m,i)=>fold('['+i+'] '+m.role+'  '+(m.tool_call_id||m.name||''),m)).join('')+
    fold('最后一条用户消息 · 结构化展开',data.user)
}
function difference(ctx,data){
  const last=ctx.prior.at(-1), changes=compareContext(data,ctx.prior)
  if(!changes)return empty(last?'上次请求正文缺失，无法比较。':'这是该实例首次请求。')
  const old=profile(last), a=providerUsage(last)?.prompt_tokens,b=providerUsage(ctx.request)?.prompt_tokens
  return '<h3>'+jump(last.step)+' → '+jump(ctx.request.step)+' 同一实例输入差分</h3>'+
    '<div class="ctx-numbers">'+metric('Provider 输入 Δ',a!=null&&b!=null?signed(b-a):'未知')+
    metric('本地估算 Δ',signed(estimate(data.total)-estimate(old.total)))+
    metric('回显窗口 Δ',signed(data.windows.length-old.windows.length))+'</div>'+
    empty('按对象 ID、消息调用 ID、窗口范围或字段路径匹配。持续出现不证明内存常驻，再次出现不证明执行了恢复操作。同次重复统计完全相同且至少 64 字节的分项，可能与其他类别重叠。')+
    Object.entries(changes).map(([name,list])=>'<details><summary>'+name+' · '+list.length+'</summary>'+
      list.map(({before,part,last})=>{
        const item=part||before
        const delta=estimate(part?.size||0)-estimate(before?.size||0)
        return '<div class="card"><code>'+esc(item.id)+'</code> · '+(name==='同次重复'?'额外 ≈ '+fmt(estimate(part.size)):'Δ ≈ '+signed(delta))+
          (name==='再次出现'?' 上次相同内容 '+jump(last):'')+
          (before&&name!=='持续出现'?fold((name==='同次重复'?'同请求内 ':'上次 ')+before.path,before.value):'')+
          (part?fold('本次 '+part.path,part.value):'')+'</div>'
      }).join('')+'</details>').join('')+
    empty('未按相邻事件推断变化原因。原文范围与交付回执见上下文。')
}
function rawView(request,data){
  const meta=request.audit||{}
  return '<h3>SDK Request · '+jump(request.step)+'</h3>'+
    empty(meta.wire_verified?'DSH 请求文件原始字节与请求 SHA-256 一致。':meta.compact_matches_wire?'归档 JSON 紧凑编码与请求 SHA-256 一致。':
      '归档元数据与请求摘要匹配。归档可能已脱敏或重排，无法还原原始字节流。')+
    fold('归档元数据与字节数',meta)+fold('完整 SDK Request · 归档 JSON',request.request)+
    data.messages.map((m,i)=>fold('['+i+'] '+m.role, m.content)).join('')
}
function projectionDetails(ctx,data){
  const b=data.projection, previous=profile(ctx.prior.at(-1))
  const visible=new Set(data.windows.map(w=>w.ref))
  const gone=previous?.windows.filter(w=>!visible.has(w.ref))||[]
  const earlier=ctx.prior.map(e=>[e,profile(e)]).filter(([,p])=>p)
  const evidence=data.windows.map(w=>{
    const {row,ref,part}=w
    const matches=earlier.filter(([,p])=>p.windows.some(a=>a.ref===ref&&a.row.text===row.text))
    const copies=data.windows.filter(a=>a.ref===ref&&a.row.text===row.text).length
    const summary=b.observation_summary?.find(o=>o.observation_id===row.observation_id)
    const command=row.command||summary?.command||''
    return {row,ref,part,command,matches,copies}
  })
  const config=evidence.filter(w=>isConfig(w.row,b))
  const size=config.reduce((sum,w)=>sum+w.part.size,0)
  const repeated=evidence.filter(w=>w.matches.length)
  const missing=visibility(ctx.request,'cognition').rows.filter(r=>r.global?.group==='rel'&&
    ['REFUTES','CONTRADICTS'].includes(r.global.value.relation)&&!r.agent)
  const hasGraph=b.cognition||b.cognition_graph
  const decisions=past.filter(e=>e.call===ctx.request.call&&/material_delivered|evidence_window_delivered/.test(e.kind))
  const reused=visibility(ctx.request,'cognition').rows.filter(r=>r.status==='已投影')
  return '<h3>原文在输入中的出现情况</h3><div class="ctx-numbers">'+
    metric('当前窗口条目',evidence.length)+metric('此前同范围同文本',repeated.length)+
    metric('上次有、本次未见',previous?gone.length:'—')+metric('可识别配置 ≈ Token',fmt(estimate(size)))+'</div>'+
    empty('配置按输入内的配置读取命令识别，其他原文不强行归为运行状态。历史重复按观测、流、字节范围及文本核对，跨轮重投与同一请求重复分开。')+
    evidence.map(({row,part,command,matches,copies})=>'<div class="card"><b>'+esc([row.device,command].filter(Boolean).join(' · ')||row.observation_id)+'</b> · ≈ '+fmt(estimate(part.size))+' · '+percent(part.size,data.total)+
      '<p><code>'+esc(row.observation_id)+' '+esc(rangeLabel(row))+'</code></p>'+
      esc(row.projection_source||part.path)+' · 本次 '+copies+' 份 · 历史 '+matches.length+' 次 '+matches.map(([e])=>jump(e.step)).join('')+fold('实际窗口',row)+'</div>').join('')+
    (gone.length?fold('本次未见的上轮范围 · 原因未判定',gone.map(w=>w.ref)):'')+
    '<h3>可见证据与反证</h3>'+
    empty('请求中可匹配既有认识记录 '+reused.length+' 条。是否被用于推理不能由投影本身确定。')+
    empty(hasGraph?'未匹配到同版本结构化投影的 REFUTES / CONTRADICTS 关系 '+missing.length+' 条。未检查自然语言等价表达，不能据此认定关键证据遗漏。':'没有结构化认识投影可核对。')+
    (missing.length?fold('待核查关系',missing.map(r=>r.global)):'')+
    '<h3>交付回执</h3>'+
    decisions.map(e=>fold('#'+e.step+' '+e.kind,e.raw)).join('')
}
function knowledgeView(request){
  const {rows,projected,shared}=visibility(request,scope)
  const mode=viewMode==='Global View'?'global':viewMode==='Agent View'?'agent':'diff'
  const available=!!request.request
  const list=rows.filter(r=>mode==='diff'||r[mode])
  const linked=rows.filter(r=>r.global&&r.agent&&r.status==='已投影').length
  const display=c=>c.group==='rel'?c.value.relation+' · '+c.value.source.ref+' → '+c.value.target.ref:
    c.group==='edge'?c.value.id+' · '+endpoint(c.value,'source')+' → '+endpoint(c.value,'target'):
    c.group==='span'?c.value.observation_id+' '+rangeLabel(c.value):
    subject(c.value)||c.key||c.group
  return '<div class="row">'+[['topology','Topology Pool'],['cognition','E–C–H Graph'],['materials','观测与证据']].map(([key,title])=>'<button data-scope="'+key+'" class="'+(scope===key?'active':'')+'">'+title+'</button>').join('')+'</div>'+
    '<div class="row">'+['Global View','Agent View','Diff View'].map(v=>rowButton('mode',v,viewMode)).join('')+'</div>'+
    '<div class="ctx-numbers">'+metric('请求前共享记录',shared.length)+metric('结构化投影',available?projected.length:'未知')+metric('对象匹配',available?linked:'未知')+
    metric('未匹配或版本不同',available?shared.length-linked:'未知')+'</div>'+
    empty('只比较请求前的共享记录与 SDK 结构化字段。匹配 ID 不表示每个属性均可见。已有引用、摘要、原文和历史消息须分别检查。认识图中的证据引用可在观测与证据页核对。')+
    (!available?empty('该请求缺失，无法核对 Agent View 或 Diff View。'):
      mode==='diff'?empty('已投影按结构化 ID 和可用版本核对。可查询仅据 ARCHIVE_INSPECTABLE；已淘汰可恢复、禁止访问需要明确记录。其他缺失项归为权限未知。'):'')+
    projectedLinks(list,mode)+list.map((r,i)=>{
      const c=mode==='agent'?r.agent:r.global||r.agent
      return '<div class="card" id="ctx-object-'+i+'"><span class="tag">'+esc(names[c.group]||'引用')+'</span> <code>'+esc(display(c))+'</code> '+
        (mode==='diff'?'<b class="'+(r.status==='已投影'?'Scoping':'edit')+'">'+r.status+'</b>':'')+
        (mode!=='agent'&&r.global?fold('共享记录 · #'+r.global.step,r.global.value):'')+
        (mode!=='global'&&r.agent?fold('实际投影',r.agent.value):'')+'</div>'
    }).join('')
}
function outcomeView(ctx){
  const events=ctx.events.filter(e=>e.response||e.tool||e.failure||e.message||e.changes.length||
    /_turn$|result$|^action$|^response$|^delivery$|^finished$|^stopped$/.test(e.kind))
  return '<h3>决策后 · 仅至当前步骤 #'+n+'</h3>'+
    choiceEvidence(ctx)+
    empty('模型输出、工具参数与执行反馈按事件顺序列出。判断工具依据时可核对决策前输入和工具定义，无法由轨迹确认模型内部动机。')+
    (events.map(e=>'<div class="card">'+jump(e.step)+esc(title(e))+' · '+esc(e.result)+'<p>'+delta(e)+'</p>'+
      (e.response?fold('模型实际输出',e.response):'')+(e.tool?fold('工具参数',e.tool):'')+
      fold('事件与 Host 反馈',e.raw)+(e.changes.length?fold('知识变更',e.changes):'')+'</div>').join('')||empty('尚未到达输出或执行事件。'))
}
function presentationView(request){
  const p=request.raw.payload?.presentation
  if(workspaceRun){
    const results=profile(request)?.sections.get('工具回执')||[]
    const receipts=past.filter(e=>e.agent===request.agent&&e.kind==='material_delivered'&&e.step<request.step)
    return '<h3>DSH · 本次输入中的工具回执</h3>'+
      empty('SDK 记录显示发送内容。下方按实例单列请求之前的 Host 交付记录，不能据此推断原文仍在本次输入中。')+
      results.map(r=>fold(r.path+' · '+r.value.tool_use_id,r.value)).join('')+
      '<h3>此前的原文交付</h3>'+receipts.map(e=>'<div>'+jump(e.step)+esc(e.raw.raw_spans?.join(' · '))+'</div>').join('')
  }
  if(!p)return ''
  const checkpoint=past.findLast(e=>e.kind==='context_checkpoint'&&e.step<request.step&&
    e.raw.state?.checkpoint_ref===p.checkpoint_ref&&e.raw.input_digest===p.input_digest)?.raw
  return '<h3>本次请求的呈现记录</h3><div class="ctx-numbers">'+
    metric('原生交互',p.native?.length??'未知')+metric('结构化交互',p.folded.length)+
    metric('驻留区间',p.resident.length)+metric('未覆盖区间',p.outstanding.length)+'</div>'+
    fold('请求计量与预留',{model:request.raw.payload.model,method:request.raw.payload.count_method,
      input:request.raw.payload.input_tokens,bytes:request.raw.payload.request_bytes,
      output_reserve:p.output_reserve,safety_reserve:p.safety_reserve,
      input_limit:p.input_limit,work_limit:p.work_limit,byte_limit:p.byte_limit})+
    (checkpoint?fold('本次整理前后用量',{method:checkpoint.method,tokens:[checkpoint.before_tokens,checkpoint.tokens],
      bytes:[checkpoint.before_bytes,checkpoint.request_bytes],attempts:checkpoint.attempts}):'')+
    fold('检查点与交互顺序',{checkpoint:p.checkpoint_ref,boundary:p.boundary,units:p.units,folded:p.folded,compact:p.compact})+
    fold('正文范围与退出记录',{resident:p.resident,origins:p.origins,historical:p.historical,closed:p.closed,exits:p.exits,unavailable:p.unavailable,outstanding:p.outstanding})+
    fold('消息依赖与本次交付费用',{events:p.events,dependencies:p.dependencies,delivery_cost:p.delivery_cost})+
    empty('记录反映发送时的内容。交付确认和实际用量以对应回执为准。')
}
function contextPanel(){
  const ctx=callContext(), request=ctx.request, pane=$('contextPane')
  const chooser='<select aria-label="定位模型请求" id="callPicker"><option value="">选择模型请求</option>'+
    ctx.calls.map(e=>'<option value="'+e.step+'" '+(e===request?'selected':'')+'>#'+e.step+'　'+esc(instanceLabel(e.agent))+' · 第 '+e.turn+' 轮</option>').join('')+'</select>'
  const top='<div class="row"><h2>Context Inspector</h2><i></i>'+chooser+'<button data-exit>返回回放</button></div>'
  if(!request){pane.innerHTML=top+empty('当前步骤尚无关联请求。选择上方模型请求定位至决策前。');return}
  const data=profile(request), last=ctx.prior.at(-1)
  const end=E.findLast(e=>e.call===request.call)
  const usage=providerUsage(request)
  const next=ctx.next
  const feedback=ctx.events.filter(e=>e.tool||e.failure||e.changes.length||e.message)
  const output=ctx.events.find(e=>e.response)
  const summary='<div class="ctx-summary"><b>决策前</b> '+jump(request.step)+'　<b>决策后</b> '+
    (output?jump(output.step)+' '+esc(output.attempts.map(t=>t.name).join(' / ')||'模型输出'):'尚无已记录输出')+
    (feedback.length?' · '+feedback.length+' 条操作或变更 ':'')+
    (feedback.length?'<button data-context="输出与执行">查看结果</button>':'')+'</div>'
  const steps='<div class="row">'+badge(request.agent)+' 请求 '+jump(request.step)+' · 游标 #'+n+
    '<i></i>'+(last?'同角色上次 '+jump(last.step):'')+(end?.step>n?'本轮末 '+jump(end.step):'')+(next?'同角色下次 '+jump(next.step):'')+'</div>'
  const prompt=usage?.prompt_tokens
  const header='<div class="ctx-numbers">'+metric('Provider 输入 Token',fmt(prompt))+
    metric('Provider 总 Token',fmt(usage?.total_tokens))+
    metric('实际请求字节',fmt(request.audit?.body_bytes??request.raw.payload.request_bytes))+
    metric('声明工具',data?.tools?.length??'未知')+'</div>'+
    (usage?fold('Provider Usage · 截至当前步骤',usage):empty('当前尚无用量回执。跳至本轮末条记录查看已返回的 Usage。'))
  const tabs=['输入','规模趋势','同角色差分','知识视图','上下文','SDK 原文','输出与执行']
  let body
  if(contextTab==='输出与执行')body=outcomeView(ctx)
  else if(contextTab==='规模趋势')body=trend(ctx)
  else if(contextTab==='知识视图')body=knowledgeView(request)
  else if(!data)body='<p class="bad">无法还原实际输入 · '+esc(request.request_gap||'缺少正文')+'</p>'+fold('请求事件',request.raw)+
    empty('不从终态知识或历史输出拼装请求。后续采集可启用 CTBench SDK 归档，按请求摘要关联脱敏正文。')+
    presentationView(request)
  else if(contextTab==='同角色差分')body=difference(ctx,data)
  else if(contextTab==='上下文')body=presentationView(request)+(workspaceRun?'':projectionDetails(ctx,data))
  else if(contextTab==='SDK 原文')body=rawView(request,data)
  else body=(request.audit?.wire_verified||request.audit?.compact_matches_wire?'':empty('当前显示脱敏归档。紧凑编码与原始字节摘要不同，字节级原文不可还原。'))+inputView(request,data)
  pane.innerHTML=top+steps+summary+header+'<nav>'+tabs.map(t=>rowButton('context',t,contextTab)).join('')+'</nav>'+
    '<div id="contextBody">'+body+'</div>'
}
function toggleContext(open){
  pause()
  document.body.classList.toggle('exploring',open)
  $('contextPane').hidden=!open
  $('contextToggle').textContent=open?'返回回放':'上下文检查'
  if(open){contextPanel();$('contextPane').scrollTop=0}
  else show(n)
}
function connectContext(){
  $('contextToggle').onclick=()=>toggleContext($('contextPane').hidden)
  $('contextPane').onclick=e=>{
    const link=e.target.closest('[data-object]')
    if(!link)return
    const card=$('ctx-object-'+link.dataset.object)
    for(const details of card.querySelectorAll('details'))details.open=true
    card.scrollIntoView({block:'center'})
  }
  $('contextPane').onchange=e=>{if(e.target.id==='callPicker'&&e.target.value){pause();show(+e.target.value)}}
  document.addEventListener('click',e=>{
    const el=e.target.closest('[data-context],[data-mode],[data-scope],[data-exit],[data-compare]')
    if(!el)return
    pause()
    const d=el.dataset
    if(d.exit!==undefined){toggleContext(false);return}
    if(d.compare){
      scope=d.compare;contextTab='知识视图';viewMode='Diff View';toggleContext(true);return
    }
    if(d.context)contextTab=d.context
    if(d.scope)scope=d.scope
    if(d.mode)viewMode=d.mode
    contextPanel()
  })
}

// Exact string occurrences are navigational evidence, never inferred agent rationale.
function choiceEvidence(ctx){
  const data=profile(ctx.request), reply=ctx.events.find(e=>e.response)
  if(!data||!reply?.attempts?.length)return ''
  function collect(value,key,items){
    if(typeof value==='string'&&(/^(?:[OE][1-9]\d*$|(?:obs|span|claim|hyp|rel|topology|result|m|r):)/.test(value)||['device','command','skill_id'].includes(key)))items.add(value)
    else if(value&&typeof value==='object')for(const [k,v] of Object.entries(value))collect(v,k,items)
  }
  return '<h3>工具选择与请求内可核对的引用</h3>'+reply.attempts.map(t=>{
    const schema=data.tools?.find(s=>(s.function?.name||s.name)===t.name)
    const refs=new Set()
    collect(t.args,'',refs)
    const matches=[...refs].map(ref=>{
      const paths=data.parts.filter(p=>p.signature.includes(JSON.stringify(ref).slice(1,-1))).map(p=>p.path)
      return {text:ref,matched_paths:paths}
    })
    return fold(t.name+' · '+(schema?'已声明':'未匹配工具定义')+' · '+matches.filter(x=>x.matched_paths.length).length+'/'+refs.size+' 项有文本匹配',
      {arguments:t.args,exact_substrings:matches,tool_schema:schema})
  }).join('')
}
function trend(ctx){
  const rows=[...ctx.prior,ctx.request].map(e=>{
    const p=profile(e), usage=providerUsage(e)
    const raw=p?.windows.reduce((n,w)=>n+w.part.size,0)
    const config=p?.windows.filter(w=>isConfig(w.row,p.projection)).reduce((n,w)=>n+w.part.size,0)
    return {e,p,raw,config,tokens:usage?.prompt_tokens}
  })
  const max=Math.max(1,...rows.map(r=>r.p?.total||0))
  return '<h3>'+badge(ctx.request.agent)+' 截至本次请求</h3>'+
    empty('输入列为 Provider 回执。条形图按本地内容字节归一化，蓝绿色为原始回显，深色为其中可识别配置。Δ 与同角色上次回执比较。')+
    '<table><tr><th>请求</th><th>输入</th><th>Δ</th><th>本地 ≈</th><th>回显 / 配置 ≈</th><th style="width:26%">相对规模</th></tr>'+
    rows.map(({e,p,raw,config,tokens},i)=>{
      const prev=rows[i-1]?.tokens
      return '<tr><td>'+jump(e.step)+'</td><td>'+fmt(tokens)+'</td><td>'+(tokens!=null&&prev!=null?signed(tokens-prev):'—')+'</td>'+
        (p?'<td>'+fmt(estimate(p.total))+'</td><td>'+fmt(estimate(raw))+' / '+fmt(estimate(config))+'</td>'+
          '<td><div class="meter" style="width:'+percent(p.total,max)+'"><i style="width:'+percent(raw,p.total)+'"><i style="background:#193b68;width:'+percent(config,raw)+'"></i></i></div></td>':
          '<td colspan="3">正文缺失</td>')+'</tr>'
    }).join('')+'</table>'
}
function isConfig(row,projection){
  const command=row.command||projection.observation_summary?.find(o=>o.observation_id===row.observation_id)?.command||''
  return /current-configuration|running-config|show configuration/i.test(command)
}

// Display source-to-target links without borrowing labels from the other view.
function endpoint(row,side){
  const node=row[side]??row[side+'_object']
  if(typeof node==='string')return node
  if(node?.ref)return node.ref
  if(node?.identity)return [node.object_type,...Object.values(node.identity)].join(' · ')
  return '未记录端点'
}
function projectedLinks(list,mode){
  const lines=[]
  for(const [i,r] of list.entries()){
    const c=mode==='agent'?r.agent:r.global||r.agent
    if(!['edge','rel'].includes(c.group))continue
    const v=c.value
    const type=v.relation||v.relation_type
    const source=endpoint(v,'source'),target=endpoint(v,'target')
    const color={SUPPORTS:'#007c52',REFUTES:'#c3383a',CONTRADICTS:'#c3383a'}[type]||'#506781'
    lines.push(`<button class="ctx-edge" data-object="${i}">
      <span title="${esc(source)}">${esc(short(source))}</span>
      <b style="color:${color}">${esc(type)} →</b>
      <span title="${esc(target)}">${esc(short(target))}</span>
      ${mode==='diff'?'<small>'+esc(r.status)+'</small>':''}</button>`)
  }
  return lines.length?'<h3>关系 · '+lines.length+'</h3>'+lines.join('')+'<h3>对象及来源</h3>':''
}
