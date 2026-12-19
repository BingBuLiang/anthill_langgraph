# Anthill Diagnostic Ledger · W3 Coding Agent 实施提示词

你是 Anthill 仓库的高级软件工程师。W0–W1 的 Task 级 Diagnostic Ledger 及 W2 的通信与独立发现已完成阶段验收，W09 已取消。现在实现 **W3：Diagnostic Ledger Context Projection 与跨 HVA 的实际知识交付**。

请实际修改源码、运行离线测试、捕获真实 SDK 请求并形成独立验收报告。不要仅提供分析建议，不提前实施 W4、W5 或 P4。本轮结束后停止等待审查。

## 1. 设计依据和基线

先读取 AGENTS.md、当前源码及以下仓库设计与验收文档（实际文件位置以源码为准）：

- Anthill_Diagnostic_Ledger_Design.md v1.0，重点 §5.3、§6、§7、§9、§10、§12–14。
- Anthill_Diagnostic_Workflow_Adaptation_Design.md v1.0，重点 §4.3、§6.4、§7、§10–12。
- Anthill_Multi_Agent_Architecture_Design.md v1.1。
- 当前 Context v0.2、Context Projection Strategy、SCP v2 设计及最终验收。
- Anthill_Diagnostic_Ledger_W0_W1_Acceptance.md 与 Anthill_Diagnostic_Ledger_W2_Acceptance.md。
- Evidence/Observation Residency 解耦及 R8 公开身份投影验收。

**权限基线以 W2 修正提交 18d2b669 为准，覆盖旧设计中的 W09 和旧验收报告中的相关预期。** GDA 记录 Evidence，构建、调查和修订 Hypothesis，引用已合法交付的 HVA Claim，维护 Diagnostic Ledger。HVA 拆解和验证具体命题，创建和修订自己的 Claim。GDA 不创建或修订 Claim，不能把引用他人认识当作独立验证。

除通信工具由 Host 按协议和运行状态提供外，所有工具均由角色配置显式声明。执行层检查当前实例的有效工具集合。不得在执行层或工具内按角色名称另行授权，保留任务、所有权、委托、版本与交付检查。W3 不改变工具授权。

示意的 JSON、ID、路径不是必须照搬的实现。按照现有实际生产消费者、序列化、预算和权限边界最小修改。

| 项目              | 已记录基线                                                   |
| ----------------- | ------------------------------------------------------------ |
| W1 实现           | d635abe3                                                     |
| W2 开始 HEAD      | 60242c73（含 W1 及验收报告）                                 |
| W2 分支           | codex/diagnostic-ledger-w2                                   |
| W2 核查提交       | 70c827e2                                                     |
| W2 原始代码与测试 | 74106160                                                     |
| W2 取消 W09       | 18d2b669，基于 e94d4340 的 W2 验收记录 |
| W2 修正后全仓离线 | 1439 passed、19 failed、31 skipped                           |
| W2 / W1 专项      | 7 passed / 10 passed                                         |
| W2 关联专项       | 修正后相关复测 106 passed，含 W1/W2 专项                                  |
| SQLite            | Schema 34                                                    |
| GDA 工具          | 保留 update_ledger，允许引用 HVA Claim，无 record_claims |
| HVA               | 保持独立发现、正式报告、稳定 Hypothesis affinity             |
| W2 GDA tool bytes | 同场景紧凑 JSON 22,624 bytes，较原 W2 减少 1,318 bytes                                    |

修正后的 W2 已验证 GDA 引用 HVA1 的 C2 构建 H2，HVA2 的 SDK 输入中出现 C2 精确版本，B/D 各一次模拟 CLI 读取；这不证明 HVA2 已经接收 HVA1 的 E2 正文或全部相关 Claim，也不等于 W3 已完成。

核实实际 HEAD、工作树及 W1/W2 ancestry。若尚未合并，从包含 18d2b669 及修正后 W2 验收报告的分支建立 W3 分支或记录延续关系；若已合法合并，从确含等价变更的最新基线继续。不要回退、丢弃用户更改、自动合并或推送。先运行 W3 实际修改前的离线基线并记录失败及跳过。

