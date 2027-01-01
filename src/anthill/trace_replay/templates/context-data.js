// Only archived message content is used here. Never fill gaps from a Case snapshot.
const profiles=new WeakMap()
const bytes=s=>new TextEncoder().encode(s).length
const canonical=x=>JSON.stringify(x,(_,v)=>v&&typeof v==='object'&&!Array.isArray(v)
  ?Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])):v)
function parsed(text){
  if(typeof text!=='string')return text
  try{return JSON.parse(text)}catch{return text}
}
const isRequest=e=>['provider_request','llm_started'].includes(e.kind)
function callContext(){
  const calls=E.filter(isRequest)
  const request=past.findLast(e=>isRequest(e)&&e.call===cur.call)
  if(!request)return {calls}
  const peers=calls.filter(e=>e.agent===request.agent)
  const index=peers.indexOf(request)
  const following=calls.find(e=>e.call===request.call&&e.step>request.step)
  const events=past.filter(e=>e.call===request.call&&e.step>=request.step&&(!following||e.step<following.step))
  return {calls,request,events,prior:peers.slice(0,index),next:peers[index+1]}
}
function providerUsage(request){
  const wire=request.raw.payload?.wire_sha256
  const next=past.find(e=>e.step>request.step&&isRequest(e)&&e.call===request.call)
  const response=past.find(e=>e.call===request.call&&e.step>request.step&&(!next||e.step<next.step)&&
    ['provider_response','llm_finished'].includes(e.kind)&&(!wire||wire===e.raw.payload?.wire_sha256))
  if(!response)return null
  const p=response.raw.payload
  return response.usage||response.response?.usage||p.usage||
    {prompt_tokens:p.prompt_tokens,total_tokens:p.usage_tokens}
}
function sectionName(field){
  if(['task','question','goal','diagnosis_goal','reported_symptoms','scoping_goal','task_constraints','exact_targets'].includes(field))return '任务与约束'
  if(['cognition','cognition_graph','diagnostic_hypotheses','epistemic_state','verification_reports'].includes(field))return '认识投影'
  if(field==='topology')return '拓扑投影'
  if(['observation_summary','evidence_index','evidence_bodies','resident_material','undelivered'].includes(field))return '观测与证据'
  // Older SDK archives use recent_interactions and knowledge_slices.
  if(['native_history','history_index','native_positions','recent_interactions','feedback','events'].includes(field))return '交互历史'
  if(['inbound','outbound','messages'].includes(field))return '通信'
  if(['skill_catalog','loaded_skills','knowledge_slices'].includes(field))return '领域知识'
  return '其他上下文'
}
function subject(row){
  if(!row||typeof row!=='object')return String(row)
  if(row.relation&&row.source?.ref)return [row.relation,row.source.ref,row.target.ref,row.producer?.role].join(' · ')
  return row.ref||row.id||row.evidence_id||row.span_id||row.observation_id||row.message_id||
    row.native_tool_call_id||row.tool_call_id||row.tool_calls?.[0]?.id||row.function?.name||row.skill_id||row.receipt_id
}
function profile(e){
  if(!e?.request)return null
  if(profiles.has(e))return profiles.get(e)
  const {messages,tools,system,...settings}=e.request
  const parts=[],windows=[],sections=new Map(),occurrence=new Map()
  function add(name,path,value,identity=path){
    const key=name+' / '+identity
    const count=(occurrence.get(key)||0)+1
    occurrence.set(key,count)
    const size=bytes(typeof value==='string'?value:JSON.stringify(value))
    const item={name,path,value,size,id:key+' ['+count+']',signature:canonical(value)}
    if(!sections.has(name))sections.set(name,[])
    sections.get(name).push(item)
    parts.push(item)
    return item
  }
  const residentSources=new Map()
  function windowText(row,path){
    const source=residentSources.get(row?.material_ref??row?.action?.join('/'))||row
    if(!source?.observation_id)return row
    function slice(text,range,at,byLine=false){
      const {observation_id,stream='stdout'}=source
      if(byLine){
        const [start_line,end_line]=range
        const ref=[observation_id,stream,start_line,end_line].join('/')
        const part=add('原始回显',at,text,ref)
        windows.push({row:{...source,stream,start_line,end_line,line_range:range,text},ref,part})
        return
      }
      const [start_byte,end_byte]=range
      const ref=[observation_id,stream,start_byte,end_byte].join('/')
      const part=add('原始回显',at,text,ref)
      windows.push({row:{...source,stream,start_byte,end_byte,byte_range:range,text},ref,part})
    }
    const {text,text_segments,...rest}=row
    const bytes=source.byte_range||(source.start_byte!=null?[source.start_byte,source.end_byte]:null)
    const lines=source.line_range||(source.start_line!=null?[source.start_line,source.end_line]:null)
    if(typeof text==='string'){
      if(bytes)slice(text,bytes,path+'.text')
      else if(lines)slice(text,lines,path+'.text',true)
    }
    if(Array.isArray(text_segments))rest.text_segments=text_segments.map(({byte_range,line_range,text},i)=>{
      if(byte_range)slice(text,byte_range,path+'.text_segments['+i+'].text')
      else if(line_range)slice(text,line_range,path+'.text_segments['+i+'].text',true)
      return byte_range?{byte_range}:{line_range}
    })
    return rest
  }
  function partition(field,value,path){
    const name=sectionName(field)
    if(field==='projection'&&value&&typeof value==='object'){
      for(const item of value.history_index||[])(item.actions||[]).forEach(({result},i)=>{
        const source=result?.interactions?.find(r=>r.resident_body)??result
        if(source?.resident_body)residentSources.set(source.material_ref??[item.sequence,i].join('/'),source)
      })
      for(const [k,v] of Object.entries(value))partition(k,v,path+'.'+k)
    }else if(['topology','cognition','cognition_graph'].includes(field)&&value){
      for(const [k,v] of Object.entries(value))rows(name,path+'.'+k,v)
    }else rows(name,path,value)
  }
  function rows(name,path,value){
    if(!Array.isArray(value)||!value.length){add(name,path,value);return}
    value.forEach((row,i)=>{
      const at=path+'['+i+']'
      const key=path+' / '+(subject(row)??i)
      const info=windowText(row,at)
      add(row?.action&&row.content?'领域知识':name,at,info,key)
    })
  }
  let user={}
  if(system!=null)add('System Prompt','system',system)
  messages.forEach((message,i)=>{
    const path='messages['+i+']', content=parsed(message.content)
    if(Array.isArray(content)){
      content.forEach((block,j)=>add(block?.type==='tool_result'?'工具回执':'交互历史',
        path+'.content['+j+']',block,block?.tool_use_id||block?.id||path+'/'+j))
      if(message.role==='user'&&i===messages.length-1)user=content
      return
    }
    if(message.role==='system'||message.role==='developer'){
      add('System Prompt',path,message,message.role)
    }else if(message.role==='user'&&i===messages.length-1&&content&&typeof content==='object'&&!Array.isArray(content)){
      user=content
      for(const [k,v] of Object.entries(content))partition(k,v,'input.'+k)
    }else{
      let data=message
      if(message.role==='tool'&&content?.result?.interactions){
        const interactions=content.result.interactions.map((row,i)=>row.status==='HISTORICAL_ONLY'?
          windowText(row,path+'.content.result.interactions['+i+']'):row)
        data={...message,content:{...content,result:{...content.result,interactions}}}
      }else if(message.role==='tool'&&content?.result?.observation_id){
        data={...message,content:{...content,result:windowText(content.result,path+'.content.result')}}
      }
      add('交互历史',path,data,subject(message)||message.role+' / '+message.content)
    }
  })
  if(Array.isArray(tools))rows('Tool Schema','tools',tools)
  add('调用参数','request',settings)
  const projection=user.projection||{}
  const total=parts.reduce((a,b)=>a+b.size,0)
  const fixed=parts.filter(p=>['System Prompt','Tool Schema'].includes(p.name)).reduce((a,b)=>a+b.size,0)
  const data={messages,tools,settings,user,projection,parts,sections,windows,total,fixed}
  profiles.set(e,data)
  return data
}
function compareContext(now,prior){
  const previous=profile(prior.at(-1))
  if(!previous)return null
  const old=new Map(previous.parts.map(p=>[p.id,p]))
  const earlier=new Map()
  for(const e of prior.slice(0,-1)){
    for(const part of profile(e)?.parts||[])earlier.set(part.id+'\n'+part.signature,e.step)
  }
  const diff={新增:[],持续出现:[],移出输入:[],再次出现:[],修订:[],同次重复:[]}
  const seen=new Map()
  for(const part of now.parts){
    const before=old.get(part.id), last=earlier.get(part.id+'\n'+part.signature)
    const type=before?(before.signature===part.signature?'持续出现':'修订'):last?'再次出现':'新增'
    diff[type].push({before,part,last})
    old.delete(part.id)
    if(part.size>=64&&seen.has(part.signature))diff.同次重复.push({before:seen.get(part.signature),part})
    seen.set(part.signature,part)
  }
  for(const before of old.values())diff.移出输入.push({before})
  return diff
}

