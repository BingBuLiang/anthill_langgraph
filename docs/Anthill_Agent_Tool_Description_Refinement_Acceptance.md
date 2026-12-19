# Anthill 工具描述专项微调验收

## 1. 整改摘要

分支 `fix/agent-tool-feedback`，基线 `2b2e7d417ed9ee890f15bc622c1183a9083631de`，文案提交 `687a8f65`。本轮描述专项通过，全仓仍有基线失败。未合并。

对照原接口审计、首轮整改验收和 R1–R7 验收，以当前执行链及离线 SDK 请求为准。24 个工具中 17 个原样保留，7 个调整，共 21 个不同的描述变更（7 个函数描述，含 request 两个角色版本，14 个字段描述，含 4 个嵌套字段）。生产差异 4 文件，+57 / −35 行。

|生产文件（相对 src/anthill）|范围|
|---|---|
|reasoning/proposals.py|record_hypotheses、revise_hypothesis、record_claims 的公开描述与 _BASIS|
|communication/messages.py|request、report、inform 的文案，保留 Scoping 共享反馈常量|
|host/tools.py|仅 action_tools 中 HVA request 覆盖字符串|
|evidence/tools.py|仅 InspectEvidenceAction 类说明|

另交付本报告和[完整 SDK 工具数组](Anthill_Agent_Tool_Schema_Final.json)。未改参数、菜单逻辑、权限、业务准入、运行时、预算、上下文、Prompt 或测试。未实现 Ledger。文案字节数变化见第 6 节。

## 2. 逐工具审查

逐项检查最终函数、属性、数组元素、嵌套定义与动态裁剪。PASS 仅评价本轮描述。以下 KEEP 行即完整保留清单。

|Tool|原描述评价|分类|问题或复核结论|结论|
|---|---|---|---|---|
|list_commands|目录范围清楚|KEEP|限设备与静态授权目录，发现命令不执行|PASS|
|read_cli|三种模式区分清楚|KEEP|静态复用、可刷新、仅状态模式分开，禁原文时无续读指令|PASS|
|search_observations|搜索范围清楚|KEEP|匹配限本页，翻页保持查询和观测顺序|PASS|
|read_observation|归档定位准确|KEEP|O 号、全局行和半开字节范围区分明确，保留排除 span 的说明|PASS|
|record_evidence|摘录与释放均有披露|KEEP|空选段不证明缺失，耦合问题见第 5 节|PASS|
|search_evidence|明确为索引|KEEP|精确筛选、翻页及正文入口有效|PASS|
|inspect_evidence|恢复时机过窄|CORRECT|解除对 referenceable=false 的暗示，说明可见位置|PASS|
|recall_context|历史边界明确|KEEP|按引用恢复，历史内容不授予新引用权|PASS|
|query_topology|过滤与截断明确|KEEP|端点简略、空集不证明缺失|PASS|
|record_topology|增量合并准确|KEEP|逐项结果、部分提交、条件性 O 号均成立|PASS|
|correct_topology|替换边界准确|KEEP|节点指定属性值与整条边属性映射有区别，撤回另需原因|PASS|
|record_hypotheses|未明确零直接证据|REFINE|补充工作假设和机制粒度，移除旧来源|PASS|
|revise_hypothesis|省略语义不完整|CORRECT|说明版本、理由和追加来源，移除旧来源|PASS|
|record_claims|关系方向清楚，来源过时|REMOVE_LEGACY|分别说明同批引用与拓扑中性限制|PASS|
|retract_relation|所有权清楚|KEEP|仅撤自己的关系，保留端点和证据|PASS|
|request|协作目的不足|REFINE|GDA 可请求独立调查，HVA 仅补物理拓扑|PASS|
|report|关闭条件清楚|REFINE|补充不确定性、评估范围和版本要求|PASS|
|inform|原文偏重队列|REFINE|补充任务外相关发现，区分正式答复|PASS|
|handoff|物理子图选择明确|KEEP|说明排除项与强制空选。推荐节点和边，未将其写成唯一可接受类型|PASS|
|cancel_request|方向明确|KEEP|只撤开放出站请求|PASS|
|wait|挂起条件明确|KEEP|保留同批纠错及待处理输入例外|PASS|
|save_diagnosis|模式与依据准确|KEEP|R7 两处来源及嵌套 Location、Output 未变，保存不结束调查|PASS|
|finish_diagnosis|终结边界清楚|KEEP|后续轮次选已保存结果，重新校验|PASS|
|load_skill|检索与加载明确|KEEP|技能指导不构成网络证据|PASS|