W2 已通过阶段验收，不再安排一轮 W2 权限整改。**唯一要带入 W3 的专项收尾核查**：test_sdk_body_limit_folds_only_before_transport 存在既有历史窗口长度失败。先判断是旧固定样本/断言不适用，还是真实生产请求超限、错误容量退出或交付不正确。若违反现行生产不变量，W3 必须最小修复；若仅为历史断言且与 W3 无关，保留并说明证据。不得直接跳过、放宽断言或提高生产上限。其余历史失败、旧 Schema 25 归档、静态检查存量、SVG、缺失私有材料等不扩大处理范围。

W2 的角色配置指纹变化导致旧运行中的三个角色均受 RECOVERY_ROLE_CHANGED 保护，是既有版本边界。不为 W3 绕过指纹、静默迁移旧 Case 或回填历史账本。

## 2. 本轮目标与非目标

仅实现两项：

A. **GDA 真正看到诊断覆盖账本。** 每轮实际 SDK 请求中的当前 Task Context 包含紧凑、真实、任务隔离的当前账本视图。一个 RCA 已经得到充分依据、报告已完成或历史被折叠后，待查的其他功能和设备仍然明确可见。HVA 仅按需看到授权的相关概要。

B. **HVA 真正获得可用于独立验证的共享知识。** 不同 HVA 不共享私人交互历史，但能复用授权的 Task Claim 和 Case Evidence。接收验证 REQUEST 后，能取得原始故障及业务约束、精确目标 Hypothesis、具体请求问题、相关 Claim 内容/来源以及必要 Evidence 正文或清楚的合法恢复入口。

保持权威及职责：

- SQLite Task Ledger 是调查状态唯一权威。投影仅是读视图，不再存一份账本。
- Case Topology/Evidence 共享；E–C–H Graph 与 Ledger 按 Task 隔离；每个 Agent 的 Workspace、Native History、实际交付回执及驻留状态独立。
- GDA 为当前任务唯一语义写入者；HVA、Scoping 不写账本；Host 不根据观测、消息、Hypothesis 状态推导完成。
- 账本不是设备读取白名单；GDA/HVA/Scoping 的合法读取权限仍由现有任务及授权决定。
- Host 只按可信身份、明确引用、现有图关联、有效性和预算做确定性投影，不理解网络配置语义，不选择根因。

不做：

- W4 的结案软提醒、终态快照、新 Result/FINISH 账本覆盖限制。
- W5 完整角色 System Prompt 重写、方法论调整及后续真实模型对照实验。
- P4 多 GDA 分派或跨任务汇总。
- 新 query_ledger、search_ledger、restore_ledger、finish_feature 工具。
- 新知识池、Context Engine、向量索引、网络配置 parser、自动协议分类、LLM 摘要、全图全原文广播。
- 改变模型容量、预算、授权、凭据、原文驻留机制、独立验证准入或通信原语。
- 恢复 record_evidence(line_ranges=[]) 的窗口释放语义，或将 Claim、Ledger、REPORT、INFORM 变成原文淘汰信号。

## 3. W3-A：实际消费者核查

定位正式生产调用链，不从猜测的文件结构批量修改。

| 领域          | 可能入口（实际路径以源码为准）                               | 必须查清                                                    |
| ------------- | ------------------------------------------------------------ | ----------------------------------------------------------- |
| 账本          | case/ledger.py、DomainTransaction、sqlite_store              | 权威读取、已提交状态、Task 隔离、稳定排序                   |
| 身份          | host/dispatch、host/policy、instances、diagnostic_tasks      | 根 GDA 精确 owner、非根任务、HVA 活动请求、不能仅按角色判定 |
| 投影          | context/projection.py、context/cognition.py、host/loop.py    | Task Context 如何构建并进入最终 SDK 请求                    |
| 消息          | communication/tools.py、messages.py、host/history.py、policy.message_pins | 正式 REQUEST/pins、H 精确版本、INFORM/REPORT 的真实交付     |
| 图与 Evidence | reasoning/graph、evidence/sources、context/cognition         | Claim 正文、来源链、历史版本、授权与合法恢复                |
| 交付          | host/history.material_delivered、delivery_receipt、checkpoint | ID/索引、正文、计划投影、最终交付、引用准入；何时产生回执   |
| 容量          | context/checkpoint.py、已有投影裁剪、SDK 请求体测量          | 新增字段计入预算的位置、合法容量退出、T0–T4                 |
| 恢复          | action journal、history、SQLite、Agent.load、inspect/restore | 重启、折叠、重放后的账本和回执一致性                        |

