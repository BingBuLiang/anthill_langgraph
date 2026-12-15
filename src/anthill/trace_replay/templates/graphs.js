const colors={Scoping:'#007c74',GDA:'#245ecd',HVA:'#8847be'}
const ink=c=>c.op==='remove'?'#838d99':c.step!==n?'#abc0d4':c.op==='add'?'#de3a48':'#ed8619'
function label(c){
  const v=c.value, id=v.object?.identity
  if(D.runtime&&c.group==='node')return v.id
  if(D.runtime&&c.group==='edge')return v.source+' → '+v.relation+' → '+v.target
  if(id) return id.name|| (id.vrid?'VRRP '+id.vrid:'VLAN '+id.vlan_id)
  if(v.relation_type)return label(state.get(v.source))+' → '+label(state.get(v.target))
  if(v.relation)return v.relation+' → '+short(v.target.ref)
  return short(c.key)
}
function topo(){
  if(D.runtime)return runtimeTopology()
  const nodes=group('node'), edges=group('edge')
  const devices=[...new Set(nodes.map(c=>c.value.object.identity.device))]
  const commands=cur.read?[cur.read]:(cur.attempts||[cur.tool]).filter(t=>t?.name==='observe').map(t=>[t.args.device,t.args.command])
  const request=cur.raw.payload.request
  if(cur.kind.endsWith('_read_admitted')&&request?.args?.command)commands.push([request.device,request.args.command])
  if(cur.result==='REUSED'&&cur.raw.payload.action_kind==='READ_CLI'){
    for(const id of cur.raw.payload.observation_refs){
      const obs=state.get(id)?.value
      if(obs)commands.push([obs.device,obs.payload.executed_command])
    }
  }
  const activity=cur.read?'读取记录':cur.result==='REUSED'?'复用观测':cur.kind.endsWith('_read_admitted')?'准入':'模型提议'
  const anchors=cur.final?.proposal.anchors||past.find(e=>e.submission?.startsWith('ACCEPTED'))?.raw.payload.proposal.anchors||[]
  const focus=group('hyp').flatMap(c=>c.value.fault_targets)
  const involved=devices.filter(d=>group('hyp').some(c=>c.value.mechanism.includes(d)))
  const panels=devices.map(device=>{
    const list=nodes.filter(c=>c.value.object.identity.device===device)
    // Order by creation batch, then interface identity. Later batches only append.
    const order=c=>c.value.object.identity
    const token=c=>order(c).interface||order(c).name||order(c).vlan_id
    const birth=new Map(list.map(c=>[c.key,historyOf(c.key)[0].step]))
    list.sort((a,b)=>birth.get(a.key)-birth.get(b.key)||token(a).localeCompare(token(b),'en',{numeric:true}))
    const pos=new Map(), heights=[0,0]
    for(const c of list){
      const side=Number(c.value.object.object_type==='INTERFACE')
      pos.set(c.key,[side?156:4,6+heights[side]++*33])
    }
    const links=edges.filter(c=>pos.has(c.value.source))
    const lines=links.map(c=>{
      const [,a]=pos.get(c.value.source),[,b]=pos.get(c.value.target)
      return `<path data-key="${esc(c.key)}" d="M110 ${a+12} C135 ${a+12} 131 ${b+12} 156 ${b+12}" fill="none" stroke="${ink(c)}" stroke-width="2"><title>${esc(c.value.relation_type+' · '+label(c))}</title></path>`
    })
    const faults=anchors.filter(a=>a.device===device)
    const shapes=list.map(c=>{
      const [x,y]=pos.get(c.key)
      const fault=faults.some(a=>a.localization.split(' / ')[0]===label(c))
      return `<g data-key="${esc(c.key)}"><rect x="${x}" y="${y}" width="106" height="24" rx="5" fill="${fault?'#ffced4':'#f7faff'}" stroke="${ink(c)}" stroke-width="1.6"/><text x="${x+53}" y="${y+16}" text-anchor="middle">${esc(label(c))}</text></g>`
    })
    const active=commands.some(([d])=>d===device)
    return `<div class="device" style="border-top:4px solid ${active?colors[cur.agent]:'#dde7f1'}">
      <h3>${esc(device)} ${active?badge(cur.agent):''}</h3>
      ${focus.includes(device)?'<span class="tag">假设目标</span>':involved.includes(device)?'<span class="tag">机制提及</span>':''}
      ${faults.map(a=>'<b class="bad">已确认 '+esc(a.localization)+'</b>').join('')}
      <small>${list.length} 节点 · ${links.length} 关系</small>
      <svg viewBox="0 0 266 ${Math.max(...heights)*33+9}">${lines.join('')}${shapes.join('')}</svg></div>`
  })
  return `<p><b class="add">● 新增</b>　<b class="edit">● 属性或来源更新</b>　<small>设备分组 · 左侧实例 / VLAN，右侧接口</small></p>
    ${commands.map(([d,cmd])=>'<p>'+badge(cur.agent)+' '+activity+' · '+esc(d)+' <code>'+esc(cmd)+'</code></p>').join('')}
    <p class="muted">连线仅表示归属或配置关系。点击节点、连线或下方索引查看来源与修订。</p>
    <div class="grid">${panels.join('')||empty('尚无拓扑写入')}</div>
    ${edges.length?'<details><summary>关系索引 · '+edges.length+'</summary>'+edges.map(c=>keyButton(c,state.get(c.value.source).value.object.identity.device+' · '+label(c)+' · '+c.value.relation_type)).join('')+'</details>':''}`
}
function cognition(){
  const rel=group('rel'), hyp=group('hyp'), claims=group('claim')
  const types={GROUNDS:'#64748b',SUPPORTS:'#008353',REFUTES:'#cb3143',CONTRADICTS:'#cb3143'}
  const links=rel.map(c=>{
    const v=c.value
    return '<div class="row">'+refButton(v.source.ref)+'<button style="color:'+ (types[v.relation]||'#345')+'" data-key="'+esc(c.key)+'">'+esc(v.relation)+' →</button>'+refButton(v.target.ref)+'</div>'
  })
  const cards=[...hyp,...claims].map(c=>{
    const v=c.value, h=c.group==='hyp'
    const evals=group('eval').filter(a=>a.value.subject.ref===c.key)
    return `<div class="card">${badge(c.agent)} ${keyButton(c)} ${jump(c.step)}
      <b>${esc(v.evidence_assessment||evals.map(a=>a.value.status).join(' / ')||(D.runtime?'v'+v.version:'未评价'))}</b>
      <p>${esc(v.mechanism||v.statement)}</p>
      ${h?'目标 '+esc(v.fault_targets.join(', '))+' · 快照 '+historyOf(c.key).length+fold('故障原题',D.question):''}
      ${evals.map(a=>keyButton(a,'评价依据')+a.value.basis.map(b=>refButton(b.ref)).join('')).join('')}
      ${h?links.filter((_,i)=>rel[i].value.target.ref===c.key).join(''):''}</div>`
  })
  return verification()+argumentGraph(rel,claims,hyp,types)+'<p class="muted">GROUNDS 为事实依据。评价 basis 单列，未转换成正式支持边。局部命题的评价不代表完整机制成立。</p>'+
    (cards.join('')||empty('尚无已提交的假设或命题'))+
    links.filter((_,i)=>!hyp.some(h=>h.key===rel[i].value.target.ref)).join('')+
    '<h3>已记录的证据窗口</h3>'+group('span').map(c=>keyButton(c)).join('')
}
function sequence(){
  const agents=['Scoping','GDA','HVA'], x=a=>65+agents.indexOf(a)*174
  const records=past.filter(e=>e.message)
  const handoff=past.find(e=>e.tool?.name==='handoff')
  const request=past.find(e=>e.kind==='diagnosis_turn'&&e.raw.payload.action.goal)
  const report=past.find(e=>e.tool?.name==='report')
  const height=records.length*55+50
  let svg=agents.map(a=>`<text x="${x(a)}" y="17" text-anchor="middle">${a}</text><path d="M${x(a)} 25 V${height}" stroke="#ccd8e4" stroke-dasharray="4 4"/>`).join('')
  records.forEach((e,i)=>{
    const [name,a,b]=e.message, y=i*55+65, end=x(b), sign=Math.sign(end-x(a))
    svg+=`<g data-step="${e.step}"><text x="${(end+x(a))/2}" y="${y-10}" text-anchor="middle">#${e.step} ${name}</text><path d="M${x(a)} ${y} H${end} l${-8*sign} -5 m${8*sign} 5 l${-8*sign} 5" fill="none" stroke="${colors[a]}" stroke-width="${e.step===n?4:2}"/></g>`
  })
  return (D.runtime?empty('按正式消息绘制。投递步骤以 delivery.confirmed 为准，未记录独立阅读时间。'):empty('同一消息的不同里程碑分行显示。交接工具、Host 返回与正式原语分开计数。未记录的接收时间保持未知。'))+
    '<svg viewBox="0 0 480 '+height+'">'+svg+'</svg>'+
    (D.runtime?records.map(mailCard).join(''):
    [handoff,request,report].filter(Boolean).map(e=>jump(e.step)+fold('模型提议 · '+(e.tool?.name||'verify'),e.tool||e.raw.payload.action)).join('')+
    records.map(e=>jump(e.step)+fold(e.message.join(' · ')+' '+e.result,e.raw)).join(''))
}
function argumentGraph(rel,claims,hyp,types){
  const rows=rel.map(c=>[c,c.value.source.ref,c.value.target.ref,c.value.relation])
  for(const c of group('eval')){
    for(const b of c.value.basis)rows.push([c,b.ref,c.value.subject.ref,'basis'])
  }
  if(!rows.length)return ''
  const left=[...new Set(rows.map(r=>r[1]))], right=[...hyp,...claims].map(c=>c.key)
  const boxes=(keys,x)=>keys.map((key,i)=>{
    const v=state.get(key)?.value
    const status=v?.evidence_assessment||group('eval').find(c=>c.value.subject.ref===key)?.value.status
    const text=status?short(key).slice(0,10)+' '+status:short(key)
    return `<g data-key="${esc(key)}"><rect x="${x}" y="${12+i*44}" width="156" height="28" rx="5" fill="#f3f7fb" stroke="#a6bace"/><text x="${x+78}" y="${30+i*44}" text-anchor="middle">${esc(text)}</text></g>`
  }).join('')
  const lines=rows.map(([c,a,b,t])=>{
    const y=26+left.indexOf(a)*44,z=26+right.indexOf(b)*44
    return `<path data-key="${esc(c.key)}" d="M158 ${y} C255 ${y} 250 ${z} 350 ${z}" stroke="${types[t]||'#7392be'}" stroke-width="2" stroke-dasharray="${t==='basis'?'4 4':'none'}" fill="none"><title>${esc(a+' → '+t+' → '+b)}</title></path>`
  }).join('')
  return '<p>证据窗口 → 假设与命题　<small>实线 '+esc([...new Set(rel.map(c=>c.value.relation))].join(' / '))+' · 虚线 评价依据</small></p><svg viewBox="0 0 510 '+(Math.max(left.length,right.length)*44+8)+'">'+lines+boxes(left,2)+boxes(right,350)+'</svg>'
}