## 3. 完整描述对照

路径相对每个 SDK 工具对象，保留原始英文和换行。同一差异跨菜单只列一次。每项均通过实际请求字段差分，Validation 补充对应检查依据。

### 3.1 · inform · function

- Tool  `inform`（diagnosis.general, diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.description`
- Reason for Change  旧说明只说入队
- Actual Runtime Semantics  可主动分享相关异常或反证，消息号确认入队，不开关请求
- Validation  communication/tools.py，communication_v2

Old Description

```text
Queue a notification with note or references. A message ID confirms enqueueing,
not delivery. This neither opens nor closes a request. Use report to reply.
```

New Description

```text
Share task-relevant discoveries, anomalies or counterevidence, even outside your
assignment. Provide a note or references. A message ID confirms enqueueing, not delivery.
This neither opens nor closes a request. A report is the formal reply to a request.
```

### 3.2 · inform · note

- Tool  `inform`（diagnosis.general, diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.parameters.properties.note.description`
- Reason for Change  可选通知未说明用途
- Actual Runtime Semantics  说明发现与接收者的关联，单独 note 也可提交
- Validation  communication/tools.py，communication_runtime

Old Description

```text
Optional notification.
```

New Description

```text
Describe the finding and why it matters to the recipient.
```

### 3.3 · inform · references

- Tool  `inform`（diagnosis.general, diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.parameters.properties.references.description`
- Reason for Change  知识引用过泛
- Actual Runtime Semantics  message_pins 绑定当前交付对象，再逐项检查披露权限
- Validation  host/policy.py，communication/tools.py

Old Description

```text
Knowledge references to share.
```

New Description

```text
Current delivered Evidence IDs, topology IDs, Claim versions or Hypothesis versions authorized for the recipient.
```

### 3.4 · inspect_evidence · function

- Tool  `inspect_evidence`（diagnosis.general, diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.description`
- Reason for Change  避免把可引用当作正文驻留
- Actual Runtime Semantics  可恢复已获授权正文，投影可去重，历史正文无当前资格
- Validation  evidence_lifecycle，context_v02

Old Description

```text
Restore authorized E text when the index shows referenceable=false.
Index entries alone do not grant citation. HISTORICAL_ONLY cannot be cited as current.
```

New Description

```text
Restore original text for an authorized Evidence ID even if already referenceable.
If visible, the result may point to the observation instead. Check citation status.
Index entries alone do not grant citation. HISTORICAL_ONLY cannot be cited as current.
```

### 3.5 · record_claims · sources

- Tool  `record_claims`（diagnosis.verifier）
- Parameter Path  `function.parameters.$defs.ClaimProposal.properties.sources.description`
- Reason for Change  移除旧 span，补同批格式
- Actual Runtime Semantics  来源成为 GROUNDS，可解析命名的本批 Claim
- Validation  compile_cognition，cognition.pin

Old Description

```text
Delivered evidence, spans or grounded claims. Topology is neutral only.
```

New Description

```text
Current, delivered Evidence IDs (E1), Claim versions or topology node/edge IDs. Use local:name for claims named in this batch.
```

### 3.6 · record_claims · source

- Tool  `record_claims`（diagnosis.verifier）
- Parameter Path  `function.parameters.$defs.RelationProposal.properties.source.description`
- Reason for Change  区分显式链接的方向限制
- Actual Runtime Semantics  支持 local:x，拓扑不得直接 SUPPORTS 或 REFUTES
- Validation  cognition.link，communication_v2

Old Description

```text
Delivered evidence, spans or grounded claims. Topology is neutral only. For a claim named x in this batch use local:x.
```

New Description

```text
Current, delivered Evidence IDs (E1), Claim versions or topology node/edge IDs. Topology only for GROUNDS. Use local:x for a claim named x in this batch.
```

### 3.7 · record_hypotheses · function

- Tool  `record_hypotheses`（diagnosis.general）
- Parameter Path  `function.description`
- Reason for Change  澄清没有直接依据时也可立假设
- Actual Runtime Semantics  记录候选机制不等于结案，拒绝原子批次不留写入
- Validation  r2_incremental_hypothesis，连续修订