修改前形成保留/最小修改/待决策矩阵，捕获 W2 基线的 GDA 与 HVA2 真实 SDK 脱敏输入，明确缺失和已满足内容。已满足的机制不重复实现。

## 4. W3-B：Ledger Context Projection

### 4.1 权威读取与作用域

每轮从现有任务账本的已提交状态构造视图，不从 GDA 历史、旧 Context 或 E–C–H Graph 反推当前状态。

- W1 的扁平行、双条件唯一键、五字段及更新语义不改；分组只是视图。
- Key、Case、Task 与当前实例身份由 Host 从可信执行上下文解析。根任务精确 owner、当前负责人及任务边界不变。
- GDA 获取其依法负责的 Task 账本，其他 Task 的同名设备、feature、H/C 不串读；不得仅按 role 或设备名过滤。
- HVA 只在当前 Task 和有关验证范围有权得到必要概要。没有相关活动委托、无法确定关联或未授权时，不自动广播全部账本。
- Scoping 不投影 Ledger。HVA 不得通过投影获得账本写权或额外设备读取权。
- 空账本或初始故障域未知必须如实表达；零行不等于全部调查完成；不能自动取整个 Topology Pool 生成候选。
- 合法 update_ledger 提交后，下一实际轮次以最新当前权威读取，包含重开、显式清除 refs/note。只读投影不能改变语义状态。

### 4.2 公开视图形状

在现行 Task Context 中增加紧凑的账本区域，建议语义名称 diagnostic_ledger；若实际命名风格已有合适方案，按当前结构适配，不新增重复区块。

以 device 分组，设备级 feature=null 的状态必须可辨认，功能名称原样显示。只展示必要 device、feature、status、合法精确 refs 及简洁 note；不复制原始 Observation、Evidence、Claim/Hypothesis 或 REPORT 正文。

示意，不是要求固定具体 JSON：

```text
Diagnostic coverage
B [INVESTIGATING]
  Security Policy: INVESTIGATED
  NAT: PENDING
  Routing: UNRESOLVED (return path unknown)
  PBR: INVESTIGATING (hyp:<actual version_ref>)
C [PENDING]
D [IRRELEVANT]
```

真实引用必须是模型可合法使用的精确格式，不用示意 H1/C1 替代 version_ref，不泄露内部 handle、SQL 主键或内部状态对象。沿用现有 Context JSON/结构化形式；不每轮重复大段账本教程或 Schema。

### 4.3 展示优先级

1. 设备级状态是基本骨架，优先完整可见。
2. PENDING、INVESTIGATING、UNRESOLVED 功能优先显示真实 device + feature + status，重要说明及合法 refs 尽可能保留。
3. INVESTIGATED、IRRELEVANT 功能容量不足时可以压缩为概要；容量充足时不无理由隐藏。
4. 设备级 INVESTIGATED 不代表所有子功能完成，仍须展示下属待查、调查中、无法判断的功能。
5. 认知变化后 GDA 可以重开：下一轮实际展示真实新状态。
6. 不把调查状态转化为正常/异常判定，不计算运行时故障数量、覆盖率评分或「已完整诊断」标识。
7. 不重复逐条呈现其他上下文已完整提供的正文。省略只是投影取舍，不是状态变化。

### 4.4 容量不足时如何处理

存在 Ledger 后，实际请求可能变长，必须复用当前 Context v0.2 的 byte measurement、投影、裁剪、折叠与合法退出机制。禁止再建一套账本专属容量管理器，禁止新增生产容量阈值、提高上限或随意重排 T0–T4。

按以下目标顺序适配实际实现：

