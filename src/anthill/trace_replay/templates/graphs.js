function label(c){
  const v=c.value, id=v.object?.identity
  if(D.runtime&&c.group==='node')return v.id
  if(D.runtime&&c.group==='edge')return v.source+' → '+v.relation+' → '+v.target
  if(id) return id.name|| (id.vrid?'VRRP '+id.vrid:'VLAN '+id.vlan_id)
  if(v.relation_type)return label(state.get(v.source))+' → '+label(state.get(v.target))
  if(v.relation)return v.relation+' → '+short(v.target.ref)
  return short(c.key)
}
function deviceLinks(){
  const devices=new Map(group('node').filter(c=>c.value.type==='device'&&!c.value.retracted)
    .map(c=>[c.value.id,c]))
  const links=new Map()
  for(const edge of group('edge')){
    const {source,target,relation,retracted}=edge.value
    if(retracted||relation!=='connected_to'||!devices.has(source)||!devices.has(target))continue
    if(!links.has(source))links.set(source,new Map())
    const neighbors=links.get(source)
    if(!neighbors.has(target))neighbors.set(target,[])
    neighbors.get(target).push(edge)
  }
  if(!links.size)return ''
  const device=id=>keyButton(devices.get(id),id)
  return '<h3>设备连线</h3>'+[...links].map(([source,neighbors])=>
    '<div class="device-links">'+device(source)+'<div>'+[...neighbors].map(([target,edges])=>
      '<div class="device-pair"><div>'+edges.map(c=>{
        const {local_interface,neighbor_interface,aggregate}=c.value.properties||{}
        return '<div class="cable">'+keyButton(c,[c.value.id,aggregate].filter(Boolean).join(' · '))+
          '<small>'+esc(local_interface)+'</small><small>'+esc(neighbor_interface)+'</small></div>'
      }).join('')+'</div>'+device(target)+'</div>'
    ).join('')+'</div></div>'
  ).join('')+'<h3>拓扑记录</h3>'
}
function topo(){
  const rows=[...group('node'),...group('edge')]
  return (D.runtime?deviceLinks():'')+rows.map(c=>'<div>'+jump(c.step)+keyButton(c)+' '+esc(c.value.type||c.value.relation_type||'')+'</div>').join('')||empty('尚无拓扑写入')
}
function cognition(){
  const columns=[group('hyp'),group('claim'),[]], edges=[], missing=[]
  function endpoint({ref,version}){
    const current=state.get(ref)
    if(!current)return
    const col=current.group==='hyp'?0:current.group==='claim'?1:2
    const c=col<2&&version!=null?historyOf(ref).findLast(a=>a.value.version===version):current
    if(c&&!columns[col].includes(c))columns[col].push(c)
    return c
  }
  for(const c of group('rel')){
    const from=endpoint(c.value.source), to=endpoint(c.value.target)
    if(from&&to)edges.push({c,from,to})
    else missing.push(keyButton(c)+' 对应版本未找到')
  }
  const evaluations=group('eval').map(a=>'<div class="row">'+refButton(a.value.subject.ref)+
    keyButton(a,'评价依据 · '+a.value.status)+a.value.basis.map(b=>refButton(b.ref)).join('')+'</div>')
  const reports=verification()
  if(!columns.some(col=>col.length))return empty('尚无已提交的假设或命题')+missing.join('')+reports
  const legend={SUPPORTS:'支持',REFUTES:'反驳',GROUNDS:'依据'}
  const colors={SUPPORTS:'#00856d',REFUTES:'#d34861',GROUNDS:'#7792b3'}
  const titles=['假设 Hypothesis','命题 Claim','证据 Evidence']
  const pos=new Map(), nodes=[], headers=[]
  const height=Math.max(290,...columns.map(col=>col.length*100))
  const width=720, padding=42
  columns.forEach((col,i)=>{
    const x=92+268*i
    headers.push(`<strong style="left:${x/width*100}%">${titles[i]} · ${col.length}</strong>`)
    col.forEach((c,j)=>{
      const y=padding+height*(j+.5)/col.length
      const v=c.value, obs=state.get(v.observation_id)?.value
      const text=c.group==='span'?[v.device??obs?.device,v.command??obs?.payload?.executed_command].filter(Boolean).join(' · '):
        v.mechanism||v.statement||label(c)
      const id=i===2?(c.group==='span'&&c.key.startsWith('span:')?'E · '+c.key.slice(5,10):short(c.key)):['H','C'][i]+(j+1)+' · v'+v.version
      pos.set(c,{x,y,id,index:nodes.length})
      nodes.push(`<button class="ech-node ${esc(c.group)}" data-key="${esc(c.key)}" data-revision="${c.step}" data-index="${nodes.length}"
        style="left:${x/width*100}%;top:${y}px" title="${esc(c.key+' · '+text)}">
        <b>${esc(id)}</b><small>${esc(c.agent)} · #${c.step}</small><span>${esc(text)}</span></button>`)
    })
  })
  const h=height+padding*2
  const markers=Object.entries(colors).map(([type,color])=>`<marker id="arrow-${type}" markerWidth="7" markerHeight="7"
    refX="6" refY="3.5" orient="auto" markerUnits="userSpaceOnUse"><path fill="${color}" d="M0 0 L7 3.5 L0 7Z"/></marker>`).join('')
  // Keep direct Evidence → Hypothesis paths outside the Claim column.
  edges.sort((a,b)=>Number(b.c.value.relation==='GROUNDS')-Number(a.c.value.relation==='GROUNDS'))
  const paths=edges.map(({c,from,to},i)=>{
    const a=pos.get(from), b=pos.get(to), dir=Math.sign(b.x-a.x)
    const {relation,reason}=c.value
    const x=a.x+(dir||1)*79, end=b.x-(dir||-1)*79
    const mid=(x+end)/2
    let d=`M${x} ${a.y} C${mid} ${a.y} ${mid} ${b.y} ${end} ${b.y}`
    if(Math.abs(a.x-b.x)>268&&columns[1].length){
      const lane=9+i%5*6, y=b.y<h/2?lane:h-lane
      d=`M${x} ${a.y} C${x+dir*65} ${a.y} ${x+dir*28} ${y} ${x+dir*105} ${y}
        H${end-dir*105} C${end-dir*28} ${y} ${end-dir*65} ${b.y} ${end} ${b.y}`
    }else if(!dir){
      d=`M${x} ${a.y} C${x+58} ${a.y} ${end+58} ${b.y} ${end} ${b.y}`
    }
    const info=`${a.id}  →  ${relation}  →  ${b.id} · ${c.agent} #${c.step}${reason?' · '+reason:''}`
    return `<g class="ech-edge ${esc(relation)}" role="button" tabindex="0" data-key="${esc(c.key)}"
      data-from="${a.index}" data-to="${b.index}" aria-label="${esc(info)}" style="color:${colors[relation]}">
      <path d="${d}" class="ech-hit"/><path d="${d}" marker-end="url(#arrow-${esc(relation)})"/>
      ${relation!=='GROUNDS'&&Math.abs(a.x-b.x)===268?`<text x="${mid}" y="${(a.y+b.y)/2+4}">${legend[relation]}</text>`:''}</g>`
  })
  return `<section class="ech-map">
    <div class="ech-bar">${Object.entries(legend).map(([type,name])=>`<span style="color:${colors[type]}">← ${name} ${type}</span>`).join('')}
      <button id="ech-expand">⛶ 放大</button></div>
    <div class="ech-scroll"><div class="ech-canvas"><div class="ech-head">${headers.join('')}</div>
      <div class="ech-plot" style="height:${h}px">
        <svg viewBox="0 0 ${width} ${h}" preserveAspectRatio="none"><defs>${markers}</defs>${paths.join('')}</svg>
        ${nodes.join('')}
      </div></div></div>
    <div class="ech-info">悬停高亮关联路径，点击节点查看原文，点击连线查看论证理由。</div>
    </section>`+missing.join('')+evaluations.join('')+fold('故障原题',D.question)+reports
}
function connectGraph(){
  const map=document.querySelector('.ech-map')
  if(!map)return
  const info=map.querySelector('.ech-info'), hint=info.textContent
  const links=[...map.querySelectorAll('.ech-edge')], nodes=[...map.querySelectorAll('.ech-node')]
  function highlight(el){
    const edge=el?.closest('.ech-edge'), node=el?.closest('.ech-node')
    const active=edge?[edge]:node?links.filter(l=>[l.dataset.from,l.dataset.to].includes(node.dataset.index)):[]
    const refs=new Set(active.flatMap(l=>[l.dataset.from,l.dataset.to]))
    for(const l of links)l.classList.toggle('lit',active.includes(l))
    for(const n of nodes)n.classList.toggle('lit',n===node||refs.has(n.dataset.index))
    map.classList.toggle('focused',!!(edge||node))
    info.textContent=edge?.getAttribute('aria-label')||node?.title||hint
  }
  map.onmouseover=map.onfocusin=e=>highlight(e.target)
  map.onmouseleave=map.onfocusout=()=>highlight()
  map.onkeydown=e=>{
    if(e.key==='Escape'&&map.classList.contains('expanded'))$('ech-expand').click()
    if(['Enter',' '].includes(e.key)&&e.target.matches('.ech-edge')){
      e.preventDefault()
      inspect(e.target.dataset.key)
    }
  }
  $('ech-expand').onclick=e=>{
    pause()
    e.currentTarget.textContent=map.classList.toggle('expanded')?'↙ 收起':'⛶ 放大'
  }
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