Old Description

```text
Record plausible, testable fault mechanisms for further investigation. A hypothesis
is a working explanation, not a final diagnosis, and may contain unresolved conditions.
Use the returned references for subsequent investigation, revision, and independent
verification. Sources may be incomplete. A rejected batch saves nothing.
```

New Description

```text
Record plausible, testable fault mechanisms for investigation. A hypothesis is a
working explanation, not a final diagnosis. Symptoms, domain knowledge or existing
findings can motivate it before direct supporting evidence is available.
Use returned references for investigation, revision and independent verification.
A rejected batch saves nothing.
```

### 3.8 · record_hypotheses · mechanism

- Tool  `record_hypotheses`（diagnosis.general）
- Parameter Path  `function.parameters.$defs.HypothesisProposal.properties.mechanism.description`
- Reason for Change  避免误以为须先锁定配置项
- Actual Runtime Semantics  机制可描述尚待验证的致障路径
- Validation  HypothesisProposal，连续修订

Old Description

```text
How the candidate fault could produce the symptoms.
```

New Description

```text
How the fault could cause the symptoms. The exact faulty configuration may still be unknown.
```

### 3.9 · record_hypotheses · sources

- Tool  `record_hypotheses`（diagnosis.general）
- Parameter Path  `function.parameters.$defs.HypothesisProposal.properties.sources.description`
- Reason for Change  替换过时引用并消除必填暗示
- Actual Runtime Semantics  可省略，提供时按当前交付与授权核验
- Validation  reasoning/tools.py，连续修订

Old Description

```text
Delivered evidence, spans or grounded claims. Topology is neutral only.
```

New Description

```text
Current, delivered Evidence IDs (E1), Claim versions or topology node/edge IDs. Cite authorized sources if available. Omit if none yet.
```

### 3.10 · report · function

- Tool  `report`（diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.description`
- Reason for Change  保留未决条件
- Actual Runtime Semantics  独立评估后可报告不确定性，拒绝不关闭开放请求
- Validation  tool_corrections，communication_v2

Old Description

```text
Reply to a delivered open request. Acceptance closes that request and returns
a message ID. Rejection leaves an open request unresolved. For HVA, assess
the requested version independently. Use inform for separate findings.
```

New Description

```text
Reply to a delivered open request with findings. HVA assesses the requested
hypothesis version independently. Preserve unresolved conditions without forcing
a definitive judgment. Acceptance closes the request and returns a message ID.
Rejection leaves an open request unresolved. Use inform for separate findings.
```

### 3.11 · report · coverage

- Tool  `report`（diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.parameters.properties.coverage.description`
- Reason for Change  避免把评估范围当置信度或设备覆盖
- Actual Runtime Semantics  完整或局部只针对指定机制，与 verdict 分开
- Validation  host/report_authority.py

Old Description

```text
Required for HVA. Omit for Scoping. Scope of assessment, not confidence. FULL_MECHANISM means the entire requested mechanism was assessed. PARTIAL means only some premises or causal links were assessed.
```

New Description

```text
Required for HVA. Omit for Scoping. Scope concerns the requested mechanism, independent of confidence or device coverage. FULL_MECHANISM means the entire requested mechanism was assessed. PARTIAL means only some premises or causal links were assessed.
```

### 3.12 · report · reason

