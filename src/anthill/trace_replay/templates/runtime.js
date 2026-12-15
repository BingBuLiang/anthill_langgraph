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
