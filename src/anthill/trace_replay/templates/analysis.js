function analysis(){
  const s=D.stats, end=E.find(e=>['finished','stopped'].includes(e.kind))||E.at(-1), p=end.raw.payload||end.raw
  const jumps=arr=>[...new Set(arr)].map(jump).join('')||'—'
  const table=(head,rows)=>'<table><tr>'+head.map(x=>'<th>'+esc(x)+'</th>').join('')+'</tr>'+rows.map(row=>'<tr>'+row.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</table>'
  const agents=Object.entries(s.agents).filter(([,a])=>a.calls.length)
  const found=new Set(E.flatMap(e=>e.changes.filter(c=>c.group==='node').map(c=>c.value.object?.identity.device||c.value.id)))
  const read=new Set(E.filter(e=>e.read&&(e.physical||e.raw.payload?.physical_reads)).map(e=>e.read[0]))
  const timeline=E.filter(e=>e.submission||e.kind==='cognition_committed'||e.message||e===end)
  return `<h2>全程分析 · ${esc(D.name)}</h2>
  <p>以下统计覆盖全部 ${E.length} 步。点击编号返回对应历史状态。</p>
  ${(D.notes||[]).map(x=>'<p class="bad">'+esc(x)+'</p>').join('')}
  <h3>调用与资源</h3>
  ${table(['角色','请求次数','输入 / 输出 / 总 Token','用量未知','物理读取'],agents.map(([name,a])=>[badge(name),a.calls.length+' '+jumps(a.calls),[a.tokens.prompt_tokens,a.tokens.completion_tokens,a.tokens.total_tokens].join(' / '),jumps(a.missing),a.reads.length+' '+jumps(a.reads)]))}
  <h3>拓扑身份与读取覆盖</h3>
  <p>${D.runtime?'拓扑节点 ID':'拓扑设备'} ${found.size} 个 · 实际读取 ${read.size} 台 · 与设备名精确匹配 ${[...found].filter(d=>read.has(d)).length} 台。读取不能衡量诊断充分性。</p>
  ${table(['设备与命令','次数','步骤'],Object.entries(s.commands).map(([k,v])=>[esc(k),v.length,jumps(v)]))}
  <h3>知识生产 · 按触发角色计数</h3>
  ${agents.map(([name,a])=>'<details><summary>'+badge(name)+' '+Object.entries(a.writes).map(([k,v])=>names[k.split('/')[0]]+(k.endsWith('edit')?'修订':k.endsWith('remove')?'撤回':'新增')+v.length).join(' · ')+'</summary>'+Object.entries(a.writes).map(([k,v])=>'<p>'+k+' '+jumps(v)+'</p>').join('')+'</details>').join('')}
  ${table(['步骤','节点','边','观测','证据','窗口','命题','假设','关系'],s.evolution.map(([i,c])=>[jump(i),...['node','edge','obs','ev','span','claim','hyp','rel'].map(k=>c[k]||0)]))}
  <h3>正式通信原语</h3>
  ${Object.entries(s.messages).map(([k,v])=>k+' '+v.length+' '+jumps(v)).join('　')}
  <p>${D.runtime?'按正式消息计数，交付回执不重复计数。':'handoff 工具与 Host 辅助返回不计入正式 HANDOFF。原语以 payload.primitive 为准。'}</p>
  <h3>协作与假设演化</h3>
  ${timeline.map(e=>'<div>'+jump(e.step)+badge(e.agent)+' '+esc(title(e))+' '+esc(e.result)+' '+(e.changes.length?delta(e):'')+'</div>').join('')}
  <h3>分析线索</h3>
  <p>连续相同设备和命令的物理读取（后一次） ${jumps(s.duplicates)}</p>
  <p>失败或拒绝 ${jumps(s.failures)}。连接失败、批次拒绝与提交校验分别查看原事件。</p>
  <p>连续至少三轮未记录拓扑、观测、正式证据或认识增量。此口径不统计窗口交付、协作和检索，不能据此判定停滞。</p>
  ${s.runs.map(r=>'<p>'+r.length+' 轮 '+jumps(r)+'</p>').join('')}
  <h3>终态 · ${esc(end.decision||p.diagnostic_decision||end.result)} ${jump(end.step)}</h3><p>${esc(end.answer)}</p><p>${esc(D.runtime?end.final?.results.map(row=>row.result_id+' · '+row.summary).join(' / '):p.reason)}</p>
  ${E.filter(e=>e.kind==='verification_report').map(e=>'<h3>验证时仍未决 '+jump(e.step)+'</h3>'+e.raw.payload.unresolved_conditions.map(x=>'<p>'+esc(x)+'</p>').join('')).join('')}
  ${fold('最终选择与来源',end.final)}`
}