- Tool  `report`（diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.parameters.properties.reason.description`
- Reason for Change  说明解释需对应实际发现
- Actual Runtime Semantics  HVA 必须解释，Scoping 无拓扑引用时需说明
- Validation  communication/tools.py，tool_corrections

Old Description

```text
Required for HVA. Explain the judgment, counterevidence, material limitations and unresolved causal conditions. Required for Scoping when no topology references are supplied.
```

New Description

```text
Required for HVA. Explain findings and grounds, including support, counterevidence, material limitations and unresolved causal conditions. Required for Scoping when no topology references are supplied.
```

### 3.13 · report · references

- Tool  `report`（diagnosis.scoping, diagnosis.verifier）
- Parameter Path  `function.parameters.properties.references.description`
- Reason for Change  明确 Claim 版本
- Actual Runtime Semantics  HVA 使用不同的当前有依据版本，UNDETERMINED 可无 Claim，Scoping 规则不变
- Validation  validate_report，communication_v2

Old Description

```text
At either coverage, HVA cites distinct, delivered, current grounded Claims. At least one is required unless the verdict is UNDETERMINED. For Scoping, cite only current, delivered topology node or edge IDs authorized for sharing. Do not cite Evidence IDs. If no such topology IDs are available, omit references and describe findings or limitations in reason.
```

New Description

```text
At either coverage, HVA cites distinct, delivered, current grounded Claim versions. At least one is required unless the verdict is UNDETERMINED. For Scoping, cite only current, delivered topology node or edge IDs authorized for sharing. Do not cite Evidence IDs. If no such topology IDs are available, omit references and describe findings or limitations in reason.
```

### 3.14 · request · function

- Tool  `request`（diagnosis.general）
- Parameter Path  `function.description`
- Reason for Change  补回反证与未决条件
- Actual Runtime Semantics  允许缺直接证据或有竞争解释，HVA 独立调查单版本，等价开放请求复用
- Validation  communication_v2，r2_incremental_hypothesis

Old Description

```text
Open a request for a reply from Scoping or independent verification by HVA.
Returns an open ID and delivery status. Equivalent open requests are reused.
For reassessment, identify the disputed relation and leave independent judgment open.
```

New Description

```text
Request physical topology exploration from Scoping or independent investigation
of one hypothesis version by HVA, even without direct evidence or with competing
explanations. HVA examines support, counterevidence and unresolved causal conditions.
Returns an open ID and delivery status. Equivalent open requests are reused.
For reassessment, identify the disputed relation and leave independent judgment open.
```

### 3.15 · request · function

- Tool  `request`（diagnosis.verifier）
- Parameter Path  `function.description`
- Reason for Change  明确补探场景及回执
- Actual Runtime Semantics  仅向 Scoping 请求，返回开放请求标识和交付状态
- Validation  host/tools.action_tools，HVA 入站菜单

Old Description

```text
Request physical topology exploration from Scoping. Provide targets or instruction. The reply closes the request.
```

New Description

```text
Request physical topology exploration from Scoping when gaps or uncertainty affect your investigation. Provide targets or instruction. Returns an open request ID and delivery status.
```

### 3.16 · request · hypothesis

- Tool  `request`（diagnosis.general）
- Parameter Path  `function.parameters.properties.hypothesis.description`
- Reason for Change  不确定性已上移到函数
- Actual Runtime Semantics  对 HVA 仍须一个当前已交付可共享版本，向 Scoping 省略
- Validation  GDA 与 HVA 参数覆盖对照

Old Description

```text
For HVA, provide exactly one current, delivered hypothesis reference authorized for sharing. Use the versioned reference returned by record_hypotheses or revise_hypothesis. The hypothesis may still be uncertain or partially supported. Do not construct a reference from a mechanism description. Omit for Scoping.
```

New Description

```text
For HVA, provide exactly one current, delivered hypothesis reference authorized for sharing. Use the versioned reference returned by record_hypotheses or revise_hypothesis. Do not construct a reference from a mechanism description. Omit for Scoping.
```

### 3.17 · request · references

- Tool  `request`（diagnosis.general, diagnosis.verifier）
- Parameter Path  `function.parameters.properties.references.description`
- Reason for Change  避免把观察内容误当 O 号
- Actual Runtime Semantics  分享 E 号，可含冲突发现，接收方可独立补查
- Validation  communication/tools.py，communication_v2

Old Description

```text
Optional delivered Evidence IDs relevant to the investigation. Share useful observations, including conflicting evidence when relevant. The recipient can independently obtain additional evidence.
```

New Description

```text
Share relevant delivered Evidence IDs, including conflicting findings when available. The recipient can independently obtain more evidence.
```

### 3.18 · revise_hypothesis · function

- Tool  `revise_hypothesis`（diagnosis.general）
- Parameter Path  `function.description`
- Reason for Change  原说明未交代升版条件
- Actual Runtime Semantics  机制或设备集合变化升版，已有报告保持原绑定
- Validation  reasoning/cognition.py，连续修订

Old Description

```text
Revise when new findings change the mechanism, scope or grounds. Omit
unchanged fields. Use the returned version. Reports apply only to their
exact version. Success identifies the current version and applicable reports.
```

New Description

```text
Revise when new findings change the mechanism, scope or grounds. Only changes
to the mechanism or device set create a new version. Supply at least one edit.
Omit unchanged fields instead of using null. Use the returned version and
applicable reports. Reports apply only to their exact version.
```

### 3.19 · revise_hypothesis · mechanism

- Tool  `revise_hypothesis`（diagnosis.general）
- Parameter Path  `function.parameters.properties.mechanism.description`
- Reason for Change  补省略含义
- Actual Runtime Semantics  省略保留机制，显式 null 拒绝
- Validation  ReviseHypothesis.not_null，连续修订

Old Description

```text
How the candidate fault could produce the symptoms.
```

New Description

```text
Revised explanation of how the fault causes the symptoms. Omit to preserve.
```

### 3.20 · revise_hypothesis · rationale

- Tool  `revise_hypothesis`（diagnosis.general）
- Parameter Path  `function.parameters.properties.rationale.description`
- Reason for Change  原文未说明跨版本行为
- Actual Runtime Semantics  同版本取最近解释，新版本不继承
- Validation  graph.explanation，连续修订

Old Description

```text
Why this mechanism is plausible and what remains uncertain.
```

New Description

```text
Plausibility and uncertainties. Omission preserves this only within the same version.
```

### 3.21 · revise_hypothesis · sources

- Tool  `revise_hypothesis`（diagnosis.general）
- Parameter Path  `function.parameters.properties.sources.description`
- Reason for Change  去掉旧 span，区分追加与清空
- Actual Runtime Semantics  向结果版本加依据，省略与空数组均不增加，旧边不迁移
- Validation  compile_cognition，连续修订

Old Description

```text
Delivered evidence, spans or grounded claims. Topology is neutral only.
```

New Description

```text
Current, delivered Evidence IDs (E1), Claim versions or topology node/edge IDs. Add grounds to the resulting version. Omission or [] adds nothing. Existing links stay with their original versions.
```

## 4. 引用契约与编辑边界

下表在改文案前沿解析器与消费者核对。字段指模型输入，来源列不适用于关系目标。路径均相对 src/anthill。

|字段|E ID|O ID|Claim 版本|Topology|旧 span|其他|
|---|---|---|---|---|---|---|
|record_topology.sources|有效 E|唯一 E|否|否|否|未决项附说明可用 task:question|
|correct_topology.sources|有效 E|唯一 E|否|否|否|替换须给来源，撤回可省，未决同上|
|record_hypotheses.hypotheses[].sources|有效 E|否|当前 C|中性|否|可省|
|revise_hypothesis.sources|有效 E|否|当前 C|中性|否|追加|
|record_claims.claims[].sources|有效 E|否|当前 C|中性|否|本批 local:name|
|record_claims.relations[].source|有效 E|否|当前 C|仅 GROUNDS|否|本批 local:name|
|save_diagnosis.sources|有效 E|否|有依据的当前 C|否|否|按模式校验|
|save_diagnosis.locations[].sources|有效 E|否|有依据的当前 C|否|否|须支撑对应设备定位|

- **拓扑**。有效 E 指获准、已交付且当前仍可核验的证据。唯一 E 要求 O 号对应的已交付合法候选恰好一个，不能据 O 号推测区间。见 `topology/proposals.py`、`topology/tools.py`、`evidence/anchors.py:98`。task:question 限 basis=unresolved 且有 note。受限菜单不指导调用隐藏原文工具。
- **认知**。当前 C 指本任务已交付且版本相符的 Claim，推荐精确版本。短引用仍受唯一性和当前性约束。local:name 只在本批新命名 Claim 中解析。拓扑须能唯一绑定已交付且有效的节点或边版本，只形成中性 GROUNDS。sources 自动建立依据边，显式方向关系还需理由。Hypothesis 可以是获派关系目标，不能作为这些来源。见 `reasoning/proposals.py:_edit/compile_cognition`、`reasoning/tools.py:83–137`、`contracts/references.py:60–87`、`reasoning/cognition.py:113–214`、`reasoning/graph.py:153–194`。图写入不替代后续证据链审查。
- **结果**。R7 的两处字段只接收 E 号或精确且有依据的当前 Claim 版本。设备还需相符的材料与故障类型。见 `reasoning/result_proposals.py:36–46,192–201`、`agents/general_diagnosis/terminal.py`、`case/provenance.py:40–130`、`reasoning/provenance.py`、`host/results.py`。Location.sources 序列化为 references 后构造内部 FaultLocation。`case/result.py:37–39` 的 stdout spans 旧说明未进入模型菜单，保留内部契约，若将来公开该模型需另审。所有最终描述中仅 read_observation.observation 用 span 排除错误输入，未清理合法的片段概念。
- **通信**。request.references 分享 E，targets 聚焦拓扑且不划定权限。HVA 绑定一个版本，自主选方法。正式报告的 coverage 只度量机制评估范围，verdict 判断已评部分。离线实测 FULL_MECHANISM + UNDETERMINED 附 reason、无 Claim 能关闭请求，不能当作完整支持。其他 verdict 仍需有效 Claim。Scoping 给拓扑引用或解释，不承担 HVA 字段。依据 `communication/tools.py`、`host/policy.py:message_pins`、`host/report_authority.py:31–102,145`。INFORM 还受接收方披露权限约束。

### 修订的实际编辑规则

`ReviseHypothesis.require_edit` 要求 ref 外至少一个显式编辑字段。显式 null 拒绝。编译时 exclude_unset 保留省略与空列表的区别，执行时逐项决定效果。

|提交|效果|
|---|---|
|省略 mechanism 或 fault_targets|沿用相应原值，设备按集合去重排序，[] 清除设备|
|变更机制或设备集合|任一实质变化升一次版本，相同值不升版|
|仅 rationale|不升版。同版本读最后一次解释，省略沿用该版本解释。新版本省略则无解释|
|省略 sources 或 sources=[]|均无新增边，均不清空。仅 ref 拒绝，仅附 [] 可接受但无变化|
|显式新来源|追加至结果版本，按边身份去重。单改来源不升版。旧边仍绑定旧端点，不复制到新版本|
|已有 REPORT|精确版本绑定，不自动证明新版。仍有效材料可复用，无须由版本变化推导强制重读|

依据 `reasoning/proposals.py:152–188,222–239`、`reasoning/cognition.py:119–150`、`reasoning/graph.py:95–108,153–194`、`tests/integration/test_runtime_evaluation.py:323–355`。独立离线请求序列为无来源创建、加 E1、空来源、改理由、改机制、再加 E1、改机制并给空来源、清设备。返回版本依次为 1、1、1、1、2、2、3、4。回放确认仅版本 1、2 各有一条依据边，仅版本 1 有更新后的解释。

## 5. record_evidence 窗口释放专项核查（只读）

**结论**　成功摘录同时结束提交者对该观测先前窗口的可见期。这是设计中已有的职责耦合，可能增加跨功能调查的恢复成本。本轮保留。

路径为 `evidence/tools.py:239–304` 校验授权、时效和归档，核算资源，解析行范围并 register_span，再由 `context/history.py:341–371,438–485` 在构造请求时扫描 EXECUTED 结果，折叠先前窗口并保留定位信息。交付凭据由 `host/history.py:confirm_delivery` 管理。

|核查点|实际行为|
|---|---|
|1. 是否全部释放|匹配该 O 号的先前 window 全部退出。先处理选择，再纳入同一模型响应的新读取，因此不折叠尚未展示的同批新读|
|2. 释放对象|仅本人历史投影中的原文窗口。保留调用历史、定位和证据锚点，不删除原始事件或归档|
|3. 小片段|即使只选 120–135 行，其他行也不因属于同一 O 而继续展示。独立 E 或其他可见副本另计|
|4. 容量|选择触发 SCP，无须达到容量上限。CONTEXT_LIMIT 和 REPLACED 是其他原因|
|5. 归档|原有捕获字节不变，曾截断的采集仍不完整|
|6. 恢复|权限、时效、能力和预算允许时按 restore 用 read_observation 指定 O 与范围。已有 E 可 inspect_evidence|
|7. 空与非空|[] 同样触发，不生成 E，也不证明缺失。重复选段返回 UNCHANGED 时只要执行成功也触发。拒绝不触发|
|8. 其他 Agent|按 actor 投影，不关闭其他人的窗口。共享池新增记录不直接赋予他人引用资格|
|9. 设计|与 SCP v2 选段保留及 Context v0.2 一致，见 docs/core_design 下 1. Anthill_Evidence_Pool_Design.md 第 89 行、Anthill_Context_Management_Design.md 第 152 行、Anthill_Context_Projection_Strategy.md 第 215 行|

**NAT 后查 ACL**　只摘录 NAT 后，先前 O1 的 ACL、OSPF、VRRP 窗口同样折叠。若无其他可见副本且需要核对 ACL 原文，可按全局行或半开字节范围恢复，不必再发设备命令。仅传 O 号用于未见内容，不能保证恢复已看过的指定范围。成功选段即使为空也有访问及归档扫描开销。恢复命中窗口缓存仍消耗访问额度，未命中按实际扫描及新增原文字节结算，已计量区间不重复计入新字节。详见 `evidence/tools.py:329–549`、`evidence/windows.py`。建议另行比较小选段后重复恢复的频率、费用和上下文节省，再决定是否解耦。未改释放策略。

**D5 正文和资格**　索引命中只说明记录存在。referenceable=true 不阻止 inspect，正文已折叠时也可恢复。执行层读取并核对片段，投影遇到同流可见窗口完整覆盖时可用 text_in_observation=true 代替重复正文，容量受限还可能只保留入口。时效失效且本人曾有交付凭据、归档仍获授权时可返回 HISTORICAL_ONLY，current_citation=false，不生成当前 material_ref。未满足历史条件则拒绝。当前材料仍需真实交付确认才可取得相应凭据，调用本身不绕过权限或刷新过期证据。参见上述执行链及 `tests/integration/test_context_v02.py:243–251`。

## 6. SDK Schema 验收

在基线和最终版本使用相同离线场景，从 httpx.MockTransport 读取 SDK 已序列化的请求体，按最后一条上下文和实际菜单分组。导出的 JSON 顶层键为角色/状态/命令能力/原文能力，值直接是完整 tools 数组，无需拼接。ordinary 为当轮无入站或出站，含 HVA 完成答复后的合法轮次。inbound、outbound 表示活动入站、出站，forced 为强制移交。catalog 为静态目录，refresh 有刷新字段，no-cli 无 CLI。raw 表示开放原文工具，restricted 表示关闭。覆盖实际观测组合，不声称枚举所有状态笛卡尔积。

两侧各 20 组，同组未出现菜单冲突。比较全部键及有序数组，递归仅去掉 description，结构深比较完全相等，描述路径集也相等。含工具名、顺序、required、枚举、类型、正则、数组限制、默认值、嵌套 $defs 和 $ref。21 处差异均已列于第 3 节。以下为复核算法，before 和 after 分别是两次请求分组。

```python
def strip(x):
    if isinstance(x, dict):
        return {k: strip(v) for k, v in x.items() if k != "description"}
    if isinstance(x, list):
        return [strip(v) for v in x]
    return x

