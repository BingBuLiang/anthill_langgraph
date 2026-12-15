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
  const rows=[...group('node'),...group('edge')]
  return rows.map(c=>'<div>'+jump(c.step)+keyButton(c)+' '+esc(c.value.type||c.value.relation_type||'')+'</div>').join('')||empty('尚无拓扑写入')
}
function cognition(){
  const rel=group('rel'), hyp=group('hyp'), claims=group('claim')
  const links=rel.map(c=>{
    const v=c.value
    return '<div class="row">'+refButton(v.source.ref)+'<button data-key="'+esc(c.key)+'">'+esc(v.relation)+' →</button>'+refButton(v.target.ref)+'</div>'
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
  return verification()+'<p class="muted">GROUNDS 为事实依据。评价 basis 单列，未转换成正式支持边。局部命题的评价不代表完整机制成立。</p>'+
    (cards.join('')||empty('尚无已提交的假设或命题'))+
    links.filter((_,i)=>!hyp.some(h=>h.key===rel[i].value.target.ref)).join('')+
    '<h3>已记录的证据窗口</h3>'+group('span').map(c=>keyButton(c)).join('')
}
function sequence(){
  const records=past.filter(e=>e.message)
  const handoff=past.find(e=>e.tool?.name==='handoff')
  const request=past.find(e=>e.kind==='diagnosis_turn'&&e.raw.payload.action.goal)
  const report=past.find(e=>e.tool?.name==='report')
  return (D.runtime?empty('按正式消息列出。投递步骤以 delivery.confirmed 为准，未记录独立阅读时间。'):empty('同一消息的不同里程碑分行显示。交接工具、Host 返回与正式原语分开计数。未记录的接收时间保持未知。'))+
    (D.runtime?records.map(mailCard).join(''):
    [handoff,request,report].filter(Boolean).map(e=>jump(e.step)+fold('模型提议 · '+(e.tool?.name||'verify'),e.tool||e.raw.payload.action)).join('')+
    records.map(e=>jump(e.step)+fold(e.message.join(' · ')+' '+e.result,e.raw)).join(''))
}
