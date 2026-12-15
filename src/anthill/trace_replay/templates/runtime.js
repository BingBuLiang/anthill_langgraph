// Current Runtime writes generic topology objects and separates SAVE from FINISH.
function runtimeTopology(){
  const nodes=group('node'),edges=group('edge')
  const locations=past.find(e=>e.final)?.final.results.flatMap(row=>row.locations)||[]
  const targets=group('hyp').flatMap(c=>c.value.fault_targets)
  const commands=cur.read?[cur.read]:(cur.attempts||[cur.tool]).filter(t=>t?.name==='read_cli').map(t=>[t.args.device,t.args.command])
  const active=commands.map(a=>a[0])
  const coords=new Map(nodes.map((c,i)=>[c.value.id,[i%2?370:105,45+Math.floor(i/2)*111]]))
  const segments=edges.map(c=>{
    const from=coords.get(c.value.source),to=coords.get(c.value.target)
    if(!from||!to)return ''
    return `<path data-key="${esc(c.key)}" d="M${from.join(' ')} L${to.join(' ')}" stroke="${ink(c)}" stroke-width="3" stroke-dasharray="${c.op==='remove'?'5 4':'none'}"><title>${esc(label(c))}</title></path>`
  })
  const boxes=nodes.map(c=>{
    const id=c.value.id,[x,y]=coords.get(id)
    const hit=locations.some(a=>[a.device,a.device+':'+a.object].includes(id))
    const fill=hit?'#ffced4':targets.includes(id)?'#ffedc6':'#f3f8fa'
    return `<g data-key="${esc(c.key)}"><title>${esc(id)}</title>
      <rect x="${x-98}" y="${y-25}" width="196" height="50" rx="7" fill="${fill}" stroke="${ink(c)}" stroke-width="2" stroke-dasharray="${c.op==='remove'?'5 4':'none'}"/>
      <text x="${x}" y="${y-3}" text-anchor="middle">${esc(short(id))}</text>
      <text x="${x}" y="${y+14}" text-anchor="middle" style="fill:${active.includes(id)?colors[cur.agent]:'#61748b'}">${esc(active.includes(id)?cur.agent+' · '+c.value.type:short(c.value.type))}</text></g>`
  })
  return '<p><b class="add">新增</b>　<b class="edit">修订</b>　虚线撤回　浅黄假设目标　粉色最终定位</p>'+
    commands.map(([device,cmd])=>'<p>'+badge(cur.agent)+' '+(cur.read?cur.physical?'网络读取':'无新增物理读取':'提议')+' · '+esc(device)+' '+esc(cmd)+'</p>').join('')+
    locations.map(a=>'<p class="bad">'+esc(a.device+' · '+a.object+' · '+a.fault_kind)+'</p>').join('')+
    (nodes.length?'<svg viewBox="0 0 476 '+Math.ceil(nodes.length/2)*111+'">'+segments.join('')+boxes.join('')+'</svg>':empty('尚无已写入的拓扑对象'))+
    edges.map(c=>'<div>'+jump(c.step)+keyButton(c)+'</div>').join('')
}
function mailCard(e){
  const receipt=past.find(a=>a.receipts?.includes(e.step))
  const request=past.find(a=>a.mail?.message_id===e.mail.request_id)
  const summary=(e.mail.reviews||[]).map(r=>esc(r.verdict+' · '+r.coverage+' · '+r.target_ref)).join('<br>')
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