- 正常容量：优先完整设备和功能状态，提供有效 refs 与必要 note。
- 容量吃紧：优先压缩已完成/无关项详情和重复信息、非必要注释；保留设备骨架与未完成对象。
- 若仍不足：明确标注被省略类别、范围及机械数量（不是诊断评分），不得将部分列表标为完整，不得无提示丢失重要未完成项。
- 如果连必要设备骨架、关键活动委托和最小必要任务信息都不能合法容纳，使用现有不足/退出处理，不得发超限请求或无声隐藏关键任务。
- 原始行始终完整留在 SQLite；投影中省略/截短 note 或 refs 不回写权威，不构造新事实，不使用截断引用参与授权。
- 相同输入尽量稳定排序与确定性行为；不随机轮换隐藏待查项，不依赖历史自然语言重建，不新增查询账本工具。
- 最终真实 SDK request 必须包含所有新增内容的预算计量；禁止先通过 preflight 再附加未计入的 Ledger。
- 若既有容量处理无法承载真实 omission 表达，最小适配，记录具体冲突及选择。硬容量优先，不能为了形式上的完整视图突破现行限制。

### 4.5 历史引用与权限

Ledger.refs 是关联认识，不是交付凭证、授权来源或自动 Graph 关系。

- 当前有效且有合法权限的引用正常展示。
- 已关联的旧 C/H 版本、失效 E 保留原历史 association。投影可确定历史/不可用时明确区分，绝不自动升级到新版本、重新获得授权或视作当前有效证明。
- 不通过 Ledger 扩展图来源、证据可引用权或 delivery receipts，不从另一 Task 解析同名 C/H。
- note 为自由文本；向 HVA 提供必要概要时，不借整份 note 或未授权引用绕过现有知识边界。无法确认可披露的说明就保守只展示有关调查状态，不建语义脱敏或自动解析系统。
- 公开身份保持 R8 已验收契约，不输出内部实例标识或用公开角色代替精确实例授权。

### 4.6 HVA 按需视图

从已授权活动 REQUEST 的显式 target/pins、现有 H/Claim/Evidence 的结构化关联及合法设备引用，确定有关设备及功能。能够机械确定 feature 时展示相关条目；不能确定时可仅提供相关设备级概要或确有关联的条目。不扫描配置关键词、不解析自由文本来扩大权限、不把 feature 变为 HVA 的实例绑定粒度。

Ledger 不是新委托、完成条件或读取白名单。HVA 如需调查未登记 F，仍可按当前合法授权直接读取；需要未知拓扑时走 REQUEST Scoping。只有 GDA 决定是否登记 F。

## 5. W3-C：跨 HVA 实际知识交付

### 5.1 HVA 真正需要获得的最小信息

对 HVA2 第一次验证独立 H2 的真实 SDK 请求，以及同一 HVA 后续接受修订 H 版本时的实际请求，检查：

| 内容      | 要求                                                         |
| --------- | ------------------------------------------------------------ |
| 原始问题  | 原始故障现象、任务语义、必要业务及故障归属约束；不能只有委托短句 |
| 当前委托  | 当前活动 REQUEST 的验证问题与合法 request 信息               |
| 精确目标  | 当前委托指向的 Hypothesis statement 和精确版本，不静默替换为最新版 |
| 相关命题  | 授权且明确关联的 Claim 内容、准确版本和已有依据，不只有 ID   |
| 证据材料  | 实际合法交付的必要 Evidence Span 正文，或标明尚未交付正文的合法恢复入口 |
| 反证/缺口 | 与已有显式引用关联且有权见到的重要反证、未核实条件及报告范围 |

复用已有原始 Question/Task、消息、认知图与 Evidence 投影；不复制父 Agent 私人推理历史。若其中若干内容在 W2 已正常进入 SDK 请求，只做验证，不重新实现。

同一稳定 H 的修订继续使用原 HVA/Workspace；不同 H 使用不同实例。旧版本 REQUEST 仍活动时保持精确旧目标、FIFO 和既有报告准入，不用当前最新 H 取代。

### 5.2 合法材料选择路径

W2 已确认 REQUEST.references 目前仅接受 E，targets 有现行拓扑语义；INFORM/Graph 等支持各自现有合法引用。**不得为 W3 直接将 REQUEST.references 改为任意 E/C/H 类型数组。**

示例，仅用于生产链离线验收：

```text
HVA1 observes relevant output on B
  -> E2: precise original span
  -> C2@1: a source-grounded new observation outside H1
  -> INFORM GDA about C2/E2
GDA legally receives the shared knowledge
  -> creates independent H2@1 with valid source associations
  -> REQUEST exact H2@1 with existing legal E references/targets
Host selects HVA2
  -> actual SDK Context: original task, exact H2@1, request question,
     relevant C2@1 content and provenance,
     E2 text or an explicit legal restoration entry
HVA2 independently assesses the material
  -> inspect E2 only when text is absent and needed
  -> supplement observations only if necessary
  -> legitimate Claim/Relation/REPORT
```

