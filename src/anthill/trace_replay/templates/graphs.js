function label(c){
  const v=c.value, id=v.object?.identity
  if(D.runtime&&c.group==='node')return v.id
  if(D.runtime&&c.group==='edge')return v.source+' → '+v.relation+' → '+v.target
  if(id) return id.name|| (id.vrid?'VRRP '+id.vrid:'VLAN '+id.vlan_id)
  if(c.projected&&v.relation_type)return endpoint(v,'source')+' → '+endpoint(v,'target')
  if(v.relation_type)return label(state.get(v.source))+' → '+label(state.get(v.target))
  if(v.relation)return v.relation+' → '+short(v.target.ref)
  return short(c.key)
}
let topologyLayer='all'
const topologyLayers={
  all:['全部','查看当前步骤已记录且未撤回的节点和边。同一条记录可以出现在多个视图中。'],
  physical:['物理链路','看设备之间如何连接，查看链路两端的端口。物理连接本身不能证明流量可达。'],
  l2:['L2 二层','数据链路层关注以太网帧如何在交换网络中转发。查看 VLAN 成员、Trunk 链路和生成树（STP）端口状态。'],
  l3:['L3 三层','网络层关注 IP 报文如何跨网段转发。查看接口地址、子网、网关、路由和下一跳。'],
  protocol:['协议拓扑','看设备通过哪些协议协作，例如 VRRP 网关主备、OSPF 邻居和生成树角色。边保留原始关系类型。'],
  functional:['功能拓扑','看流量在哪里被处理，以及这些功能依赖哪些对象，例如地址转换（NAT）、访问控制（ACL）和 VPN。']
}
// Open property graph: match only stored types, relations and field names. Never parse CLI or device IDs.
function topologyFields(c){
  const {properties={}}=c.value
  const unwrap=r=>r&&typeof r==='object'&&!Array.isArray(r)&&'value' in r?r.value:r
  return Object.entries(properties).flatMap(([key,raw])=>{
    const values=Array.isArray(raw)?raw.map(unwrap):[unwrap(raw)]
    return [...new Set(values.map(v=>typeof v==='string'?v:JSON.stringify(v)))].map(value=>({key,value}))
  })
}
function inLayer(key,layer){
  if(layer==='all')return true
  const s=key.toLowerCase().replace(/[-. ]/g,'_')
  if(layer==='protocol')return /(^|_)(protocol|vrrp|vrid|ospf|ospfv3|bgp|ibgp|ebgp|isis|is_is|rip|bfd|stp|mstp|rstp|lacp|lldp)(\d|_|$)/.test(s)
  if(layer==='functional')return /(^|_)(functional|function|nat|snat|dnat|pat|acl|security_policy|firewall_policy|ha|hrp|vpn|ipsec|qos|load_balancer|load_balancing)(\d|_|$)/.test(s)
  if(/(^|_)(l3|layer3|svi|vlanif|vrrp|vrid|ip|ipv4|ipv6|subnet|prefix|routed|route|routing|ospf|bgp|isis|vrf|gateway|loopback|next_hop)(\d|_|$)/.test(s))return layer==='l3'
  if(/(^|_)(l2|layer2|vlan|pvid|dot1q|tagged|untagged|trunk|stp|mstp|rstp|lacp|eth_trunk|bridge|mac|aggregate)(\d|_|$)/.test(s))return layer==='l2'
  if(/^(connected_to|physical_link|physical|port|cable|physical_interface|local_ports?|remote_ports?|local_interface|neighbor_interface)$/.test(s))return layer==='physical'
}
function topo(projection){
  const rows=projection?[...projection.values()]:[...group('node'),...group('edge')]
  if(!rows.length)return empty(projection?'本轮拓扑投影为空':'尚无拓扑写入')
  const records=list=>list.map(c=>'<div>'+jump(c.step)+keyButton(c)+' '+esc(c.value.type||c.value.relation_type||c.value.relation||'')+
    (c.value.retracted?' · 已撤回':'')+'</div>').join('')
  if(!D.runtime)return records(rows)
  const layer=topologyLayer
  const specialized=layer==='protocol'||layer==='functional'
  const typed=c=>inLayer(c.value.type||c.value.relation,layer)
  const fieldsFor=c=>topologyFields(c).filter(({key,value})=>
    inLayer(key,layer)||key==='layer'&&inLayer(value,layer)||
    specialized&&typed(c))
  const matches=c=>typed(c)||fieldsFor(c).length>0
  const active=rows.filter(c=>!c.value.retracted)
  const edges=active.filter(c=>c.group==='edge'&&matches(c))
  const ends=new Set(edges.flatMap(c=>[c.value.source,c.value.target]))
  const nodes=active.filter(c=>c.group==='node'&&(ends.has(c.value.id)||matches(c)))
  const tiers=new Map()
  for(const c of nodes){
    const role=topologyFields(c).find(f=>f.key==='role')?.value||c.value.type
    if(!tiers.has(role))tiers.set(role,[])
    tiers.get(role).push(c)
  }
  const rank={firewall:0,router:1,core:2,aggregation:3,access:4}
  const bands=[...tiers].sort(([a],[b])=>(rank[a]??5)-(rank[b]??5)).flatMap(([,items])=>{
    const size=tiers.size===1&&items.length>2?Math.ceil(Math.sqrt(items.length)):4
    return Array.from({length:Math.ceil(items.length/size)},(_,i)=>items.slice(i*size,(i+1)*size))
  })
  const width=Math.max(720,...bands.map(b=>b.length*180)), height=160+Math.max(0,bands.length-1)*178
  const points=new Map(), cards=[]
  bands.forEach((band,row)=>band.forEach((c,i)=>{
    const v=c.value, x=width*(i+.5)/band.length, y=80+row*178
    const fields=topologyFields(c)
    const role=fields.find(f=>f.key==='role')?.value
    const detail=layer==='all'?'':fieldsFor(c).map(f=>f.value).join(' · ')
    const caption=detail||role||v.type
    const icon=v.type==='firewall'?'<path d="M12 2 3 6v6q1 7 9 10 8-3 9-10V6Z M8 11l3 3 5-6"/>':
      v.type==='switch'?'<rect x="2" y="5" width="20" height="14" rx="3"/><path d="M6 10h12l-3-3M18 14H6l3 3"/>':
      '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3"/>'
    points.set(v.id,{x,y})
    const investigating=activity.devices.has(v.id)&&(!projection||E[c.step-1].call===cur.call)
    cards.push(`<button class="ech-node topo-node${investigating?' investigating':''}" ${recordAttr(c)} data-index="${esc(v.id)}"
      data-kind="${esc(role||v.type)}" style="left:${100*x/width}%;top:${y}px;width:${14800/width}%"
      title="${esc(v.id+' · '+caption)}"><svg viewBox="0 0 24 24">${icon}</svg>
      <b>${esc(v.id)}</b><small>${esc(caption)}</small></button>`)
  }))
  const pairs=new Map()
  const lines=edges.map(c=>{
    const v=c.value,a=points.get(v.source),b=points.get(v.target)
    if(!a||!b)return ''
    const pair=JSON.stringify([v.source,v.target].sort()), index=pairs.get(pair)||0
    pairs.set(pair,index+1)
    const offset=(index%2?1:-1)*(26+Math.floor(index/2)*14)
    let path,x,y
    if(a.y===b.y){
      const bend=a.y+offset*2
      x=(a.x+b.x)/2
      y=a.y+offset*1.5
      path=`M${a.x} ${a.y} C${a.x} ${bend} ${b.x} ${bend} ${b.x} ${b.y}`
    }else{
      const start=a.x+Math.max(-50,Math.min(50,(b.x-a.x)/6))+index*10
      const end=b.x+Math.max(-50,Math.min(50,(a.x-b.x)/6))+index*10
      const mid=(a.y+b.y)/2
      path=`M${start} ${a.y} C${start} ${mid} ${end} ${mid} ${end} ${b.y}`
      const t=a.y<b.y ? .75 : .25
      x=start+(end-start)*t*t*(3-2*t)
      y=a.y+(b.y-a.y)*(.5*t*(3-3*t+2*t*t))
    }
    const fields=fieldsFor(c)
    const info=[v.id,label(c),...fields.map(f=>f.key+' = '+f.value)].join(' · ')
    const aggregate=topologyFields(c).find(f=>f.key==='aggregate')?.value
    const tag=[v.id,specialized?short(v.relation):layer!=='physical'&&aggregate].filter(Boolean).join(' · ')
    return `<g class="ech-edge topo-edge" ${recordAttr(c)} data-from="${esc(v.source)}" data-to="${esc(v.target)}"
      tabindex="0" role="button" aria-label="${esc(info)}"><path class="ech-hit" d="${path}"/><path d="${path}"/>
      <text x="${x}" y="${y+4}">${esc(tag)}</text></g>`
  })
  const controls=Object.entries(topologyLayers).map(([id,[title,help]])=>
    `<button data-layer="${id}" title="${esc(help)}" aria-pressed="${id===layer}">${title}</button>`).join('')
  const hint=layer==='all'?'悬停查看连接属性，点击节点或边查看原始记录与来源。':
    '按池内类型、关系和属性名筛选，保留匹配边的端点。'+(edges.length?'悬停查看属性。':'当前视图没有匹配的边。')
  const detailRows=specialized?[...nodes,...edges]:
    layer==='l3'||layer==='l2'?nodes:[]
  const details=detailRows.map(c=>{
    const fields=fieldsFor(c)
    return fields.length?'<div>'+keyButton(c)+fields.map(f=>'<p><code>'+esc(f.key)+'</code> '+esc(f.value)+'</p>').join('')+'</div>':''
  }).join('')
  return `<section class="ech-map topo-map"><div class="ech-bar">${controls}
    <small>${nodes.length} 节点 · ${edges.length} 边</small><button id="ech-expand">⛶ 放大</button></div>
    <div class="topo-help" role="status">${esc(topologyLayers[layer][1])}</div>
    <div class="ech-scroll">${nodes.length?`<div class="ech-canvas" style="min-width:${width*.88}px">
      <div class="ech-plot" style="height:${height}px"><svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">${lines.join('')}</svg>
      ${cards.join('')}</div></div>`:empty('当前步骤没有匹配该层的拓扑记录。')}
      ${details?'<div class="topo-fields">'+details+'</div>':''}</div>
    <div class="ech-info">${hint}</div></section>
    <details><summary>拓扑记录 · ${nodes.length+edges.length}</summary>${records([...nodes,...edges])}</details>`+
    (layer==='all'&&rows.length>active.length?'<details><summary>已撤回</summary>'+records(rows.filter(c=>c.value.retracted))+'</details>':'')
}
function cognition(projection){
  const items=g=>projection?[...projection.values()].filter(c=>c.group===g):group(g)
  const columns=[items('hyp'),items('claim'),items('citation')], edges=[], missing=[]
  function endpoint({ref,version}){
    const current=(projection||state).get(ref)
    if(!current)return
    const col=current.group==='hyp'?0:current.group==='claim'?1:2
    const c=col<2&&version!=null?(projection?[current]:historyOf(ref)).findLast(a=>a.value.version===version):current
    if(c&&!columns[col].includes(c))columns[col].push(c)
    return c
  }
  for(const c of items('rel')){
    const from=endpoint(c.value.source), to=endpoint(c.value.target)
    if(from&&to)edges.push({c,from,to})
    else missing.push(keyButton(c)+' 对应版本未找到')
  }
  const evaluations=items('eval').map(a=>'<div class="row">'+refButton(a.value.subject.ref)+
    keyButton(a,'评价依据 · '+a.value.status)+a.value.basis.map(b=>refButton(b.ref)).join('')+'</div>')
  const reports=projection?'':verification()
  if(!columns.some(col=>col.length))return empty(projection?'本轮认识图投影为空':'尚无已提交的假设或命题')+missing.join('')+reports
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
      const v=c.value, obs=projection?null:state.get(v.observation_id)?.value
      const text=c.group==='span'?[v.device??obs?.device,v.command??obs?.command??obs?.payload?.executed_command].filter(Boolean).join(' · '):
        v.mechanism||v.statement||label(c)
      const id=i===2?(c.group==='span'&&c.key.startsWith('span:')?'E · '+c.key.slice(5,10):short(c.key)):['H','C'][i]+(j+1)+' · v'+v.version
      pos.set(c,{x,y,id,index:nodes.length})
      nodes.push(`<button class="ech-node ${esc(c.group)}" ${recordAttr(c)} data-revision="${c.step}" data-index="${nodes.length}"
        style="left:${x/width*100}%;top:${y}px" title="${esc(c.key+' · '+text)}">
        <b>${esc(id)}</b><small>${esc(instanceLabel(c.agent))} · #${c.step}</small><span>${esc(text)}</span></button>`)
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
    const info=`${a.id}  →  ${relation}  →  ${b.id} · ${instanceLabel(c.agent)} #${c.step}${reason?' · '+reason:''}`
    return `<g class="ech-edge ${esc(relation)}" role="button" tabindex="0" ${recordAttr(c)}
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
    </section>`+missing.join('')+evaluations.join('')+(projection?'':fold('故障原题',D.question))+reports
}
function connectGraph(){
  const map=document.querySelector('.ech-map')
  if(!map)return
  for(const button of map.querySelectorAll('[data-layer]'))button.onclick=()=>{
    topologyLayer=button.dataset.layer
    const expanded=map.classList.contains('expanded')
    panel()
    if(expanded)$('ech-expand').click()
  }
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
      e.target.dispatchEvent(new MouseEvent('click',{bubbles:true}))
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