// Snapshot at the request boundary, even while inspecting later effects of this turn.
function beforeRequest(request){
  const global=new Map()
  for(const e of E.slice(0,request.step-1)){
    for(const c of e.changes){
      if(c.task_id && c.task_id!==request.task_id)continue
      if(c.op==='remove')global.delete(c.key)
      else global.set(c.key,{...c,step:e.step,agent:e.agent})
    }
  }
  return [...global.values()]
}
function viewKey(group,row){
  if(group==='rel')return canonical([group,row.relation,row.source?.ref,row.source?.version,
    row.target?.ref,row.target?.version,row.producer?.instance_handle??row.producer?.role])
  return group+' / '+(row.id||row.ref||row.evidence_id||row.observation_id)
}
function visibility(request,scope){
  const data=profile(request), projection=data?.projection
  const groups={topology:['node','edge'],cognition:['hyp','claim','rel','eval'],materials:['obs','span']}[scope]
  const snapshot=beforeRequest(request)
  const shared=snapshot.filter(c=>groups.includes(c.group))
  if(scope==='cognition'){
    const used=new Set()
    for(const c of shared){
      if(c.group==='rel')used.add(c.value.source.ref)
      if(c.group==='eval')for(const b of c.value.basis||[])used.add(b.ref)
    }
    for(const c of snapshot){
      if(c.group==='span'&&used.has(c.key))
        shared.push({...c,group:'citation',value:{ref:c.key,observation_id:c.value.observation_id}})
    }
  }
  const projected=[]
  function append(group,value){projected.push({group,value})}
  if(scope==='topology'){
    for(const v of projection?.topology?.nodes||[])append('node',v)
    for(const v of projection?.topology?.edges||[])append('edge',v)
  }else if(scope==='cognition'){
    const graph=projection?.cognition||projection?.cognition_graph
    for(const v of graph?.nodes||[]){
      append(v.ref?.startsWith('hyp:')?'hyp':v.kind==='evidence'?'citation':'claim',v)
      for(const a of v.evaluations||[])append('eval',a)
    }
    for(const v of graph?.relations||[])append('rel',v)
  }else{
    for(const v of projection?.observation_summary||[])append('obs',v)
    for(const v of projection?.evidence_index||[])append('span',{...v,
      start:v.byte_range?.[0],end:v.byte_range?.[1],
      start_line:v.line_range?.[0],end_line:v.line_range?.[1]})
    for(const w of data?.windows||[])append('span',w.row)
  }
  function key(c){
    const v=c.value
    if(c.group==='span'){
      const lineRange=v.line_range||(v.start_line!=null&&v.end_line!=null?[v.start_line,v.end_line]:null)
      if(lineRange)return canonical([v.observation_id,v.stream,'line',lineRange[0],lineRange[1]])
      return canonical([v.observation_id,v.stream,v.start_byte??v.start,v.end_byte??v.end])
    }
    if(c.group==='eval')return canonical([v.subject,v.producer])
    return viewKey(c.group,v)
  }
  const byKey=new Map()
  for(const c of projected){
    const id=key(c)
    if(!byKey.has(id))byKey.set(id,[])
    byKey.get(id).push(c)
  }
  const rows=shared.map(c=>{
    const agent=byKey.get(key(c))?.shift()
    const version=c.value.version, shown=agent?.value.version
    const different=version!=null&&shown!=null&&canonical(version)!==canonical(shown)
    const cites=(projection?.material_refs||[]).some(ref=>ref===c.key||typeof ref==='string'&&ref.startsWith(c.key+'@'))
    const status=!data?'请求缺失':different?'版本不同':agent?'已投影':cites?'仅引用 · 权限未知':'未见结构化投影 · 权限未知'
    return {global:c,agent,status}
  })
  for(const agent of [...byKey.values()].flat())rows.push({agent,status:agent.group==='citation'?'证据引用':'仅投影侧匹配'})
  return {rows,projected,shared}
}

// Keep graph drill-downs within the selected request, including evidence-only references.
function requestGraph(request,graph){
  const records=new Map()
  function add(group,key,value){
    records.set(key,{group,key,value,step:request.step,agent:request.agent,projected:true})
  }
  for(const node of graph.nodes||[]){
    const key=node.id||node.ref
    const kind=key.startsWith('hyp:')?'hyp':key.startsWith('claim:')?'claim':'citation'
    add(node.id?'node':kind,key,node)
  }
  for(const edge of graph.edges||[])add('edge',edge.id,edge)
  for(const [i,rel] of (graph.relations||[]).entries()){
    for(const end of [rel.source,rel.target]){
      if(!records.has(end.ref)&&!end.ref.startsWith('hyp:')&&!end.ref.startsWith('claim:'))
        add('citation',end.ref,end)
    }
    add('rel','relation:'+i,rel)
  }
  return records
}