选择材料的可信来源仅为：

- 当前活动 REQUEST 明确提供的已有合法 pins/references。
- 精确目标 H 与合法已记录 Graph 来源链和明确关联；按当前有效/历史版本规则处理。
- 已正式共享且当前实例确有权得知的明确消息引用、报告缺口及认识。
- 现有授权 Topology/cognition projection。

不扫描网络配置正文寻找 NAT/BGP/ACL，不新增语义检索、向量索引、自动全图广播，不根据 note 或任意文本猜证据。Graph 明确关联只表示确定性选择依据，不代表因果结论已成立。如果 GDA 没有提供有关引用且图亦无相关关联，保留 W5 的引用行为提示词整改，不由 Host 猜测所有相关知识。

### 5.3 四种事实不能混淆

1. Evidence 存在于 Case 数据库。
2. 当前实例有权知道其公开 ID、来源/位置或合法恢复入口。
3. 当前实例的实际 SDK 输入已经得到正文，或者现行契约认可的精确实际交付范围。
4. 当前实例满足当前引用的权限、有效期、版本及交付条件。

1/2 不等于 3/4。Claim 提及 E ID 不等于 E 正文交付。GDA/HVA1 的回执不能复制给 HVA2；入队、计划投影、最终请求裁剪前候选材料也不能产生已交付凭证。

沿用 Evidence/Context v0.2：

- 正文交付仅为必要的原始 Span，不自动复制整个 Observation 到新 Workspace。
- 能通过现有机制按选中证据直接交付正文时复用该路径；若只提供恢复入口，应清楚显示它不是正文、需要时可合法 inspect_evidence。
- search_evidence 用于现有索引定位，inspect_evidence 用于已有证据原文恢复；read_observation、search_observations、recall_context 继续沿各自真实契约工作。不得新增 fetch_claim、restore_evidence_v2 等重叠工具。
- 若已实际获得适用正文，不强制为生成 Claim 或 REPORT 再次恢复，不强制重新读取完整设备。
- Claim 实际交付与其来源 E 正文交付保持独立。HVA 可以按照 W2 的现行正式准入使用合法、已交付、可追溯的共享 Claim；不能因为 E 正文尚未直接展示而无依据收紧 Claim 的现有合法使用，也不能因 Claim 可用就放松本实例直接引用 E 所要求的实际交付。
- 权限不足、失效、归档缺失、容量拒绝、预算拒绝分别如实反馈，不宣称已交付或配置缺失。
- 共享证据仍可能产生新实例正文交付、恢复及模型输入成本，不把减少外部读取等同于零成本。

### 5.4 回执必须来自最终实际生产路径

先查清现有 canonical request/SDK transport/receipt 提交流程，并严格保持已验收的「实际交付」定义。这不是证明 LLM 已阅读理解内容，而是可审计地证明实际输入及既有交付合同。

验证：

- 计划投影含 E 正文但最终裁剪为索引，不产生正文已交付回执。
- 请求未实际发出、预算阻断、局部交付或失败重试，使用原机制记录真实范围，不能提前扩大权限或重复计费。
- 只交付某个原文范围时不扩张到整个 Observation/未交付 Span。
- HVA1 驻留不等于 HVA2 已交付；一个 Workspace 折叠不影响另一实例的驻留及合法恢复。
- 不能将 Ledger、Claim、REPORT 或 INFORM 作为容量折叠信号。
- 重启、恢复与已提交前缀遵循原机制，不伪造补回执、重复闭合、重复派发或重复扣费。
- 错误反馈延续 R1–R8，真实字段、具体纠正入口、提交状态明确；不泄露内部实例标识。

## 6. W3-D：容量、计费与恢复

保留全部 SCP/Context v0.2 现行公理：FP-1 默认驻留/条件淘汰、FP-2 认知产物不改变证据生命周期、FP-3 淘汰可追溯/可合法恢复。Idle Folding 仅容量信号。已验收的 Observation/Evidence 驻留解耦及窗口完全重合时的容量联合折叠兜底继续保持。