assert strip(before) == strip(after)
```

两侧结构 SHA-256 均为 `1be07926234b01b3bdbe984adf2b97a98b10be469070bf4ab147303f49f6a1df`。计算时按键排序，使用 Python json.dumps 默认 ASCII 转义与紧凑分隔符。表中为单组摘要前 16 位。字节列另按紧凑 UTF-8 的 tools 数组计算，含描述，不含消息。

|SDK 状态|工具数|原字节|现字节|增量|共同结构摘要|
|---|---:|---:|---:|---:|---|
|diagnosis.general/ordinary/catalog/raw|18|20513|21264|751|d85e7f206c7903de|
|diagnosis.general/ordinary/no-cli/raw|16|18778|19529|751|78f881279ea77acb|
|diagnosis.general/ordinary/no-cli/restricted|11|14474|15125|651|08dc942682b6edd7|
|diagnosis.general/ordinary/refresh/raw|17|20062|20813|751|38f68ed03ea113fc|
|diagnosis.general/ordinary/refresh/restricted|12|15627|16278|651|84d8b83833679576|
|diagnosis.general/outbound/catalog/raw|19|20998|21749|751|c51f6895b39e605f|
|diagnosis.general/outbound/no-cli/raw|17|19263|20014|751|1ea2637fe4793a63|
|diagnosis.scoping/forced/no-cli/handoff-only|1|762|762|0|cee0a5677d5509fa|
|diagnosis.scoping/inbound/catalog/raw|15|16273|16767|494|2ea45f809107d98d|
|diagnosis.scoping/inbound/no-cli/raw|13|14775|15269|494|821e5b10d1e9969e|
|diagnosis.scoping/ordinary/catalog/raw|15|15072|15390|318|11ca1736a3b22d31|
|diagnosis.scoping/ordinary/no-cli/raw|13|13574|13892|318|63046e6687da2cd5|
|diagnosis.scoping/ordinary/no-cli/restricted|8|9215|9433|218|8cc56f93991bf879|
|diagnosis.scoping/ordinary/refresh/raw|14|14621|14939|318|364bff207a780f58|
|diagnosis.scoping/ordinary/refresh/restricted|9|10131|10349|218|8d42dda7b54499ea|
|diagnosis.verifier/inbound/catalog/raw|16|16165|16762|597|49ba2c27240d6ef2|
|diagnosis.verifier/inbound/no-cli/raw|14|14430|15027|597|884faa517312deb7|
|diagnosis.verifier/inbound/refresh/raw|15|15714|16311|597|1b5f21225ac6c24e|
|diagnosis.verifier/inbound/refresh/restricted|10|11279|11776|497|b2cd9ccec617422f|
|diagnosis.verifier/ordinary/catalog/raw|15|14203|14624|421|d036c775f1fe60f7|

R6 受限菜单无原文工具调用指引。受限 read_cli 仅状态和元数据，拓扑来源按能力改写。Scoping 无 request，强制轮只有 handoff。GDA 无 handoff，开放出站时可取消。HVA request 只指向 Scoping。report 在待回复菜单出现，inform 对正式答复的说明仅区分概念。检查所有最终文案，未发现旧 span 正向指引、断裂拼接或越权操作指令。R7 结果字段逐字未变。

## 7. 测试结果及遗留事项

使用仓库虚拟环境、离线响应和临时 SQLite。未付费调用模型，未读取真实设备。各组有重叠，不相加。

|验证|通过|失败|跳过|
|---|---:|---:|---:|
|基线独立工作树全仓|1406|22|31|
|最终全仓|1406|22|31|
|指定八模块|94|0|0|
|Context 四模块|84|0|0|
|SDK 捕获，基线及最终各一次|62|0|0|
|额外连续修订、完整范围未定报告|2|0|0|

- 全仓使用 `.venv/bin/python -m pytest -q -rsf`，两侧隔离 basetemp，使用同一套本地 CTBench 数据。定向范围为 tests/integration 下 test_agent_tool_interface_consolidation、test_tool_corrections、test_communication_v2、test_communication_runtime、test_evidence_lifecycle、test_result_feedback、test_runtime_domain_tools、test_r2_incremental_hypothesis。Context 为 test_context_v02、second_pass、third_pass、fourth_pass 四个同前缀模块。
- SDK 捕获复用 test_agent_tool_interface_consolidation、test_communication_v2、test_tool_corrections、test_topology_scan_accounting，补充禁原文条件下 GDA 发起请求、HVA 答复的离线场景。捕获及额外验证脚本置于仓库外，未改变既有测试或预期。
- FAILED 和 SKIPPED 行逐行相同。106 行 pytest 错误正文归一化内存地址、随机假设引用后相同。既有失败为 Prompt 断言 8、旧 GDA 写 Claim 假设 3、SQLite 25 与 33 不兼容 6、旧 span 3、HTML SVG 1、SDK 窗口 1。28 项因缺少本地轨迹或私有材料跳过，3 项缺 Playwright。仅证明本次差异未新增所测失败。
- 容量仍有风险。单次菜单最多增加 751 字节。test_q1_context_retention.py 的 test_sdk_body_limit_folds_only_before_transport 在 60,000 字节上限下两侧均期望 window:O1:0:7800，实际 window:O1:0:3900。其他贴近上限的请求仍可能提前折叠。本轮未调算法、阈值或测试。
- 后续待确认项包括窗口释放与证据选段是否解耦、边界测试预期、历史夹具和内部旧说明。未据此扩大改动范围。离线验收未衡量真实模型误用率。

**专项验收 10/10**　D1 零依据创建、D2 独立调查、D3 未定报告、D4 主动发现、D5 恢复与资格、D6 编辑规则、D7 引用矩阵、D8 全菜单审查、兼容性、两份交付物均完成。全仓遗留问题仍待独立评估。