所有新增内容进入现有实际 SDK body 字节/已有 Token 计量和 preflight。保持模型参数、生产 body cap、预算、凭据、网络授权及归档扫描计费。不能因生产模型大上下文就忽视实际字节上限。保持 T0–T4、Native History 成对折叠及可追溯性，不新增自然语言摘要 Agent。

容量充足时不额外淘汰；容量不足沿现有机制合法退出/恢复。新投影会占用输入空间，若实际增加折叠/恢复次数，量化而不隐藏。不得为了零重复外部读取而禁用合法补读。

SQLite 优先保持 34。视图不需要持久化副本；若确有不可避免的持久化变更，说明必要性并遵循 D07，不迁移旧 Case。W2 独立验证、Result 准入和消息闭合保持；本轮不实现任何覆盖结案提醒。

### 6.1 成本对比

使用固定模拟数据和确定性离线脚本，分别记录 W2/W3 正常容量与受限容量：

- 实际 Tool Schema bytes、Ledger 投影 bytes、完整 SDK request bytes 及峰值。
- 现有 ARCHIVE_SCAN_BYTES 等归档计量、外部 CLI 次数、Evidence inspect/Observation restore 次数、模型调用次数、容量退出次数和实际交付范围。
- 若 mock 无可信 provider Token usage，标为未测量；不得用字节直接当 Token、宣称真实模型费用下降。
- 说明实际控制变量和功能差异。不能通过提高生产容量使测试通过；测试 fixture 可使用多档容量证明边界，保留原固定上限实测和必要等负载组合。

禁止付费模型调用、真实设备访问或使用生产凭据。仅使用现有离线 SDK MockTransport、模拟 CLI、临时 SQLite 与真实 Host 生产路径。

## 7. W3-E：生产链验收

必须截获最终 SDK transport 真实请求，独立从临时 SQLite 与执行日志核验。不能仅测试 projection helper 返回字典、手工填写 delivery receipt 或把待投影内容当作最终实际输入。

### 7.1 最小综合离线场景

1. 原始故障 A 无法访问 E；Scoping HANDOFF B/C/D，实际 GDA 首轮仅看到已移交的设备级 PENDING。
2. GDA 用真实 update_ledger 登记 B 的 Security Policy、NAT、Routing、PBR。下一实际 SDK 出现持久化条目。
3. GDA 发起 H1 验证，HVA1 形成有关 C1，并发现独立的 PBR 线索 C2/E2。
4. HVA1 先 INFORM C2/E2，后按实际证据提供合法 REPORT。不要为脚本预设必然 REFUTED；允许现有合法对应判断。
5. GDA 使用已交付的 HVA1 Claim C2 精确版本作为来源创建独立 H2，发精确 REQUEST。不同 HVA2 的实际首轮 SDK 必须含原始故障、业务约束、H2 精确版本/内容、请求问题、C2 statement/版本及 E2 正文或合法恢复入口。
6. 若 E2 仅索引，执行已有 inspect_evidence 等合法恢复，展示下一真实 SDK 的原文及实际回执；已有正文时复用，不机械重复恢复。
7. HVA2 不继承 HVA1 私人历史。在材料足够分支无重复外部 CLI，原准入下形成必要认识并正式 REPORT；另设材料不足分支允许合法补读。
8. GDA 合法保存一项 RCA，B/NAT、B/Routing、C 等仍待查；后续实际 SDK 仍明确可见，不因保存结果、REPORT 或折叠变为完成。
9. GDA 显式重开某 INVESTIGATED 项，清空 refs/note，再次实际投影反映新权威。
10. 中断重启，账本、任务、图、消息、回执、活动请求及已提交前缀一致。
11. 受限容量变体显示真实可容纳内容、明确 omission 或合法不足退出；未展示条目不从 SQLite 删除、不改状态，不虚构正文交付。

这是工程验收，不证明模型自主推理能找到所有根因；不得将脚本标准答案注入生产 Prompt。

### 7.2 Ledger 专项

| 编号   | 场景                                         | 必须观察到的结果                                             |
| ------ | -------------------------------------------- | ------------------------------------------------------------ |
| W3-T01 | 多余拓扑节点共存，首次 HANDOFF / 空范围      | 真实 GDA SDK 只显示实际初始候选，空未知不虚构完成            |
| W3-T02 | 登记、修改、清空 refs/note、重开             | 后续实际投影与 SQLite 当前状态一致                           |
| W3-T03 | 设备 INVESTIGATED，下有 PENDING/UNRESOLVED   | 未完成子项仍可见，不自动完成                                 |
| W3-T04 | 已保存合法 RCA，其他候选待查                 | 实际后续 SDK 仍明确可见，对应 L06、W-T01、W-T13              |
| W3-T05 | HVA 当前委托有相关设备/认识                  | 仅有关授权概要，无全账本广播，无 HVA 写工具                  |
| W3-T06 | Scoping、另一 Task、同角色其他实例           | 无不当 Ledger 披露，同名设备/功能不串读                      |
| W3-T07 | 老 C/H、过期 E 或不应向 HVA 披露的 note 引用 | 历史关联保留、清楚不可用/省略，不泄露和自动升级              |
| W3-T08 | 长账本且容量不足                             | 设备骨架、未完成项优先；真实 omission 或合法不足退出，对应 L18 |
| W3-T09 | 折叠、恢复及重启                             | Ledger 权威不变、投影正确，无重复行、无历史总结重建          |
| W3-T10 | HVA 依法查未入账 F，Scoping 补拓扑           | 不需 GDA 预登记；只有 GDA 显式修改后视图新增                 |

### 7.3 知识交付专项

| 编号   | 场景                                         | 必须观察到的结果                                             |
| ------ | -------------------------------------------- | ------------------------------------------------------------ |
| W3-T11 | HVA2 首轮 H2                                 | 实际 SDK 有原始故障、Task 约束、准确 H2 及验证请求           |
| W3-T12 | H2 与 HVA1 的 C2@1/E2 有合法来源关联         | 真实 SDK 含 C2 正文/准确版本与 E2 正文或恢复入口，对应 W-T03 |
| W3-T13 | E2 正文已交付 / 仅索引两个分支               | 前者合法复用，后者按实际工具恢复并产生真实回执               |
| W3-T14 | E 仅存在、仅计划投影、仅入队或另一实例已交付 | 不生成虚假本实例正文回执，不改变直接引用规则                 |
| W3-T15 | 预算拒绝、裁剪、发送失败、原文不可用         | 真实区分未交付原因，回执不扩大至最终 SDK 未给内容            |
| W3-T16 | 只有部分原文范围交付                         | 实际精确范围，不把未见范围视为已知，保留漏配依据边界         |
| W3-T17 | H1 修订，新旧请求 FIFO                       | 复用原 HVA/Workspace，旧目标精确，不自动升级                 |
| W3-T18 | 两 Task 同名 H/C、Case E 合法共享            | Task 认识隔离及单实例合法交付，不通过 Ledger 泄漏            |
| W3-T19 | HVA1/2 使用同一 E，其中一个退出/恢复窗口     | 另一实例驻留及合法交付不受影响                               |
| W3-T20 | HVA 已获得共享 Claim，上游 E 原文未直接交付  | W2 合法 Claim 使用保持；直接 E 引用仍满足原交付要求          |
| W3-T21 | 材料足够与不足的两个脚本分支                 | 前者无重复外部读取，后者依法补读；不伪造验证                 |
| W3-T22 | 已有真实且合法关联的反证/重要未知/部分报告   | 实际可见，保持不确定性，不被认定成已证实                     |

### 7.4 容量、独立准入及回归

| 编号   | 场景                                                  | 必须观察到的结果                                             |
| ------ | ----------------------------------------------------- | ------------------------------------------------------------ |
| W3-T23 | 正常与受限容量                                        | 实际 SDK request bytes 合规，新增字段参加现有检查，无 preflight 后追加 |
| W3-T24 | Ledger、Claim、REPORT、INFORM、record_evidence 后驻留 | FP-1/2/3、空 line_ranges no-op 保持，无认知触发释放          |
| W3-T25 | 归档扫描、恢复、预算不足及纠错反馈                    | 真实计费、未兑现范围、权限、R1–R8 保持                       |
| W3-T26 | GDA 引用 HVA1 的 C2 构建 H2，先无 H2 独立 REPORT，再由 HVA2 合法报告         | 原准入前拒绝后合法通过、精确版本不退化、不新增账本门槛       |
| W3-T27 | 三角色实际菜单及 Prompt                               | 仅 HVA 获得 record_claims，GDA 绕过菜单新建或修订均被拒绝，仍能在假设和账本中引用合法 Claim。无新增工具，无提前全量 Prompt 改写              |
| W3-T28 | 重启及重放交付/活动请求                               | 无虚假回执、重复计费、派发或闭合；合法恢复保持               |

可以复用已有测试和共享 fixture 覆盖多项，不要求逐项复制长测试。每项注明实际测试名、断言及结果。

复跑 W1、W2、Context v0.2/第二至第四轮、q1_context_retention、evidence_residency/evidence_lifecycle、预算与归档恢复、Task Graph/HVA 绑定/FIFO、tool corrections/actionable feedback、Result/独立评价等实际仓库专项。执行全仓离线回归，例如 .venv/bin/python -m pytest -q -rsf，逐项比较 W3 实际起点的 FAILED/SKIPPED。

W2 历史失败不是全绿要求。若固定测试容量因新增投影而变化，保留原上限实测、必要的等负载组合以及完整交付/分页/折叠/按行恢复/单次网络读取等相关行为断言，不提高生产上限、不删除断言、不擅自 skip。运行仓库已有 Ruff、格式、Pyright 等适用检查；不批量重排无关文件。

## 8. 交付与停止

生成独立验收报告：

**Anthill_Diagnostic_Ledger_W3_Acceptance.md**

至少包含：

1. **Git 基线**：实际分支、W1/W2 ancestry、开始 HEAD、代码/测试/报告提交，未合并未推送。
2. **消费者核查**：Ledger、Task Context、消息、Graph/Evidence、SDK transport、真实 delivery receipts 与容量实际文件/函数；哪些原有已满足，哪些需要最小修正。说明历史窗口长度失败的实际裁决。
3. **投影契约**：实际字段、排序、未完成项优先、omission 表达、角色/任务权限；展示空、正常、受限容量真实 SDK 片段。
4. **GDA 实际证据**：初始范围、登记后、已保存 RCA 仍有待查项、显式重开及 SQLite 重启的真实当前视图。
5. **HVA2 实际证据**：原始问题/任务约束、精确 H2、委托问题、C2 正文和版本、来源及 E2 原文或合法恢复入口；明确仅索引与正文实交付的区别。
6. **真实回执及拒绝**：截取实际 SDK 与回执对应，验证未交付、过期、预算、范围、权限及跨任务场景无虚假交付。
7. **核心不变量**：账本不代替权限、HVA 不写账本、无跨任务扩散、旧版不升级、FP-1/2/3、W2 独立验证和 Result 不变，无 W4 改动。
8. **成本**：W2/W3 正常/受限容量实际字节、归档扫描、inspect/restore、外部读取次数及容量退出；说明真实 Token/费用未测量。
9. **测试矩阵**：W3-T01–T28 的具体测试名、断言与结果，L06/L18及相关 W-T 覆盖，专项及全仓前后 passed/failed/skipped，静态检查差异。
10. **决定与局限**：哪些无需修改、哪些最小适配、哪些既有失败/历史问题保留；W4/W5/P4 和真实模型诊断能力尚未实施或评估。
11. **阶段结论**：PASS / PASS WITH LIMITATIONS / BLOCKED，以真实数据为依据。工具注册、helper 单测、脚本填入标准答案不能代替实际 SDK 交付证据。

报告中使用脱敏公开引用及精确版本，省略内部 handle、凭据及非必要私人历史。无冲突时保持 SQLite 34、既有工具 Schema 与完整角色 Prompt。

**硬性停止条件**：GDA 待查候选无法真实可见且没有诚实合法的容量不足处理；HVA 原始任务或精确目标缺失；有关 Claim/Evidence 只能在数据库找到、没有合法实际交付/恢复路径；出现虚假交付、越权、请求超限、认知触发原文释放、W2 独立准入退化——任何一项未解决不得宣告 W3 完成。报告具体冲突及最小处理，不进入 W4 掩盖问题。

W3 的目标不是重新设计 Anthill，而是让账本成为 GDA 实际可见的调查记忆，让共享 Evidence/Claim 成为不同 HVA 可以合法使用的知识，同时保持 Context 和独立验证契约。完成 W3 后停止等待用户审查。
