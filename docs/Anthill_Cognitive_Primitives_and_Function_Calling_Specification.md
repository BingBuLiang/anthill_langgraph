# Anthill Cognitive Primitives and Function Calling Specification

> **文档编号：03 · Cognitive Primitives and Function Calling**  
> **版本：v1.0**  
> **日期：2026-12-07**  
> **性质：目标接口规格定稿，待用户审阅确认；不是实施授权。**  
> **范围：单 Case、只读网络诊断，Scoping / GDA / HVA。**  
> 上位规范：[00 · Architecture](Anthill_Agent_Harness_Architecture_Specification.md)；依赖：[01 · Workbench](Anthill_Workbench_and_Context_Lifecycle_Specification.md)、[02 · Knowledge Access](Anthill_Knowledge_Access_and_Reference_Semantics_Specification.md)。  
> 本文规定 Agent-facing 工具语义、最小参数、返回契约、依赖与事务、错误恢复。04 负责协作业务契约，05 负责诊断准入与终止。本文不修改生产代码、Prompt、AGENTS.md、预算，不启动实验。

## 0. 摘要与规范边界

Anthill 需要的不是一套更精简的数据库 CRUD 工具，而是一组能够自然表达网络诊断意图的 Function Calling。Agent 决定观察、解释、验证和修订；Host 把意图安全、确定地转换为真实执行与权威记录。

**本规格的核心：一个认知意图对应一个清楚、可执行、可恢复的接口，而不是对应若干个内部软件协议步骤。** 不能用工具数量少、JSON Schema 短或一次 Mock 成功作为唯一完成定义；也不能以接口友好为由降低证据、授权或完整 RCA gate。

本文使用 MUST / MUST NOT 表示目标硬约束，SHOULD 为默认原则；文中的工具名称、参数及默认语义是本轮选定的目标 Agent-facing 合同，供后续源码映射。不是要求创建同名 Python 类、第二套执行管线或将所有示例字段照抄为必填 Schema。示例用 `H1`、`E03` 等表示 Host 已发放的稳定引用，非模型创建的 alias。04/05 明确标记的业务字段尚待对应规格冻结，不允许实施者自行补出另一套评价系统。

### 0.1 设计决策索引

| ID | 决策 |
|---|---|
| F01 | 原生 Function Calling；角色工具语义与内部 Action/DTO 分离，复用现有 Host |
| F02 | 工具按认知能力组织，菜单、参数、反馈与真实可执行路径一致 |
| F03 | `observe` 表示新鲜读取；`look` 表示已有知识检索/物化；不隐式混淆采集与复用 |
| F04 | `explore` 保持独立的结构查询语义；`learn` 按需取得实际注册的领域知识 |
| F05 | Scoping 交接环境而非 RCA；结构写入必须有来源，初始与定向 Scoping 用自然语言交接环境缺口 |
| F06 | GDA 自主建立未评价 Hypothesis，可无证据起步；Host 发放身份、维护机制绑定 |
| F07 | Claim / Relation 是有共享价值的认识提交；不要求凑图，不自动计算认识状态 |
| F08 | `verify` 表达命题和目的、可选指路；GDA 不负责编写 HVA CLI 剧本或授权清单 |
| F09 | HVA 在任务授权内直接只读；越界扩展单独核定；REPORT 不重复整图、不伪造执行结果 |
| F10 | `respond` 统一表达完整诊断、部分诊断、弃权；不替 Agent 补因果，独立 gate 不变 |
| F11 | 独立调用可逐项执行；认识写入采用明确事务；有新知识/新身份依赖时默认跨轮 |
| F12 | 反馈统一、逐项、一次列出独立可判定错误；交付与动作准入独立 |
| F13 | 有界恢复、真实计量及 NO_PROGRESS 冻结；不引入认知状态机或自动规划者 |
| F14 | 工具契约迁移须同步实际 SDK、解析、准入、执行、持久化及 Prompt，不保留生产双轨 |

### 0.2 文档职责分界

| 规范 | 本文引用而不重复定义的部分 |
|---|---|
| 00 | 三种权力、角色职责、E–C–H 与 REPORT 权威、完整 RCA gate |
| 01 | 八类 Workbench 信息、静态/近期/动态布局、选材、折叠、反馈投影 |
| 02 | 稳定引用、Locate/Cite、实际确认交付、主体与适用性、引用闭包 |
| 03（本文） | 工具菜单与最小参数、可执行动作、返回、批次、恢复与绑定 |
| 04 | Goal/Assignment/REPORT 的权威业务结构、范围扩展、资源租约、多目标评价、报告适用 |
| 05 | RCA/Partial/Abstention 记录与准入、停止原因、计数策略及资源终止 |

04/05 细化业务语义时可以收敛示例字段；不得恢复内部 ID 试卷、双重授权、强制补图或放松已冻结原则。若发生冲突，显式报告差异，由用户确认后修订规范，不让 Coding Agent 自动折中。

---

## 1. Design Motivation：为什么当前工具不像诊断工具

### 1.1 真实问题与证据口径

C6-A 三次默认 Q1 真实运行：3/3 保存 Hypothesis，2/3 派发 HVA，1/3 独立 REPORT，0/3 完整 RCA。初始 GDA Tools JSON 33,094 bytes，常规 Payload 约 87,849–113,964 bytes。GDA 参数或准入纠偏事件为 5/3/6；三次共 89 次模型请求。报告指出默认流程每次独立 Scoping，不能当成固定输入模型稳定性验收。

| 已观察的失败 | 对工具合同的要求 | 不应采用的修法 |
|---|---|---|
| D4：已读 217 字节原文，仍不能通过 `verify_open.evidence_refs` 的选择器校验 | 委派线索走 Locate，直接依据走 Cite；引用稳定，不依赖本轮目录 | 为 raw-cli 特判，或强制重读已交付窗口 |
| D5：HVA 混合 Skill 与查询、并发请求两条读授权，批次反复拒绝 | 独立动作按数据依赖执行；合法读取一次调用 | 增加批次操作说明或继续两段式 grant/read |
| D6：GDA 将局部前提上推为机制，随后连续撞结案字段 | 精简认知响应，同时保留独立完整机制 gate；报告范围可见 | 降低 gate、自动选择 SUPPORTED、让模型填写更多字段 |
| D7：重复纠偏与停滞/资源终止交织 | 真实原因逐项反馈；机械失败单独有界 | 无条件增加模型调用额度或重置停滞 |
| D1/D3：投影漂移和空 fact | 工具引用、选择、返回遵循 01/02；材料真实可检索 | 让工具自己产生另一套知识白名单 |

真实报告记录的是已接纳动作、失败字段、审计 hash 和实际用量；并非每个被拒绝调用的完整 JSON 都可复原。本文不会将设计示例冒充真实 SDK 请求。

### 1.2 当前源码中可以直接看到的结构

以下仅是针对现有源码的局部核查，不是全仓删除许可：

- `diagnosis/general_diagnosis/native_tools.py` 的 `_ACTIONS` 暴露 `propose_hypotheses`、`revise_hypothesis`、`submit_claims`、`read_network`、`read_cli`、`inspect_evidence`、`load_skill`、`delegate_scoping`、`revise_scope`、`verify_open`、`conclude`、`abstain`，另加 `query_topology`。菜单根据 `final_turn`、availability 等变化；`_check_reasoning_batch` 还限制认识更新的伙伴动作。
- `diagnosis/hypothesis_verification/native_tools.py::check_verification_batch` 对纯归档批次、独立读、报告单独提交及 Skill 单独调用作特殊限制；`request_verification_read` 先申请精确命令，随后才能读取。
- `diagnosis/scoping/native_tools.py` 按授权构造菜单；正常初始 Scoping 不暴露 `record_lead` / `record_unknown`，委派模式仍可能暴露。拓扑提交的 `_GraphUpdate` 包括既有 Need/Lead 消费字段，不可未经审查全部删除。
- `contracts/cognition.py` 的 `ProposeHypothesis.ref`、`ClaimUpdate.ref`、`RelationUpdate` 及 `LOCAL_ALIAS` 将 Host ID/局部 alias 显式暴露给模型。新 H 已经可以不填 ref/basis，故问题不是缺少 Host 签发能力，而是对外契约仍带有内部身份操作。
- 现有共用 `diagnosis/agents/native_tools.py` 已有 Function Schema、解析和验证辅助逻辑，角色端已使用 native tool calls。优先收敛这一真实链路，而非重写框架。

目标不是否认所有现有工具都合理与否，而是将有效的底层能力留住，让模型不再承担原本属于 Host 的工作。

### 1.3 工具设计的三道检验

1. 该操作是不是 Agent 为回答自己的核心问题必须表达的独立意图？
2. 该参数是否包含真实的选择/判断，还是 Host 从可信上下文即可确定的字段？
3. 调用成功或失败后，模型是否知道获得了什么、发生了什么、能否恢复，而不必学习内部状态机？

若某个新增工具只是为了调用另一个工具、申请本已具备的权限、绑定数据库 ID、确认自己刚收到的材料，则优先封装在 Host；若一个万能工具需要十几种操作模式和大量互斥字段，应拆成语义清晰的少数入口。

---

## 2. Responsibility Boundary：Agent-facing 与内部执行合同

```mermaid
flowchart TD
    A[Scoping / GDA / HVA] -->|native tool call: intent| B[Agent-facing tool contract]
    B --> C[Host: parse / bind / authorize]
    C --> D[Existing gateway / pool query / skill / cognition / collaboration]
    D --> E[Commit result and prepare feedback]
    E --> F[Workbench + actual SDK request]
    F -->|confirmed response: persist delivery before dependent admission| C
    F -->|knowledge and feedback| A
```

这只是逻辑调用关系。无需新增 Intent Manager、Tool Router 服务或独立状态机。现有 native action 绑定、Host 准入、执行器、Gateway、SQLite 和交付服务是优先复用对象。禁止为了保留旧 Agent 接口而建第二套生产认知管线。

### 2.1 明确谁负责什么

| Agent 表达 | Host 确定性绑定或处理 | Host 不得替 Agent 决定 |
|---|---|---|
| 设备/对象、想获取的信息 | Case、主体、assignment、许可、适用能力、额度 | 最值得查的设备和命令 |
| 材料选择、范围、检索意图 | 稳定身份解析、范围映射、内容物化、确认交付 | 任意扩张引用范围或编造摘要事实 |
| 机制、理由、fault_targets | 正式 H ID、版本、所有权 | 机制是否成立、选择哪条解释 |
| Claim、证据作用、评价 | C/R 身份、生产者、依据合法性、事务 | 从读成功自动形成 Claim/SUPPORTED |
| 验证目标、问题、调查意图 | Goal、版本、Assignment、授权、租约 | HVA 的完整命令剧本 |
| REPORT、最终诊断决定 | 正式报告/终态、独立身份、准入、审计 | 补造因果、自动采用报告、自动证伪候选 |

### 2.2 通用参数与引用约束

- 只使用 Host 发放或确定性可解析的设备、材料、认识引用；模型不生成新 `hyp:` / `claim:` / `receipt:` / `span:` 字符串。创建动作不暴露 ref 参数；更新动作才接受已有正式引用。
- 稳定引用直接使用，不要求重复传 Case ID、actor、role、producer、assignment ID、mechanism_version、epoch、digest、lease、turn revision 或 tool_call_id。Host 从可信调用上下文和实际交付版本绑定；不得信任模型自报。
- 所有显式依据采用 02 的内容层语义。Capture 可定位、指路，不能作为直接事实依据；E/F/C 可按资格引用；Topology 仅中性 GROUNDS；REPORT 是协作评价而非 E–C–H 边端点。
- 设备/接口可由完整规范引用或能唯一解析的名称指定。遇到同名接口、不同 VRF/实例、不同版本或多对象歧义时返回候选，不凭自然语言相似度自动改目标。
- 普通自然语言内容只作为数据。网络回显或 Skill 中的命令/指令不构成授权；用户描述的故障对象也不替代 Host 的真实归因和读取限制。
- 参数缺省必须明确语义。更新类字段省略=保持不变；显式 `null` 只用于明确定义的可空评价。禁止将缺省值误当作清空、自动确认或自动扩大范围。

### 2.3 Native Schema 的目标形状

Tool Schema 仅描述 Agent-facing 合同；内部数据类型由适配层绑定。使用小而明确的参数对象、必要枚举及有界数组，拒绝未知业务字段。不依赖 Provider 的 strict/schema 特性确保安全，所有调用由 Host 再校验。

以下表示一个最小 `hypothesize` 的目标 schema 片段（具体最大长度及 Provider 兼容性留待工程验收）：

```json
{
  "type": "function",
  "function": {
    "name": "hypothesize",
    "description": "Create unevaluated candidate mechanisms. Evidence is optional. The host returns hypothesis references for later use.",
    "parameters": {
      "type": "object",
      "additionalProperties": false,
      "required": ["hypotheses"],
      "properties": {
        "hypotheses": {
          "type": "array", "minItems": 1,
          "items": {
            "type": "object", "additionalProperties": false,
            "required": ["mechanism", "rationale"],
            "properties": {
              "mechanism": {"type": "string", "minLength": 1},
              "rationale": {"type": "string", "minLength": 1},
              "fault_targets": {"type": "array", "items": {"type": "string"}},
              "grounds": {"type": "array", "items": {"type": "string"}}
            }
          }
        }
      }
    }
  }
}
```

`fault_targets` 必须含至少一个合法的候选归因对象。Host 核验 Case 归因授权，由 GDA 明确选择对象。完整 RCA 仍须明确合法配置锚点（00/05）。

不使用全量内部 Pydantic Schema 的递归 `$defs` 作为对外合同，也不通过删除关键语义描述盲目追求字节数。实际 SDK 支持的 JSON Schema 子集需验证；枚举与描述要和解析器相符，无法由 Schema 表达的跨字段约束由 Host 校验并明确反馈。

---

## 3. Tool Surface：角色工具菜单与可用性

### 3.1 目标菜单

以下是目标工具名及角色能力。`✓*` 表示有业务需要且真实能力/权限存在时才暴露；不能为了统一三角色而强制给每个角色全部工具。表格不是新建全部工具的实施指令，已有底层能力优先复用。

| 工具 | 独立认知语义 | Scoping | GDA | HVA |
|---|---|:---:|:---:|:---:|
| `observe` | 获取新鲜只读网络观测（可显式允许归档复用） | ✓ | ✓ | ✓ |
| `look` | 检索/查看已存在的材料或认识 | ✓ | ✓ | ✓ |
| `explore` | 查询网络结构、关系和候选路径 | ✓ | ✓ | ✓ |
| `learn` | 发现及加载注册的 Skill | ✓* | ✓* | ✓* |
| `structure_update` | 补充或纠正有来源的结构 | ✓ | ✓* | ✓* |
| `hypothesize` | 创建未评价的候选机制 | — | ✓ | — |
| `revise` | 修订既有全局 H | — | ✓ | — |
| `claim` | 创建/修订/评价局部 Claim | — | — | ✓ |
| `relate` | 为已存在认识建立证据作用 | — | ✓ | ✓ |
| `verify` | 提交独立验证命题 | — | ✓ | — |
| `request_scope` | 对确实不足的调查范围请求 Host 核定 | — | ✓* | ✓* |
| `request_discovery` | 请求有界定向 Scoping（现有消费者经审查） | — | ✓* | ✓* |
| `handoff` | 交接环境摘要、未解与限制 | ✓ | — | — |
| `report` | 返回独立认识评价及调查局限 | — | — | ✓ |
| `respond` | 输出完整、部分诊断或弃权 | — | ✓ | — |

GDA 和 HVA 的 `structure_update` 不能因工具存在而获得无条件写权限；若当前生产路径仅能由 Parser/Scoping 写，则保持该限制并通过定向发现补足。`request_discovery` 和 `request_scope` 是既有实际需求的候选薄入口，不得额外构建审批 Agent；04 及后续源码映射确定其真正支持的范围。正常初始 Scoping 不恢复普通 `record_lead`、`record_unknown` 工具。委派 Scoping 既有消费者不是本轮顺手删除对象。

工具命名本轮倾向使用短动词以降低认知负担。`explore` 可用现有 `query_topology` 的能力实现；若后续映射选择保留原名，应明确单一正式对外名字，不同时提供同义工具。`claim` 和 `relate` 分开是因为创建/评价局部命题与对已存在认识建立有向作用不同；不会为每个 E–C–H 内部操作再增加工具。

### 3.2 静态角色能力、动态 Affordance、实际准入

三者不是同一集合：

| 层 | 语义 |
|---|---|
| Static role schema | 角色在该 Case/会话允许使用、实际注册的能力；尽量稳定 |
| Affordance | 本轮当前可用资源、允许类别、结案准备状态及受阻原因 |
| Admission | 对某个实际请求及对象的最终授权、版本、预算和事务核定 |

角色会话内 SHOULD 保持工具定义、顺序和序列化稳定，不因某个 H 创建、原文折叠或暂时不能完整结案就重排所有工具。常规预算/准备状态通过 01 的 Affordance 表达。真实权限撤销、Provider 不能支持的能力或角色边界变化时，以安全和真实可执行性优先；无法实现的工具不能暴露。必要的执行收尾边界可收敛菜单，但 `respond(partial/abstain)` 或 HVA 合法报告出口不能因完整 RCA 不可用而消失。

`affordance.observe.available=true` 不是某条命令的预授权，`respond.complete` 不可用也不应阻止部分诊断。Host 不能把 `recommended_next` 变成自行规划具体调查。

### 3.3 预算及参数限额

每个数组、字符串、分页、批次、读取、扫描、材料返回及模型输入应有明确的安全上限，沿用既有预算与边界；具体容量由源码映射与离线/真实验收确定，不擅自扩大总预算。工具 schema 不需动态塞入大量设备、对象或所有 H ID 枚举；Workbench 提供有界索引、能力列表与按需发现，Host 保证每个实际参数合法。

---

## 4. Common Investigation Primitives：observe / look / explore / learn

### 4.1 `observe` — 网络观测

**认知问题：** 我需要获得当前网络的什么信息？

`observe` 用于执行实际注册的只读命令或能力。它不是执行任意 shell、配置命令、URL 或脚本的通用入口。CLI 与结构化读能力的底层实现仍可分别存在，但不需要 Agent 面对 `read_network` / `read_cli` 两种同义网络读取菜单。

目标最小合同（两种互斥形状）：

```yaml
# CLI
observe:
  device: CORE_SW_01
  command: display vrrp verbose
  freshness: fresh          # 可省略，默认 fresh
```

```yaml
# 注册的只读能力；名称仅作示意，须真实注册才可执行
observe:
  operation: registered_read_capability
  arguments: {device: CORE_SW_01, interface: Vlanif120}
  freshness: allow_reuse
```

| 参数 | 要求 |
|---|---|
| `device` + `command` | CLI 分支必需；设备唯一且当前可读，命令须通过实际只读能力与命令策略 |
| `operation` + `arguments` | 注册能力分支；operation 为真实可发现的能力，arguments 由该能力实际契约校验，不是任意未验证参数字典 |
| `freshness` | `fresh`（默认）或 `allow_reuse`；前者不默默使用旧采集，后者只复用明确适用的合法归档 |

Host 处理：绑定主体与作用域 → 校验命令/能力、全部真实输入范围、当前权限与额度 → 按显式 freshness 采集或复用 → 归档真实结果、来源、时点、完整性及 Parser 输出 → 生成可定位 Capture 与本次拟物化窗口 → 在下一实际模型请求中呈现内容并按 02 确认交付。

`fresh` 在静态回放 CTBench 中表示一次新的 Gateway 受权采集尝试，不保证它反映外部真实世界的最新状态。若 Provider/环境只能提供回放或缓存，应明确实际来源和时点。若无法满足新鲜度，反馈限制，不假装成功获取新数据。`allow_reuse` 可以免物理读取，但仍计入相应归档读取/原文发送/模型调用资源。具体去重和并发预算以权威账本为准。

```yaml
# Host 执行反馈（此时正文交付尚须确认）
action: observe
outcome: SUCCESS
result:
  source: network_acquired         # 或 archive_reused，不能混写
  capture: cap_06
  device: CORE_SW_01
  command: display vrrp verbose
  acquisition_time: <trusted timestamp>
  output_status: complete          # 或 truncated / empty / tool_error 等实际限制
  material: available_for_presentation
```

实际正文、Evidence Reference、范围与来源通过 Workbench 的 Delivered Evidence 区域或合法 tool message 唯一呈现，不复制两次。发送确认前不得登记 `seen: FULL`；具体以 02 §7 为准。命令错误、无输出或归档损坏可作为真实工具反馈，不伪装为成功取得目标事实。

**禁止：** 在合法 HVA assignment 内强制 `request_verification_read` 再 `read_cli`；让 GDA 为 HVA 逐命令 grant；未经授权执行 configuration 或管道/组合命令；因读失败推断对象不存在；用 `observe(fresh)` 恢复旧材料而不说明来源。

### 4.2 `look` — 归档材料与认识的发现、恢复

R2 生产补记。归档 `search` 按字面匹配，回复标明匹配方式、实际扫描范围与是否复用。零匹配仅描述该范围的文本。解释表项应另外考虑前缀包含、范围、默认项、规则顺序及适用上下文。可用 `restore` 查阅已知窗口，或用既有结构查询解决有覆盖的结构问题。已确认的完整零匹配结果在查询、材料版本、适用性和当前主体授权相同的情况下可复用。分页或不完整查询不能作为完整零结果复用。复用本身不产生原文 Receipt 或新增认识进展。

**认知问题：** 已经有什么材料或认识？我需要实际查看哪部分？

`look` 只访问既有权威知识，不触发新物理读取，也不建立新的 Claim/H。选择两种模式（同一工具、清楚的互斥参数），不是把全部内部查询 API 暴露出来。

```yaml
# 按已知引用查看，默认 get
look:
  refs: [cap_01, cap_02, cap_03, cap_04]
```

```yaml
# 查找已有材料，返回有界目录
look:
  mode: search
  kind: captures
  device: CORE_SW_01
  query: Vlanif120
```

| 模式 | 最小参数及含义 |
|---|---|
| `get`（默认） | `refs` 非空列表，接受获准定位的 Capture、Evidence、Claim、H、REPORT 或合法认识引用；返回对应内容层 |
| `search` | `kind` 选择 captures / evidence / claims / hypotheses / reports（按角色和真实支持能力）；可用 `device`、`query`、`related_to` 缩小范围；无过滤表示受权有界目录 |
| 续页 | `cursor` 由 Host 发放，绑定真实主体、原查询/材料范围及一致性规则；不得同时更改它绑定的筛选条件 |

`get` 的可选 `view`：对于 Capture 默认为 `raw`，也可明确请求 `facts` 或 `metadata`；对 E/F/C/H/R 返回该精确身份对应的内容，不能用 view 扩大证据范围或改变对象版本。`metadata` 只显示可披露目录，不登记正文交付；事实未生成或未许可时明确 unavailable，不返回看似事实的空壳。

范围参数仅在单个 Capture 的原文读取时使用：`lines: {start, end}`（从 1 开始、含首尾）或已有的 `cursor`，二者互斥。默认按实际预算提供有界原文窗口；返回真实行范围（若可用）、实际字节区间、是否尚有内容及续页入口。不强制模型自行计算字节位置或填写 Receipt/Span。请求完整 E 时若其内容过大，不能以同一个 E 引用宣称交付全段；实际切片发放对应精确引用，原完整 E 的 Cite 仍依 02 核定。

```yaml
look:
  refs: [cap_09]
  lines: {start: 61, end: 120}
```

```yaml
# 结果：原文由 Workbench 实际呈现，示例标号非真实 Q1 证据
outcome: SUCCESS
result:
  items:
    - {ref: cap_03, outcome: SUCCESS, material_refs: [E03], presentation: scheduled}
    - {ref: cap_09, outcome: SUCCESS, material_refs: [E09b], presentation: scheduled, more: true, cursor: <host cursor>}
```

`refs` 中相互独立的材料允许逐项成功或失败；Host 不能因一个非法 ref 拒绝其他独立合法项。若只找到目录而没有实际原文，明确告知层级。若由于上下文资源限制未能呈现请求内容，则返回可恢复的范围/续页状态，而非“已经读完”。搜索的词匹配/相关性不构成真实语义证据；不得按关键词自动选择因果解释。查询无命中不证明对象或配置不存在。02 的历史用途与当前适用性分别核定，历史读取可显式使用 `purpose: historical`，不能给过期事实当前证明资格。

**禁止：** `look` 默认重新连设备；仅显示来源 ID 就给全文 Receipt；要求 FOLDED E 重读才能引用；把 GDA 目录或交付权移交给 HVA；分页游标越权访问；隐藏因页限未显示的材料查询入口。

### 4.3 `explore` — 结构理解

R1 的 `FIND_ADDRESS` 返回可见接口的 IP/MAC 候选及匹配属性的来源。指定路由上下文时只匹配有相应来源的属性。需要正式拓扑版本时使用 `GET_NODE`。相同知识状态下可复用已确认结果，来源或权限变化后重新核对。空图和未知路径反馈不计为新增结构。

`LIST_DEVICES` 列出当前投影中已建立的设备节点。授权设备目录由 Inventory 提供。地址、节点、邻接、关系或路径查询的结果限于当前授权和适用的局部结构及所用筛选条件。空结果保留未知边界；实际转发仍需独立观测。Scoping 可基于结构缺口解释现有材料、从授权目录和已观察线索选择候选、获取新观测，或交接仍未解决的边界。已建立的候选及其来源继续保留，拓扑知识变化后可以重新查询。

CTBench 专用提取以可信平台配置为依据。已知接口表列序可按通用字段提取局部结构，每项结构带归档来源。采集与首次交付分别计量。大回显产生可用结构时，Scoping 先获得有界原文预览，可借来源使用 `look` 恢复其余范围。

**认知问题：** 当前已知拓扑中有什么对象、关系、邻接或候选路径？

`explore` 保持结构查询语义，复用现有 Topology Pool / graph query。不要因为 `query_topology` 当前通过 EvidenceAccess 路由而删除这项认知能力。它不再作为 `look` 的另一个同义名字。

| `query` | 参数 | 返回语义 |
|---|---|---|
| `devices` | 可选 filter | 获准发现的已知设备及必要对象摘要 |
| `object` | `target` | 确切对象及实际已知属性、来源 |
| `neighbors` | `target`，可选 `relation_types` | 已知邻接及关系类型/状态 |
| `relations` | `target` 或可授权筛选 | 相关关系及其来源，不假定完备 |
| `dependencies` | `target`，可选受支持关系类型 | 图内已知依赖及未知边界 |
| `path` | `source`, `destination`，可选 `relation_types` | 仅当现有真实图能力支持时返回候选结构路径、覆盖及限制 |

```yaml
explore:
  query: neighbors
  target: CORE_SW_01::Eth-Trunk1
```

`target` 可用 Host 规范引用或能确定性唯一解析的复合对象名。分页沿用相同资格；尚无真实路径能力时，`path` 模式不得虚假暴露，反馈能力不可用或只提供实际支持的结构查询。不得为本规格新建一套路径推理服务。

返回最小语义：对象/关系、类型、实际属性、来源线索、当前性、已知/候选/未知的结构含义及局限。实际被交付的 T 引用可作为中性 GROUNDS；关联 E ID 仍只是定位线索，直到实际交付对应 E。配置 `allow-pass vlan 120` 不是端到端实际转发证明。未找到边不等于证实没有路径，Host 不根据图查询成功自动建立 H 或 REFUTES。

### 4.4 `learn` — 按需领域知识

```yaml
learn:
  query: VRRP master election and advertisement validation on VRP
```

`learn` 支持 `query`（查找实际注册的相关 Skill）或 `skill`（已发放的准确 Skill 引用），二者互斥。若 query 返回多个候选，提供目录；精确匹配可直接物化实际 Skill 内容，明确实际加载的来源与覆盖。Host 不自动从不可信网络文本或不存在的 skill 生成官方规则。无相关 Skill 时明确无结果，Agent 可以继续利用已有知识或部分诊断。

Skill 是领域知识、命令使用及调查经验，不是网络现场 Evidence；不能凭 Skill 证明当前设备状态。可以帮助模型理解统计计数定义，但还要核对真实设备类型、版本及实际观察。Skill 内容依 01 有界呈现；后续动作若依赖 Skill 新内容，必须在它真实交付后再由模型作出，不得宣称同轮已生成的查询利用了新内容。独立查询与 Learn 同轮不必整组拒绝。

---
## 5. Scoping Primitives：有据结构更新与环境交接

### 5.1 `structure_update` — 补充或纠正已有结构

**认知问题：** 当前观测揭示了哪些有必要保存的网络对象、属性或关系？

自动 Parser 已能完成的结构提取不要求 Scoping 再手动复述。Agent 仅在有明确来源、解析缺口或需要纠正现有结构时提出更新；Host 按已有对象/关系注册表、类型、身份和来源执行。GDA/HVA 仅在真实授权允许时使用；否则通过合法定向发现补充结构。

```yaml
structure_update:
  objects:
    - object: {type: INTERFACE, identity: {device: CORE_SW_01, interface: Vlanif120}}
      attributes: {description: "<实际已观察到的描述>"}
      evidence: [E03]
```

对象类型、规范 identity 键、属性名及关系类型以上线注册表为准；示例仅展示语义，`description` 的占位符不是 Q1 已观察事实。若实际属性不受支持，不允许因为模型提供任意 JSON 键就写入图。结构写入可以包含：

| 操作 | 最小字段 | 约束 |
|---|---|---|
| 对象更新 | `object`（已有 ref 或 type+identity），`attributes`，`evidence` | 仅真实来源、合法类型、规范身份；按属性范围核定依据 |
| 关系补充 | `source`、`target`、`type`、可选 `attributes`、`evidence` | 两端已有正式引用或唯一可解析的规范身份，注册关系签名匹配；不能推断未证实物理连接 |
| 结构纠正 | `target`、可选 `attribute`、`reason`、`evidence` | 按已有权限修正错误投影/属性/关系；不删除不可变 Observation 或历史审计 |

同一更新中可显式使用规范对象身份绑定其端点，Host 在唯一可确定、注册表允许的前提下原子规范化；不引入模型自造 `local:` 引用。如果端点尚未正式存在且无法从已明确对象身份绑定，先创建对象并返回引用，下一轮建立关系。不同属性若依据不同，分开表达其依据范围；不默认共享所有在场原文作为依据。

一次 `structure_update` 是一个原子提交：任何关键字段、端点、来源或权限失败，整项不提交；返回已知错误。独立的其他工具动作不因此回滚。已提交图由原有权威 Topology Pool 管理，不能成为 E–C–H 第四类节点或 incident causal graph。Host 只核验已知确定性结构约束，不裁决“此结构是否导致故障”。

### 5.2 `handoff` — Scoping 返回环境认识

```yaml
handoff:
  summary: "Both devices have a relevant Vlanif120/VRRP instance; the observed states are recorded in the shared archive."
  unresolved:
    - "Actual peer advertisement forwarding is not established."
  limitations:
    - "Only the currently permitted devices and archived commands were investigated."
  evidence: [E01, E02]
  structure_refs: [T01, T02]
  reference_cues: [cap_03, cap_04]
```

| 参数 | 要求 |
|---|---|
| `summary` | Agent 已形成的环境认识；不是根因结论 |
| `unresolved`、`limitations` | 真实未知与调查限制；没有可省略或为空，不强制填满 |
| `evidence`、`structure_refs` | Agent 明确使用的实际交付依据，遵循 Cite；不得以纯文本或未交付材料冒充合法交接 |
| `reference_cues` | 可选材料线索，走 Locate；不授予 GDA 原文交付 |

Host 根据既有 Scoping 交接合法性与覆盖规则保存 ScopingResult；PARTIAL 可以交接，不以预算耗尽自动判拓扑完整。保留 `AUTONOMOUS_RETURN` / `HOST_ASSISTED_RETURN` / `HOST_FORCED_STOP` 的审计语义，真实退出类型由 Host 绑定，不由模型宣称。对已提交材料可确定性生成目录和结构索引（它们不是 Agent 已明确采用的认识依据），不自动扩展语义 summary。需要 Host-assisted 交接时必须保留实际来源和限制；没有模型合法表达的新认识不得由 Host 编造。GDA 不负责核销这里的 `unresolved`。初始与定向 Scoping 都由现有结果承载环境认识和缺口。

`handoff` 是终结当前 Scoping 调查的动作，默认单独调用。若同轮还要求结构更新，应先完成合法结构提交并把回执交给 Agent，再决定如何交接；不让尚未提交的结构被当成成功依据。预算/中断由既有受控收尾机制处理，不为凑最后一轮强制新结构写入。

---

## 6. Cognition Primitives：Hypothesis、Claim、Relation 的开放式更新

E–C–H 仍然是唯一共享认识工作区。下面定义的是对外写入原语，而不是新增认识类型。Host 负责机械绑定、实际引用资格、角色所有权和版本事务。四值语义沿用 00 §4 与 02 §5：`SUPPORTED / REFUTED / PROVISIONAL / UNDETERMINED`，未评价为 `null`，不是额外第五种状态。

### 6.1 `hypothesize` — 建立候选机制

工具把当前观测支持继续调查的暂定解释登记为候选。尚未确认的路径、因果条件及竞争解释可以作为下一步调查或 `verify` 的目标。候选生成不要求先写 Claim、获得独立报告或确定最终配置锚点。工具的实际 SDK 说明与 GDA Prompt 使用同一证据尺度。普通拓扑事实保持原有表达。

```yaml
hypothesize:
  hypotheses:
    - mechanism: "Duplicate real addresses on the two Vlanif120 interfaces may interfere with peer VRRP advertisement processing."
      rationale: "The duplicated configured address and dual-master symptom motivate this candidate; the processing mechanism remains unverified."
      fault_targets: [CORE_SW_01]
      grounds: [E03, E04]
    - mechanism: "A VLAN 120 forwarding interruption associated with CORE_SW_01 may prevent advertisements from reaching the peer."
      rationale: "Configured VLAN allowance does not establish operational L2 delivery."
      fault_targets: [CORE_SW_01]
```

每项必需 `mechanism`、`rationale`、非空的 `fault_targets`。归因对象必须处于 Case 允许的归因范围；它只是候选对象，Host 不推断或补全。`grounds` 可选，表示中性依据，必须通过实际 Cite 资格。新 H 的状态由业务契约初始化为 `null`，不是 Host 的支持判断。不接受自拟 `ref`、status、producer 或预先填写 REPORT。没有证据的新机制也可以提交；若 Agent 显式提供了非法引用，不静默丢弃后接受。Host 不要求多于一个 H，不按文本相似度合并两个实质不同的机制，也不自动从在场材料建立支持边。候选可以竞争或共同作用，不强制互斥。

`hypotheses` 列表为一个显式原子认识提交，保证 Agent 计划成组提出的候选不会因半写入而被误解。成功后返回按输入顺序对应的正式 H 引用及当前状态；失败返回全部可判断错误，任何项均未提交。若需要不同原子边界，应分为独立调用/轮次，不能由 Host 猜测哪些候选可以丢掉。

```yaml
outcome: SUCCESS
result:
  hypotheses:
    - {input_index: 0, ref: H1, status: null}
    - {input_index: 1, ref: H2, status: null}
```

下一次实际模型请求必须呈现已保存的对象内容和正式引用；只有收到该回执及所需目标信息后，才可调用 `verify`、`revise`、`relate` 等依赖 H 身份的动作。不存在创建 H 与委派新 H 的同轮临时 alias 协议。

### 6.2 `revise` — 修订全局 Hypothesis

```yaml
revise:
  hypothesis: H1
  status: PROVISIONAL
  rationale: "Both real IP addresses coincide, but the advertisement handling mechanism has not been established."
  grounds: [C1]
  reports: [R1]
```

`hypothesis` 为必需的既有 H 引用。可选修改 `mechanism`、`fault_targets`、`status`、`rationale`、`grounds`、`reports`；至少一个有实际语义的变化。更新 `status` 应有 Agent 给出的判断理由；`reports` 是 Agent 明确消费且适用于该判断的独立评价/局部反馈依据，不代表完整 RCA 已满足。需要完整机制独立支持时仍由 04/05 对报告范围及身份核定，不通过 revise 偷换报告范围。

- 省略 `status` 表示不改变现有综合评价；显式 `status: null` 表示撤回当前评价、回到未评价。`mechanism` / `rationale` 不接受无意义空文本；显式空 fault_targets 仅表示未知归因，保留授权限制，不可用来提交完整 RCA。
- `grounds` 是本次明确新增的中性依据，不重写历史真实依据；显式空列表不等于删除原图。方向性判断用 `relate`，不从 grounds 自动推导。评价对已提交报告的采用/处理要能在现有认识日志中追溯，不重复构建图边或复制 REPORT。
- 仅评价、理由、追加依据的修改，不使适用的机制报告因普通 revision 增加而无故失效。机制或归因对象实质改变时按 02 的保守版本绑定；不能把旧支持报告自动搬到新机制。若 mechanism 修改而未表达新的评价，目标默认将新机制的评价视为未评价（历史版本保留），不能无声继承旧 SUPPORTED；此处是版本隔离，不是 Host 判因果。若同时表达评价，按新目标核定依据及报告，不允许仍使用不适用旧报告。
- 对待撤回的候选，沿用既有 H 生命周期/历史记录；不将“暂不调查”强制编码为 REFUTED。若业务确需显式撤回而现有路径缺失，应在源码映射中报告，不新增假设状态机；不得物理删除历史认识。当前工具不要求 GDA 对每个未选 H 调用 revise。

Host 处理真实对象、生产者、所见目标版本及当前状态。若模型请求之后另一路修改了机制，不静默将原意图绑定到新版本；回传版本变化及合法恢复方式。成功回执包括 H、实际保存的变化、当前评价和机制是否已改变，及需要重新核定的报告可用性。模型无须填写版本号。HVA 不得调用此工具修改 GDA 全局 H。

### 6.3 `claim` — 局部认识的建立与独立评价

**认知问题：** 哪条局部认识值得跨轮或跨 Agent 复用？

```yaml
# 创建 C：无需自拟 ID，默认 create
claim:
  statement: "CORE_SW_01 Vlanif120 has configured VRRP priority 120."
  status: SUPPORTED
  rationale: "The inspected interface configuration explicitly contains the priority command."
  grounds: [E03]
```

```yaml
# 另一主体对既有 Claim 自己评价，不覆盖原生产者
claim:
  mode: evaluate
  claim: C1
  status: PROVISIONAL
  rationale: "The relevant address configuration was observed, but applicability to the claimed interval is not fully established."
  grounds: [E11]
```

| mode | 参数 | 语义 |
|---|---|---|
| `create`（默认） | `statement` 必需；`status`、`rationale`、`grounds` 可选 | 开放式局部命题；省略 status 为未评价；有评价时表达理由及实际依据 |
| `evaluate` | `claim`、`status`（可为 null）、`rationale`；可选 `grounds` | 当前真实主体对该确切 Claim 版本的评价，不改写他者判断 |
| `revise` | `claim`、修改后的 `statement`；可选评价、理由和依据 | 仅当前有合法内容修订权限时，形成可追溯的新版本；默认原生产者/明确合法继承主体，不允许其他角色暗改对方命题 |

Host 为 create 发放稳定 C 引用，内部记录生产者和评价来源。若 `status` 有评价，明确实际理由；不得只凭任意非空引用便宣称确定性语义正确。grounds 是中性来源记录，不自动生成方向性 SUPPORTS；若希望表明方向，可通过 `relate`。未评价 C 可以保存有价值的待查认识，但不能充当已核实事实。修改 statement 时旧评价不自动适用于新语义；按 02 版本边界处理。其他 Agent 可以提出不同 Claim 或对既有版本给自己的评价，不覆盖他者内容。具体既有 Claim 更新权限与版本落点需源码映射确认，若不支持合法同对象修改，可在目标审查中选择新 Claim 表达修订，不另建版本管理器。

`claim` 每次处理一个目标，避免在一个大型 `submit_claims` 中同时维护多个创建 alias、更新、跨对象边与评估字段。它可与后述 `relate` 配合，但对新生成 C 引用的关系必须等正式回执后再提交。HVA 可直接报告有据的原子命题。GDA 使用已交付 Evidence 和已有 Claim 形成假设，常规菜单不提供 Claim 写入。Host 可按当前适用评价的已提交依据投影 Evidence → Claim 中性 GROUNDS。Claim → H 的认识作用由 Agent 明确表达。

### 6.4 `relate` — 明确材料对目标认识的作用

```yaml
relate:
  target: H1
  relations:
    - source: C1
      kind: GROUNDS
      reason: "The duplicated configured address motivates the candidate."
    - source: E15
      kind: REFUTES
      reason: "<仅在实际证据能够反驳该具体机制条件时填写真实理由>"
```

第二项为语义占位示例，不代表 Q1 已取得 E15 或真实反证。`target` 必须是已提交且获准使用的 C/H；`relations` 为非空列表；每项 `source`、`kind` 必需，方向性作用应明确 `reason`，中性来源可省略理由（若意义明确）。源和目标使用实际交付版本；不接受尚未签发的模型自拟 H/C。端点规则沿用 02：

| 源 → 目标 | GROUNDS | SUPPORTS | REFUTES |
|---|:---:|:---:|:---:|
| 原文 E / 事实 F → C/H | ✓ | ✓ | ✓ |
| C → C/H | ✓ | ✓ | ✓ |
| 已合法交付 T → C/H | ✓ | — | — |
| Capture / Receipt / REPORT / H 作为源 / 其他端点 | — | — | — |

同一 target 的一组关系原子提交；理由表达联合证据作用时，不引入超边。Host 校验实际来源、角色、当前性、端点、闭包、真实生产者；复用已有关系唯一性规则，重复同义中性来源不复制为多套 `basis` / `grounds` / `edges` 权威记录。Host 不用边计数自动设置 C/H status，也不把 `REFUTES` 局部作用当作整个机制已经被证伪。REPORT 的引用只在认识采用/协作/结案业务记录中表达，不能成为第四类 E–C–H 节点。

### 6.5 认知动作的事务与最小可用路径

| Agent 真实需求 | 最小工具序列（示例，不是固定 workflow） |
|---|---|
| 仅提出未经评价的解释 | `hypothesize` |
| 新建一个有依据的局部认识 | `claim`，可带 grounds |
| 用证据直接关联已存在 H | `relate`，无需先创建 Claim |
| 修订 H 状态并消费报告 | `revise`，说明理由、明确采用的报告 |
| 建 C 再将 C 作为对 H 的方向性依据 | `claim` → 正式回执 → `relate` |
| 直接形成独立 REPORT | `report`，不强制先 claim / relate |

同一个自然动作不要求同时提交全图、支持列表、反证列表、完整报告和结案。已合法保存的 C/H/R 可在后续失败时恢复。认知动作原子性以动作明确提交的范围为界，不能为减少 SDK 次数把不确定语义拼接成一张大事务试卷。

---

## 7. Collaboration Primitives：Goal、调查范围与独立报告

本章冻结 03 的认知入口及必要语义。04 细化 Goal/Assignment/REPORT 持久化、调度、覆盖、作用域、资源租约及复用。03 不提前决定单报告多评价或同 Goal 多报告的内部表示，也不新增 Assessment。以下示例字段名是对外业务接口候选合同，04 确定后仅作一处对齐，不创建双轨。

### 7.1 `verify` — 命题驱动的验证委派

```yaml
verify:
  target_hypotheses: [H1, H2]
  coverage: premise
  purpose: distinguish
  question: "Do relevant VRRP advertisements reach the peer interface over VLAN 120, or is the observed receive failure earlier in the path?"
  rationale: "Different arrival evidence could distinguish an address-processing failure from L2 isolation; the mechanisms need not be mutually exclusive."
  focus_devices: [CORE_SW_01, CORE_SW_02]
  reference_cues: [cap_01, cap_02, cap_03, cap_04]
```

| 参数 | 类型/约束 | 认知含义 |
|---|---|---|
| `target_hypotheses` | 非空已提交 H 引用列表 | 验证关联的候选；distinguish 至少两个真实目标，不强制其他目的有两个 H |
| `coverage` | `premise` 或 `full_mechanism` | 请求验证范围；不等于实际 REPORT 已覆盖该范围 |
| `purpose` | `confirm` / `challenge` / `distinguish` | 认知目的；确认不意味着只找正证，挑战不意味着必须 REFUTED |
| `question` | 非空可调查命题/问题 | 验证什么，完整机制时应清楚指向该机制与症状 |
| `rationale` | 非空简短理由 | 该问题为何对当前诊断有价值；不要求填写预定义 expected_decision_impact 表 |
| `focus_devices` | 可选设备/对象起点 | 提示调查起点，不是最终授权闭包，不是 fault_targets |
| `reference_cues` | 可选 Capture/获准定位的知识引用列表 | 非必要的定位线索，不是认知依据，不是 HVA 白名单 |

局部 Claim/前提可用问题中的明确命题及相关已提交 H 表达；若 04 确认存在不依赖某 H 的合法局部 Goal 或需要显式 Claim 目标，按其目标契约补充明确引用，不把 `question` 当作独立 Question 工单。当前优先冻结 Q1 等 H 驱动验证入口；不引入无界的任意 Agent 任务派发。

完整机制验证例：

```yaml
verify:
  target_hypotheses: [H1]
  coverage: full_mechanism
  purpose: challenge
  question: "Does the duplicate real IP mechanism account for the observed VRRP dual-master on VLAN 120?"
  rationale: "Check causal adequacy and material counterevidence before considering complete diagnosis."
```

不含 `cli_reads`、精确命令 grant、`parent_goal_ref`、assignment ID、mechanism hash、内部 targets 授权清单等；Host 负责绑定。GDA 不需要逐项规划 HVA 的读法。HVA 自己决定是否先 `look`、`explore`、`learn` 或 `observe`。调查范围和归因范围按 00/04 分开；不会自动授权所有邻居。

P2 的生产 `verify` 绑定至少一个已提交且已交付的候选版本，接受命题、理由、覆盖与目的。`focus_devices` 和 `reference_cues` 是可选调查起点。Host 从候选归因设备和有效起点核定 Assignment。HVA 在 Assignment 内自主选择只读操作，由 Host 与 Gateway 逐次核验。命题特有的必需范围表达仍有待 C02 确认。当前完整机制验证仍绑定单个候选，原因见 04 的多目标报告合同。

### 7.2 可选线索无效时怎么处理（D4 的关键）

以下规则是本次对 02 §9.2 未决项的选择：

| 情况 | 目标行为 |
|---|---|
| cue 可定位且获准披露，GDA 未读正文 | 合法，按 Locate 传递提示；不要求 GDA/HVA 的 Cite |
| cue 已读、正文折叠或不在目录 | 仍合法；不再做当前摘要成员判断 |
| 某个非必要 cue 拼错、过期或不可披露 | 对该 cue 给出安全的逐项 warning，明确未采用；不因该提示失败而拒绝其他合法必要字段满足的 Goal |
| focus_devices 含未授权对象 | 不自动扩权；若只是可选起点提示，可安全忽略并反馈；若问题必需该对象且任务不能受权执行，明确 BLOCKED 或拒绝未满足的必要目标，不能偷换命题 |
| 必需 H 未提交、失效、对象错、问题与请求覆盖不合法 | 拒绝 Goal 接受，明确错误；不得以忽略提示为由丢弃必要目标 |
| 把非法事实依据伪装成 cue | cue 只能指路；不能把其中未交付事实视为已建立依据或授予 Citation |

如果 `question`/`rationale` 明确规定某份材料必须使用或某个范围是实质验证条件，它已不是可以无损丢弃的非必要提示。Host 不擅自改写 Agent 意图；对机械可识别的必要限制按 04 校验，无法确定时保守反馈需要明确目标/范围，而非凭语义猜测扩权。对越权 cue 不透露其是否真实存在或具体内容。

示例回执：

```yaml
outcome: SUCCESS
result:
  goal: G1
  state: accepted
  accepted_cues: [cap_03]
  warnings:
    - {field: reference_cues[1], code: CUE_NOT_AVAILABLE, message: "This optional cue was not forwarded."}
```

SUCCESS 仅表示 Goal 已合法接受并持久化，不表示 HVA 已启动、调查完成或机制成立。实际同步/异步调度按现有 Host 及 04 确定；若 GDA 等待 HVA 完成后才再次唤醒，下一 Workbench 仍须区分 accepted、assignment、started、report/failed、delivery 等真实事件。任何已接受 Goal MUST 派发或明确 BLOCKED，不允许消失。若无法绑定目标或缺乏必需资源，返回清楚的执行结果，不制造假 REPORT。

### 7.3 `request_scope` — 仅在实际调查权限不足时请求核定

```yaml
request_scope:
  devices: [ACCESS_SW_03]
  rationale: "The assigned question concerns the VLAN 120 path; the currently known topology suggests that this device may carry the relevant link."
```

示例设备为假设性起点，不是 Q1 真实拓扑。`devices` 非空、`rationale` 明确；仅针对当前任务的可读调查范围扩展，由 Host 核定父级 Case 授权、任务范围、能力、资源及限制。成功只返回实际新增范围及必要限制，不改变 fault_targets、RCA 归因约束或历史引用资格。未获父级授权时 BLOCKED；不能依模型请求自动批准；不得要求 GDA 再为 HVA 作一次命令审批。

HVA 在已经合法核定的范围内**直接 `observe`**，不应使用 `request_scope` 为每条 CLI 开闸，也不需要 `request_verification_read`。当前 GDA `revise_scope` 若涉及不同的 Case 任务/归因范围业务含义，不能简单当成读取扩展删除，必须经源码映射明确保留其必要保护；本工具不允许自行修改用户归因限制。04 定义实际范围扩展与拒绝政策，03 不建立新的审批流程。

### 7.4 `request_discovery` — 有界定向环境发现

```yaml
request_discovery:
  question: "Which known links or intermediate devices are associated with VLAN 120 between the investigated interfaces?"
  focus_devices: [CORE_SW_01, CORE_SW_02]
  rationale: "The existing partial graph does not establish operational forwarding."
```

仅在已有真实定向 Scoping 路径、任务授权和预算允许时暴露。目标是补充环境结构/材料，不是把 HVA 的独立评价转交给 Scoping。Host 绑定父任务、实际范围、资源并使用既有 REQUEST/HANDOFF 语义；Scoping 返回环境认识和材料目录，不能写全局 H 或代替 HVA 产生 REPORT。不得借定向发现突破 HVA assignment 范围；结果需向接收主体独立交付。若相关能力未真实可执行，不提供此工具。当前 `delegate_scoping` / `request_discovery` 的协作接口仍由 04 和后续工作包处理。

### 7.5 `report` — 独立评价的表达，不是执行审计表

HVA 的报告动作默认单独提交。以下为 03 选定的 Agent-facing 语义形状；04 负责多目标报告持久化的正式表示及适用性。

```yaml
report:
  evaluations:
    - target: H1
      coverage: premise
      proposition: "Whether the duplicate real addresses are configured on both peers"
      status: SUPPORTED
      rationale: "Both inspected interface configurations contain the same real address. This is a configuration premise, not proof of dual-master causation."
      basis: [E11, E12]
  summary: "The requested discriminator remains unresolved; configuration premise is established."
  unresolved:
    - "Actual advertisement arrival and processing are not distinguished by the available observations."
  limitations:
    - "Relevant packet-level information has not been established as available."
```

以上 E11/E12 是假设 HVA 已独立取得的引用，仅用于目标接口推演。`evaluations` 表达实际作出的评价；每项包含目标（由 assignment 核定）、实际 coverage（不得把 premise 写成完整机制）、必要命题、四值 status（无评价时可空）、理由及实际依据。对单一 assignment 可确定目标，Host 可绑定，无须填写内部 Goal/assignment ID；多 H 时必须明确每个评价对应的正式目标，不能使用 `REFUTED_H1_SUPPORTED_H2` 等复合状态。若问题本身未决，可以在实际目标问题层明确 UNDETERMINED；不能通过 `purpose=distinguish` 自动给所有 H 相同 verdict。报告表达应当区分“已经支持的前提”“当前完整机制评价”“仍缺什么”。

`summary` 为 Agent 的实际结论；`unresolved`、`limitations` 说明真实重要缺口；可选 `suggestions` 仅表达 HVA 自己提出的后续调查方向，Host 不生成。可选 `claims` 等已提交共享认识引用仅在真正被采用时使用；不在 REPORT 内重复提交整图。若报告引用 C/R 等认识，按 02 直接引用与历史闭包规则核定，不能仅复述 GDA 的结论就声称独立支持。完整机制独立评价必须具有 HVA 合法取得的真实依据。若没有形成认识，允许空评价列表/明确 null 并说明限制，是否构成正式报告由 04 的实际执行与业务契约核定；不得填造依据或用 REFUTED 表示失败。

Host 从真实 assignment 绑定身份、目标版本、执行记录、资源状态、持久化及交付；`execution_outcome` 由真实运行与合法结束结果确定，不接受 Agent 自报成功/生产者。HVA 可以表达尚未完成的调查与原因，但不能自行宣称 Host FAILED / COMPLETED。报告保存成功不等于 GDA 已收到，报告实际交付按 02；Host 失败反馈不能伪装为 REPORT。中间合法 C/R 不因 report 拒绝或失败而被回滚。04 应细化报告对象组织、报告终止状态及中断的部分结果回传，不能恢复 Assessment 或新增强制证明计划。

---

## 8. Diagnostic Response Primitive：respond 与独立 gate

**P3 生产补记。** Native SDK 始终使用一个独占 `respond`，提供 `complete`、`partial` 和 `abstain`。完整响应显式采用 `selected[].reports`，每个选中 H 的 `anchor` 只填写一个 `evidence`。直接依据接受已交付的 Span、实质 Evidence 和有合法闭包的当前 Claim。Host 绑定来源和版本。单症状可以只提交一段因果解释，多症状需要明确 Task ID，多个 H 与多个症状有歧义时显式关联。聚合反馈沿用准入和纠偏包络，使用精确路径及 `unchecked`。终端视图仅提示现有响应分支。评分格式按实际 `OutputSpec` 显示，只有评分入口的 complete 需要评分行。

`respond` 是 GDA 的唯一目标诊断出口。它表达认识产物，而非停止原因编码。业务准入由 05 细化，不削弱 00 §9.2。当前 `conclude` / `abstain` 的合法内部业务能力可以复用，但目标对外不并行保留三个同义终态工具。

### 8.1 Partial Diagnosis（一等产物）

```yaml
respond:
  decision: partial
  summary: "The duplicate configured real IP and dual-master states are supported, but their causal connection is not established."
  hypotheses: [H1, H2]
  basis: [C1, C2, E03, E04]
  reports: [R1]
  unresolved:
    - "Advertisement arrival versus processing failure remains unresolved."
  limitations:
    - "Current observations do not establish the discriminator."
  follow_up: "Seek evidence of advertisement arrival or the relevant operational L2 path if available."
```

`decision=partial`、`summary`（有实质诊断价值的当前支持认识）、实际依据 `basis` 或合法 `reports` 为基本语义。`hypotheses` 可选：已有配置级/局部有效认识即使尚未形成正式 H，也不应仅因缺 H 丢失；若选择候选，要明确其不确定性。`unresolved`、`limitations` 根据实际实质缺口表达，不能只填空模板；`next_investigation` 在有意义时表达必要后续调查，不要求凭空猜命令。`reports` 表示真实消费的独立反馈，局部/PROVISIONAL/UNDETERMINED 可用于部分诊断；不能借此视为完整机制获得独立支持。直接依据与报告闭包不要求重复复制所有底层 Evidence。

Host 校验真实来源、已交付及用途、身份和归因约束，保存正式部分诊断。不能因为完整 gate 未满足而拒绝所有 Partial，也不能把合法执行失败解释成因果已经穷尽。若没有实质依据，应选择 abstain；Host 不自动将任意失败 conclude 转换为有因果内容的 partial。05 明确部分诊断的最终字段及保守收尾策略。

### 8.2 Complete Diagnosis（保留正式独立准入）

```yaml
# 反事实接口示意，R2 并非本批 Q1 已存在的 SUPPORTED 报告
respond:
  decision: complete
  summary: "<Agent 明确给出当前症状的完整因果解释及证据支持的配置级根因>"
  selected:
    - hypothesis: H1
      reports: [R2]
      anchor: {device: CORE_SW_01, object: Vlanif120, entry: "<原文中的条目>", evidence: E03}
  basis: [E03, C1]
  explained_symptoms:
    - "<明确说明任务症状如何由所选机制解释>"
```

目标最小认知内容：所选 H、明确采用的报告、实际配置锚点、因果及症状解释、实际证据依据；存在重大竞争解释时说明其处理与剩余不确定性，不要求重复整个 Hypothesis Set。若唯一症状，可将明确的解释语句确定性关联到唯一症状身份，无需模型复制内部 symptom ID；多症状必须能明确每个被解释的症状，Host 不能从唯一身份自动生成“已解释”断言。配置对象可唯一解析时自动绑定规范 ID；不得替 Agent 猜配置条目。可选 `alternatives` 只引用已提交、已交付的当前未选 H，表达处置理由及依据；无足够解释时应部分诊断，不通过省略字段伪造完整覆盖。05 明确最终最小字段及已有 RCA DTO 的构造办法。

每个 selected H 必须具有实际已持久化、已向 GDA 合法交付、当前适用、覆盖完整机制且为独立 SUPPORTED 的真实 HVA REPORT，由 GDA 明确采用。R1 局部、其他 H、旧机制、仅 PROVISIONAL 或 Host FAILED 均不能代替；后来同一机制有效完整 REFUTED 不得被选择旧 SUPPORTED 绕过。完整结案还需合法归因与锚点、来源、症状解释等。Host 提前在 Affordance 显示未满足的确定性条件，但最终仍核定实际选择，不能因工具出现就保证可完成。

完整结案失败应一次反馈所有独立可判定的问题及合法出口。例如实际缺完整报告就明确显示 `INDEPENDENT_FULL_MECHANISM_SUPPORT_MISSING`，不要让模型先填精确内部症状 ID，再填锚点，再填报告，最后才知道 gate。若 H ID 不合法导致无法查其报告，则说明该项未检查，不凭空列出可用报告。GDA 可选择修订、补查或主动部分诊断。不得由 Host 自动选择报告或替代 Agent 的语义判断。

### 8.3 Abstention（弃权）与执行停止

```yaml
respond:
  decision: abstain
  summary: "No sufficiently supported diagnosis has been established."
  limitations:
    - "<真实可访问材料不足或尚未获得实质解释的原因>"
```

弃权不要求生成根因或伪造完整解释；可包含真实尝试、仍缺依据、相关已有认识。`decision=abstain` 是 Agent 表达的认识结果，不等于 Host 任何停止事件。预算、机械失败、权限阻塞、时限、主动结束等实际 stop_reason 由执行层记录。Host 若被迫停止而没有合法 Agent 响应，保存已提交有效认识及真实停止原因；不冒充 GDA 新生成正式 partial/abstain 内容。05 细化终态映射。

`respond` 默认单独调用，且一个终态动作只提交一次实际决定。完成准入与持久化前不得宣称已结案；拒绝不删除既有诊断认识或合法交付。

---
## 9. Native Function Calling Runtime：批次、依赖及事务

### 9.1 一次模型交互的真实执行边界

```mermaid
sequenceDiagram
    participant M as Model
    participant H as Host
    participant K as Existing persistence / tools
    H->>M: Stable tools + final Workbench request
    M-->>H: Actual response envelope / tool_calls
    H->>K: Confirm delivery (02), persist actual coverage
    K-->>H: Delivery commit confirmed
    H->>H: Decode calls, bind actor, validate fields and dependencies
    H->>K: Execute only admitted actions with actual budgets
    K-->>H: Committed results / actual errors
    H->>H: Construct per-call feedback, schedule material presentation
    H->>M: Next Workbench (unless valid terminal / dispatch boundary)
```

正常动作不得绕过 02 的实际交付确认。模型可以在第一次看到 E03 的请求中立即提交引用 E03 的 Claim；Host 先持久化该次真实交付再准入，不要求 Agent 额外 ACK。参数不合法的响应，只要完整可信信封可确认交付，仍保留交付记录；业务拒绝不能回滚真实交付。

Host 不执行模型的自由文本建议，不将自然语言中的命令视为 Function Calling。没有合法工具调用的回复应按角色/现有执行政策明确反馈，不自动解析成另一种工具协议；若实际回复仅有自然语言，不能伪造提交/结案。当前不引入额外规划模型或 JSON 提取重试 Agent。

### 9.2 三种依赖，不能用工具名字替代

| 依赖 | 示例 | 规则 |
|---|---|---|
| 身份依赖 | `hypothesize` 创建 H 后 `verify(H)` | 等正式提交回执并交付，不允许同轮自拟 ID 或 local alias |
| 知识依赖 | `look(E03)` 后才能判断其具体内容 | 必须先实际交付，再由模型表达判断；Host 顺序执行也不能补出本来未知的新知识 |
| 状态/事务依赖 | `revise(H1)` 改机制后 `respond(complete,H1)` | 按已提交、已交付的正确版本重新决策；不自动绑定未来状态 |

独立性以实际请求的读写集合、目标身份、授权、资源及相位边界判断，不由工具名的历史组合表决定。Host 不进行开放式语义依赖推断：对不能确定独立性、存在同目标写入或待返回身份的动作采用保守分轮。工具返回结果不自动传入其他同轮参数；不引入通用 DAG planner、依赖脚本、临时变量语言。

### 9.3 批次默认政策（确定性、保守而不僵硬）

| 同轮组合 | 默认行为 | 原因 |
|---|---|---|
| 多个 `look` / `explore` | 逐项独立准入和执行；可顺序或受控并行 | 读取已存在知识，不要求纯归档批次 |
| 多个 `observe` | 各自授权与预留预算；只在现有底层安全并发时并行，否则顺序 | 不必因为一个设备命令失败否决其他合法读取 |
| `learn` + 独立 `look`/`observe` | 可以逐项执行；明确已生成动作未消费新 Skill | 不强制 Skill 单独一轮；依赖新 Skill 的决策下一轮 |
| `claim`/`relate`/`revise` + 独立读取 | 允许可证明独立且依据在请求前已合法取得或本次模型输入已确认的动作 | 不以刚安排的 look/observe 输出为既得依据 |
| 多个独立认识写入 | 若目标不冲突、依据与版本固定、可证明无依赖，允许独立事务；否则将冲突写入拒绝并反馈 | 不强制任意多写，也不需要全局批次大事务 |
| 新 H/C + 使用新身份的 `verify`/`relate` | 不允许依赖部分；先保存合法独立创建（若可独立执行），再返回正式引用 | 无临时 alias 或同轮新身份绑定 |
| 两个写入同一 H/C 或相互依赖修改 | 默认拒绝该冲突组；若单个工具已定义原子组，则在工具内部按该契约处理 | 防止先后覆盖、版本错配和隐含语义改变 |
| `verify` / `request_discovery` / `request_scope` | 每次响应默认至多一个改变协作/授权范围的动作；可以保留与它确实独立的安全查询，但若新观测、版本或范围改变会影响 Goal 核定则要求分轮 | 真实派发/权限变化是运行边界，不是普通 Pool 读取 |
| `handoff` / `report` / `respond` + 其他动作 | 终态动作默认必须单独；混发时拒绝终态及同组有写入依赖的动作，仅可执行能够确定独立的安全非终态查询 | 不能在未消费新结果时终止，也不能先终止再执行读/写 |
| 未知工具或无效参数 + 其他独立动作 | 对非法项明确拒绝；其余只有在权限、预算与独立性均确认时继续 | 防止一次拼错拖垮整个合法调查，也防止未知依赖被猜测 |

不要求为了实现上表而建设并行执行框架。默认可按模型调用声明顺序逐项执行，在已有安全并发能力上优化；顺序执行不等于模型获得中间结果。若并行读预算不足，必须在实际调度前以真实账本原子预留，不能让多个检查同时看到同一余额。并发结果反馈仍按输入顺序关联。底层执行失败时释放未实际消费的预留（按既有政策），实际已发生开销不被退款或隐去。

### 9.4 批次与原子提交的层次

区分三个概念：

1. 一个模型响应包含的多个 native tool_calls；这不是全局数据库事务。
2. 单工具参数内部的独立检索项（例如 `look.refs`）；目标为逐项回执，不保证全部成功。
3. 单工具明确的认识事务（例如一个 `hypothesize.hypotheses` 组或 `relate.relations` 组）；默认全部通过才提交，拒绝不能残留半组认识。

Host MUST 明确每个工具/子项的 outcome 及已提交结果，不自动回滚其他已成功的独立动作，也不把未提交原子组描述为部分已创建。若某组失败，模型只需纠正对应组，不必重发先前成功动作。若动作可能已发生外部读取但归档/持久化失败，分别记录真实执行和提交失败，禁止伪造成功材料。

### 9.5 典型批次正反例

**例 A：合法混合调查（对 D5）。**

```yaml
assistant_tool_calls:
  - {name: learn, arguments: {query: "VRRP receive counter semantics"}}
  - {name: look, arguments: {refs: [cap_03, cap_04]}}
  - {name: observe, arguments: {device: CORE_SW_01, command: "display vrrp verbose"}}
```

若这些动作均在授权内且无依赖，分别执行。新 Skill 是否有对应设备资料、读命令是否支持、实际原文是否完整，分别返回真实结果。不得因 Learn 出现在批次而拒绝全部；不得宣称 `observe` 已利用刚刚查询的 Skill。

**例 B：不合法同轮新 ID。**

```yaml
assistant_tool_calls:
  - name: hypothesize
    arguments:
      hypotheses: [{mechanism: "Candidate mechanism", rationale: "A plausible symptom explanation"}]
  - name: verify
    arguments:
      target_hypotheses: [local:new_hyp]
      coverage: full_mechanism
      purpose: confirm
      question: "Does the candidate explain the symptom?"
      rationale: "Obtain an independent assessment."
```

目标 `local:new_hyp` 不合法。若创建动作独立合法，Host 可先提交并返回正式 H；verify 拒绝且不签发 Assignment。下一轮由 GDA 使用实际获得的 H 再决定委派。不能替它把 `local:new_hyp` 猜成新 H，也不能因为委派错误回滚独立成功的候选。

**例 C：读取与认识依据的错位。**

```yaml
assistant_tool_calls:
  - {name: look, arguments: {refs: [cap_09]}}
  - name: claim
    arguments:
      statement: "An uninspected value equals X."
      status: SUPPORTED
      rationale: "It appears in cap_09."
      grounds: [cap_09]
```

`look` 可合法获取内容；`claim` 拒绝 Capture 作直接依据，不能因为读取在顺序上先执行就自动生成 Cite 权。若模型在当前真实请求中已经获得 E03，引用 E03 的 Claim 则可受理，即使 E03 以前没有历史 Receipt（先执行 02 的确认提交）。

**例 D：终态混发。** `revise(H1, mechanism=...)` 与 `respond(complete, H1)` 同轮不能在旧报告上强行提交新机制 RCA。要求分轮，显示机制变更及当前 gate；若同组存在有依赖写入，拒绝该组，不产生终态。禁止通过“按顺序执行”绕过实际报告版本绑定。

---

## 10. Feedback Contract：一次给出可恢复的真实结果

### 10.1 统一的对外反馈语义

反馈是 Workbench `feedback`/近期交互的真实投影，不是第四个持久化状态空间。定义轻量通用包络，具体每工具 `result` 仅含当前动作需要的信息，内部审计可以更完整。

```yaml
action: look
outcome: PARTIAL
result:
  items:
    - {input_index: 0, ref: cap_03, outcome: SUCCESS, material_refs: [E03], presentation: scheduled}
    - {input_index: 1, outcome: RECOVERABLE_ERROR, code: UNKNOWN_REFERENCE}
errors:
  - field: refs[1]
    code: UNKNOWN_REFERENCE
    message: "The requested reference cannot be resolved in this task."
    repair: "Use a known material reference or search the authorized catalog."
    candidates: [cap_04]
```

`action`/调用关联由 Host 产生，SDK 原生 tool message 中的 tool_call_id 由 Host 对应真实调用，不要求模型重复填写。`outcome` 是工具执行回执，不是独立 REPORT 的 `execution_outcome`、认识四值、Case stop_reason 或最终诊断类型。

| 工具 outcome | 含义 | 例子 |
|---|---|---|
| `SUCCESS` | 该意图在其阶段真实执行/提交成功 | H 已创建，合法材料窗口已准备呈现，Goal 已接受 |
| `PARTIAL` | 允许独立子项的动作仅部分完成，明确成功与失败项 | 4 个 Capture 中 3 个可读取，1 个不可得 |
| `RECOVERABLE_ERROR` | 参数、引用、类型、可修复依赖或可恢复版本错误，动作未完成 | 未知合法引用、缺字段、需要先获取新目标 |
| `BLOCKED` | 当前权限、能力、资源或任务边界不允许；当前动作未执行/不能完成 | 设备不在父级授权、没有独立报告支持 complete |
| `FAILED` | 实际执行、传输、完整性、持久化等失败 | CLI 失败、归档 digest 错、事务失败 |

上述五类是**对外结果语义**，不是要求建设新的内部枚举体系或状态机；可以映射现有执行代码。具体 stop 与 progress 规则由 05 确定。`SUCCESS` 不等于发生了新调查进展，不等于模型已实际收到随后准备呈现的正文，更不等于认识为 SUPPORTED。`PARTIAL` 工具回执也不是 Partial Diagnosis。报告评价 `UNDETERMINED` 可以对应一次成功报告动作。

### 10.2 错误字段、可执行修复及信息安全

每个错误至少包含可读原因、相关字段/目标及安全的恢复方式（若存在）。对于无法独立判断的后续条件，显式列入 `unchecked`，避免假装验证完成。可选 `candidates` 必须来自当前主体已授权可发现的真实值，不生成不存在的候选，不泄露他 Case、他 assignment 或未授权对象。错误响应不重放完整内部 Schema、巨大引用白名单或完整原文。

| 对外错误语义（建议稳定代码） | Agent 可得到的反馈 | 不得采取的自动补全 |
|---|---|---|
| `INVALID_ARGUMENT` / `MISSING_ARGUMENT` | 具体字段、允许形状 | 静默补造语义字段 |
| `UNKNOWN_REFERENCE` / `AMBIGUOUS_REFERENCE` | 可合法解析的候选、如何 look/explore | 猜测对象、把同名接口混淆 |
| `REFERENCE_TYPE_MISMATCH` | Capture 定位、E/C 等依据的使用差异 | 强制模型拼接内部 receipt/span |
| `CONTENT_NOT_DELIVERED` | 需要获取的实际内容层/范围 | 把折叠等同未交付；为 metadata 发全文 Receipt |
| `RANGE_NOT_COVERED` | 实际覆盖与需要的范围 | 自动扩大旧 Evidence 身份 |
| `NOT_APPLICABLE` / `TARGET_VERSION_CHANGED` | 该用途不适用的真实原因、可获取当前对象 | 默默重绑新机制、复活旧报告 |
| `OUTSIDE_AUTHORIZED_SCOPE` | 当前操作不能执行、合法扩展入口（若有） | 泄露对象存在性、绕开父级授权 |
| `CAPABILITY_UNAVAILABLE` / `BUDGET_EXHAUSTED` | 能力或实际剩余额度限制 | 伪造新读、借其他角色资源 |
| `DEPENDENCY_NOT_READY` / `CONFLICTING_BATCH` | 哪些操作需正式 ID/新交付/分轮 | 自动同轮 alias、猜依赖 |
| `CUE_NOT_AVAILABLE` | 可选线索未转发（warning） | 将非必要 cue 变成必填依据或越权 handoff |
| `INDEPENDENT_FULL_MECHANISM_SUPPORT_MISSING` | 所选 H 的正式完整机制独立支持缺口 | 自动采用其他 H/旧版本/局部报告 |
| `TOOL_EXECUTION_FAILED` / `SOURCE_UNAVAILABLE` | 实际错误、来源或真实限制 | 当成配置不存在或 REFUTED |
| `DELIVERY_COMMIT_FAILED` / `COMMIT_FAILED` | 哪些执行已发生、哪些尚未确认提交及安全恢复条件 | 伪造成功回执、重做已提交对象 |

这些是本文规定的 Agent-facing 错误类别及建议代码，不要求一对一新增内部 error class；后续映射应把现有 `INVALID_SPAN_REFERENCE`、`EVIDENCE_NOT_DELIVERED`、`INVALID_VERIFICATION_BATCH` 等对齐到实际原因，保留审计原码。不得只返回宽泛的 `INVALID_ACTION` 使 Agent 猜测。

### 10.3 纠偏示例：一次报告全部已知错误

```yaml
action: respond
outcome: BLOCKED
errors:
  - field: selected[0].reports
    code: INDEPENDENT_FULL_MECHANISM_SUPPORT_MISSING
    message: "R1 evaluates a premise only; it is not a current SUPPORTED full-mechanism report for H1."
  - field: selected[0].anchors[0].object
    code: AMBIGUOUS_REFERENCE
    message: "The interface name alone does not identify a device."
    candidates: [CORE_SW_01::Vlanif120, CORE_SW_02::Vlanif120]
  - field: basis[1]
    code: REFERENCE_TYPE_MISMATCH
    message: "A capture reference locates material; cite a delivered evidence or claim reference."
unchecked:
  - "Anchor-specific validation awaits resolution of the object."
```

示例候选必须以实际当前授权为前提；观察对象可能包含 CORE_SW_02，但归因对象仍需额外核定，不能因候选可见就认为可用于 RCA。Host 在可独立判定范围内同时返回问题，不按字段试错顺序逐次拒绝。若一个错误使整项无法解析，不能虚构其下游错误。Affordance 也要提前显示已知 gate 缺口，但不能代替 Agent 选择下一步或自动降级为 partial。

### 10.4 协作失败回传必须说明真实原因

HVA 执行失败时，GDA 必须能够区分：Goal 未被接受、Assignment 已签发未启动、HVA 启动但工具调用失败、报告被拒绝、报告已保存但未交付等。不能仅把一次最后的交互错误压缩成 `INVALID_VERIFICATION_BATCH`。沿用 01/02，下一 Workbench 应同时呈现实际 execution_outcome、真实主要阻塞、相关最近交互原因、已合法提交的认识引用以及 `report=null`（若没有真实 REPORT）。这是一份执行反馈，不是新的 Assessment。已合法提交的报告也不可仅通过 report ID 宣称已被 GDA 消费。

---

## 11. Recovery, Idempotency, Budget and Prompt

### 11.1 错误恢复的默认原则

机械纠偏是可恢复的执行错误，不是认知策略。Host 可在既有重试及资源上限内再次唤醒同一角色，提供最小必要错误反馈和已提交回执。禁止新增 Recovery Agent、字段修复 LLM 或强制认知相位。

- 机械错误不计为有效调查进展，不清零 `NO_PROGRESS`；纯机械失败冻结调查停滞计数，由独立重试上限约束。
- 混合批次中真正获得的新材料/合法认识/有效协作事件，按 05 的可观察进展规则计算；不能用一个合法但无关的查询掩盖重复同类错误，也不能因一个错误否定真实已发生的进展。
- `SUCCESS` 查询无新可观察材料可以记作执行无进展，不能宣称认知没有变化；Agent 可能通过已读材料形成新的机制。Host 不计算语义收敛分数。
- 权限不足、预算/时间不足及来源不可得应明确 BLOCKED，真实网络/事务失败明确 FAILED；不通过无穷重试把 BLOCKED 变成可执行。具体何时终止、是否还有其他合法行动、收尾预算由 05 确定。
- 不在一次错误后立即强制进入仅 propose/abstain 的认知锁；必要的关闭菜单仅用于真实执行终止边界，并保证合法诊断/报告出口。首交接 Read Gate 退出是目标架构决策，不通过本规则隐式恢复。

### 11.2 幂等性与崩溃恢复

必须区分模型调用尝试、工具执行尝试、业务提交与交付确认。使用现有持久化 invocation、可信 tool_call_id / call index、请求 digest 及业务身份进行可确定关联；不能信任模型自报 ID。下列为行为要求，不新建独立幂等性 Manager：

| 场景 | 目标行为 |
|---|---|
| 同一响应/工具动作因恢复被重放 | 若已有可靠已提交记录，返回原正式 H/C/Goal/REPORT 与结果，不创建第二个对象或重复派发 |
| 同一执行身份但参数 digest 不同 | 拒绝不一致重放并审计；不能把另一动作误认成重复 |
| 另一轮 Agent 主动发出相同内容请求 | 是新的真实意图；是否复用归档/已有语义对象按对应契约，不以文字相同抹掉真实新采集 |
| 网络读成功但保存结果失败 | 记录真实已发生调用及费用，不能假装已归档或新增交付；若状态不明不盲目重执行，按现有可恢复来源或明确重试政策处理 |
| 认识提交成功、下一 SDK 请求失败 | 认识仍存在；下一合法唤醒重新交付正式对象/回执，不要求 Agent 重新创建 |
| Goal 已接受、Assignment 已签发、进程中断 | 复用原持久化协作记录，按 04 恢复或明确 BLOCKED/失败；不得第二次无意派发 |
| REPORT 已持久化、GDA 尚未收到 | 保留真实报告，后续重新呈现并按 02 确认；不是已采用报告 |
| 确认交付成功、动作拒绝 | 保留历史覆盖；禁止回滚交付记录 |

外部网络操作与 SQLite 无法通过单一 DB 长事务提供真正的跨系统 exactly-once。必须诚实区分可证明提交、未执行、已执行但结果未知；对无法核实的失败保守处理，审计重复实际尝试。本文不承诺所有现有实现已支持以上恢复场景。

### 11.3 实际资源核算

| 资源/事件 | 计量原则 |
|---|---|
| `LLM_CALL` | 真实 SDK 尝试及既有预算口径；机械纠偏不免费；Mock 与真实 Provider 明确区分 |
| `NETWORK_READ` | 实际物理/Gateway 受权读取尝试；归档复用不冒充新网络读取 |
| `EVIDENCE_ACCESS` / `ARCHIVE_SCAN_BYTES` | 按实际检索、扫描及现有计量定义记录，不因工具改名消失 |
| `MODEL_RAW_BYTES` | 当前主体尚未确认交付的精确原文范围；重复呈现已确认范围仍统计发送字节，但不重复扣减首次交付额度 |
| 工具返回/消息体积 | 实际最终 Schema、System、Zone 2/3 等 wire 内容计量，不只测中间对象 |
| 资源预留/租约 | 从真实 Case 预算及当前主体可用额度核定，避免多调用重复占用；未使用预留按 04/05 释放 |

取消首交接读门不等于取消资源控制。Case 启动时保护 HVA 与最终收尾的最低资源机会：现有 `BudgetLedger` 为验证预留 `LLM_CALL` 与 `MODEL_RAW_BYTES`（两次 verifier 首次交付，不扩大 Case 总额），不足时 BLOCKED，不伪造 REPORT。实际工具执行前必须检查当前可用资源，失败也应按真实消耗记账。不得用缩短计量字段或修改统计定义来宣称成本下降。

### 11.4 System Prompt、Tools、Skills 和 Workbench 分工

| 载体 | 应表达 | 不应表达 |
|---|---|---|
| System Prompt | 角色使命、假设/判别/反证、独立评价、证据与安全原则 | 内部 ID 账本、批次代数、具体 Q1 解题剧本 |
| Tools | 何时调用、最小参数、真实语义及必要限制 | 完整内部 DTO、全部历史兼容字段、所有在场 ID 列表 |
| Skills | 协议、厂商知识、诊断方法 | 伪造当前设备事实、benchmark 答案、强制工作流 |
| Workbench | 当前任务、可发现材料、实际证据、认识、执行反馈、行动可能性 | 另一套平行工具说明、Host 自行规划的具体 CLI |

接口迁移时必须同步删除/替换不再适用的操作说明：不再教模型选择 raw-cli/receipt/span；不再要求 grant/read 两步；不再告诉 HVA Skill 必须单独一轮或多条归档必须纯归档；不再让 GDA 手动拼完整结案字段。保留角色认知策略，不在同一接口验收中擅自改变模型或系统化重写推理策略，以免无法区分改善来源。Prompt 同步是契约一致性要求，不是用文字修软件。当前不增加 Judge/Critic，不引入 LangGraph。

---
## 12. CTBench Q1：端到端工具意图推演

### 12.1 真实材料与假设性分支

场景沿用 C6-A：公开任务涉及 `CORE_SW_01`、`CORE_SW_02` 的 Vlanif120 / VRID 6 VRRP 双主，归因限定 CORE_SW_01。此前审计已核对 CORE_SW_01 的 217 字节接口配置，其中实 IP 为 `10.1.120.253/24`、VRRP priority 120。其他双侧配置/状态参考既有报告及 01/02 的推演。以下 cap/E/C/H/R、工具轮次、统计、路径证据、预算和 Agent 行为均为目标设计示例，不声称是新的实测结果或 benchmark ground truth。未验证实际厂商计数器语义或命令可用性。不能据此在生产 Parser、Prompt、Skills 或工具中硬编码 VLAN 120/VRID 6 的调查剧本。

### 12.2 主路径（无机械摩擦的理想互动）

| 轮次 | Agent 实际拥有的知识 | 自主意图 / native calls | Host 的实际责任与下一轮反馈 |
|---|---|---|---|
| S1–Sn | 用户症状、可读范围、实际采集/已知结构 | `observe` / `explore` / `learn`；必要时 `structure_update` | 归档、Parser、结构更新、真实交付，不写 E–C–H |
| Sfinal | 有效环境认识及限制 | `handoff(summary, unresolved, limitations, ...)` | 保存合法 PARTIAL ScopingResult，目录与相关结构可发现；GDA 不继承 Scoping Receipt |
| G1 | 四份捕获目录，自己尚未读 | `look(refs=[cap_01,cap_02,cap_03,cap_04])` | 逐项物化，下一 SDK 真实呈现并确认 E01–E04 |
| G2 | 两侧配置、状态及相关结构 | `hypothesize([H1机制,H2机制])` | 原子保存未评价候选，Host 签发 H1/H2，后续真实交付 |
| G3 | 正式 H1/H2 与各自可能预测 | `verify(target_hypotheses=[H1,H2], coverage=premise, purpose=distinguish, question=...)` | 必要目标绑定；合法 cue 可未读或折叠；签发有界 Assignment 或明确 BLOCKED |
| V1 | 命题、获准目录、局部结构；无 GDA 原文资格 | `look`、`learn`、合法 `observe`（若互相独立可同轮） | 独立物化 HVA 材料并归档真实新观测，执行时直接校验权限 |
| V2–Vn | 自己取得的证据与局限 | 自主继续调查或 `claim`/`relate` | 保存有价值的 C/R，生产者清楚；不替 HVA 计算真假 |
| Vfinal | 实际调查结果 | `report(evaluations, summary, unresolved, ...)` | 真实报告保存、来源/版本/覆盖核定、交付 GDA；失败保留真实原因 |
| G4 | 新报告理由、缺口、共享 C/R，自己的历史 E 可能折叠 | `revise`、`relate` 或继续 `observe`/`verify` | 根据实际权限与新版本提交；不强制首交接读门或要求重读合法 FOLDED E |
| Gfinal | 已形成的诊断认识、报告和资源限制 | `respond(partial)` 或符合 gate 的 `respond(complete)`，不足时 abstain | 真实终态准入与持久化；记录执行停止原因，不补因果 |

这不是固定步骤表。GDA 可先进行其他合理调查，可只提出一条解释；HVA 可以直接报告而不建 Claim；GDA 可以选择不同的判别问题，报告后也不必先机械 revise 才允许下一动作。必须尊重的是实际知识交付、数据依赖和独立准入。

### 12.3 D4 对照：直接引用与定位的独立性

```yaml
# GDA 已获得 E03，之后正文折叠
captures:
  - {ref: cap_03, seen: FULL, visibility: FOLDED, delivered_evidence_refs: [E03]}
  - {ref: cap_04, seen: UNSEEN, visibility: FOLDED}
```

下列都是正常的目标行为（分轮示例）：

```yaml
claim:
  statement: "CORE_SW_01 Vlanif120 configured priority is 120."
  status: SUPPORTED
  rationale: "The prior delivered configuration contains the priority line."
  grounds: [E03]
```

```yaml
verify:
  target_hypotheses: [H1]
  coverage: full_mechanism
  purpose: challenge
  question: "Does the address-processing mechanism actually account for dual-master?"
  rationale: "Check causal adequacy and competing explanations."
  reference_cues: [cap_03, cap_04]
```

前者按 Cite，后者的 cues 按 Locate。GDA 既不需要恢复 E03 正文才能合法引用，也不需要先阅读 cap_04 才能给 HVA 指路。HVA 得到自己的目录后可选择是否读取；未确认其独立原文交付前不能直接引用 GDA 的 E03。若 GDA 对具体值记忆不清，可主动 `look(refs=[E03])`；重水合无新增 NETWORK_READ，但计入实际归档/发送资源。

### 12.4 三个反事实反馈分支：同一认识状态下的不同认知选择

| 分支 | HVA 的真实依据要求 | REPORT 表达 | GDA 的合理选择（非硬编码） |
|---|---|---|---|
| A · 独立完整支持 | 存在合法且适用的材料，足以支持实际完整机制并处理实质反证 | H1 / full_mechanism / SUPPORTED | 评估完整 RCA 其余条件、明确采用报告；不自动结案 |
| B · 真实反证 | 观测能够反驳 H1 所明确声称的必要机制条件；仅有 Eth-Trunk DOWN 不自动证明它位于实际唯一通告路径，也不自动排除重复 IP | H1 / 对应实际范围 / REFUTED；H2 如有依据可独立评价 | 修订或放弃 H1 的受反驳部分，继续调查 H2 或其他机制；不强行 REFUTED 整个 H1 |
| C · 判别未决 | 例如假设性的 Rx counter=0，但其计数语义和报文实际到达未知 | 对目标问题 UNDETERMINED；已证实的配置前提可单独 SUPPORTED | 继续有价值的调查，或有实质依据的 partial；不将前提支持上推为完整机制 |

若 B 只发现 CORE_SW_02 某端口 DOWN，还需判断该端口是否影响真实相关路径、是否有其他路径，以及归因范围内是否存在可定位原因。观察 CORE_SW_02 不代表可以将故障归因给它。工具契约提供独立评价与反馈，并不预设某个分支必然得到正确 RCA。后续认知验收应从固定 GDA 状态提供有真实证据依据的不同反馈，观察其是否发生合理的决策、引用与认识修订；不采用只替换状态标签的虚假反证实验。

---

## 13. Design Invariants and Counterexamples

### 13.1 规范不变量

| ID | MUST / MUST NOT |
|---|---|
| I-F01 | Agent-facing 合同不得直接暴露全部内部 DTO；Host 绑定真实身份、版本、资源和事务 |
| I-F02 | 实际 SDK 工具菜单、参数验证、权限与可执行实现必须一致；不暴露虚假能力 |
| I-F03 | 观测仅执行真实授权只读能力；新采集与归档复用明确区分 |
| I-F04 | 定位、读取与引用遵循 02；当前切片不决定历史合法引用 |
| I-F05 | 交付确认先于依赖该交付的动作提交；动作拒绝不撤销真实交付 |
| I-F06 | 不得用工具成功或图查询结果自动裁决开放式语义；结构不等于因果 |
| I-F07 | Scoping 不主动写 E–C–H；交接不要求凑图或核销所有未知 |
| I-F08 | 新 H 可未评价无证据起步；正式身份由 Host 发放，GDA 独占全局 H |
| I-F09 | C/R 保留生产者、实际依据、方向与版本；不自动从边推导认识状态 |
| I-F10 | HVA 不能修改全局 H 或最终 RCA；共享认识不继承原文资格 |
| I-F11 | GDA 委派命题与认知目的，不填写命令剧本或权限账本；已接受 Goal 必须派发或明确 BLOCKED |
| I-F12 | 合法 HVA 只读直接执行；扩范围由 Host 核定，不得越过父级 Case 授权 |
| I-F13 | REPORT 绑定真实生产者、目标、范围与依据；局部支持、执行失败不能伪装完整独立支持 |
| I-F14 | Complete / Partial / Abstention 语义独立；完整 RCA gate 必须保留，不自动生成结论 |
| I-F15 | 数据依赖分轮，独立动作可逐项执行；明确原子组不可半提交，无同轮自拟新身份 |
| I-F16 | 反馈逐项说明成功、真实失败及可执行纠正；不泄漏未授权对象，不猜测未知依赖 |
| I-F17 | 机械纠偏冻结停滞而不清零，计真实预算；不得用增加资源或新状态机掩盖失败 |
| I-F18 | SDK 重试、工具重放及恢复不制造重复认识/报告/派发；未知外部结果保守处理 |
| I-F19 | 迁移时同步工具、Prompt、准入、执行与持久化；不保留生产同义双轨 |

### 13.2 典型反例（禁止行为）

| 错误设计 | 违反项 | 正确替代 |
|---|---|---|
| 工具要求新 H 填 `ref=hyp:<uuid>` | I-F08 | 由 Host 签发，下一轮引用 |
| 将 `status=SUPPORTED` 作为 hypothesize 默认 | I-F06/I-F08 | null 未评价 |
| 未提供 basis 就拒绝所有新 H | I-F08 | 允许无依据起步，显式依据则严格校验 |
| Agent 要创建 Claim 必须先创建 Question/Need | I-F09 | Claim 是直接认识动作 |
| `observe` 自动返回旧归档且称新鲜采集 | I-F03 | 显式 source / freshness |
| `look` 目录显示 `parsed_facts=3` 即可引用三条事实 | I-F04 | 实际交付具体 F |
| Agent 提示未读的 cap_04，verify 拒绝 EVIDENCE_NOT_DELIVERED | I-F04/I-F11 | Locate cue，不要求 Cite |
| 可选 cue 一个不存在就拒绝完整合法 Goal | I-F11/I-F16 | warning 与必要参数区分 |
| HVA 已获设备范围仍为每条命令先申请 grant | I-F12 | Host 执行时核定 |
| GDA 只给 HVA 四份捕获，其他合法材料无法检索 | I-F10/I-F12 | 目录和线索不成为封闭白名单 |
| 同轮 look 未收到结果就允许引用新 E | I-F05/I-F15 | 下一请求真实交付后引用 |
| HVA load_skill 与合法独立查询整组拒绝 | I-F15 | 独立逐项执行 |
| 一个写入原子组第二项非法，仍保存第一项 | I-F15 | 该组全部拒绝，保留其他独立成功动作 |
| HVA FAILED 变成 REFUTED REPORT | I-F13 | 真实执行反馈，无独立报告则 null |
| H1 使用 H2 的完整报告结案 | I-F14 | 逐所选 H 核对当前适用评价 |
| 只知道唯一症状 ID 就自动声称已解释 | I-F14 | Host 只绑定身份，Agent 表达解释 |
| 同轮 revise 改机制 + complete 用旧报告 | I-F14/I-F15 | 等回执，按新机制核定 |
| 把同一格式错误循环当作认识穷尽 | I-F17 | 区分机械失败与可观察停滞 |
| 已提交 H 的响应丢失，重试时生成第二个 H | I-F18 | 按可信执行身份返回原提交 |

### 13.3 Non-goals

不引入新的 Agent、Judge/Critic、Intent Manager、Tool Router 服务、Recovery Agent、Reference Manager、Graph Context Manager、重型状态机、LangGraph、第二套认识图或权限模型；不恢复 Assessment、Question、Finding、内部 Formal Checker 强制链或探索性 Repair。工具不承担自动语义评价、诊断方案评分、固定协议排障 Workflow、无授权网络变更、全网拓扑补齐或跨 Case 长期记忆。合法的定向发现保留现有父级授权、预算与材料交付。

---

## 14. Acceptance Criteria：从合法最小调用到真实可用

### 14.1 验收方法与层次

工程验收使用真实生产 Host、真实 native tool schema/SDK adapter、真实权限与预算、MockTransport 或冻结归档、SQLite 持久化及恢复路径。不要只调用新 Pydantic model 或仅做 parser 单元测试。至少检查实际发出的工具菜单与请求体、返回包络、真实准入/执行/提交顺序、交付账本、业务状态和下一轮 Workbench。所有测试在免费环境，使用明确标注的 fixture，不能把模拟工具响应称作真实模型推理能力。

用冻结材料建立多个新 Case，核对 01 D1 语义稳定选材及 02 D4 实际交付前置。固定输入的阶段停止入口需独立验收，不将每次真实 Scoping 不同的默认流程冒充固定输入实验。

### 14.2 免费工程验收矩阵

| ID | 场景 | 必须观察到的结果 |
|---|---|---|
| T-F01 | 三角色真实 SDK Tools | 工具权限符合 §3，Scoping 无 H/C/R 写入，HVA 无 revise/respond，GDA 无 report |
| T-F02 | 工具 schema 对照内部 Action | 无模型可写 Case/actor/receipt/version 等内部字段；显式意图仍能真实执行 |
| T-F03 | 角色常规轮次菜单比较 | 静态合同尽量稳定；Affordance 更新预算/gate；真实权限撤销仍拦截 |
| T-F04 | 已授权 CLI `observe(fresh)` | 单次调用直接执行、归档真实观测，正确记 NETWORK_READ，不要求 grant |
| T-F05 | `observe(allow_reuse)` 命中适用归档 | 明确 archive_reused、原时点；不创建假新观测 |
| T-F06 | 请求新鲜观测但只能获得过期归档 | 说明不可满足，不伪造新鲜结果 |
| T-F07 | 未授权命令、设备、能力或快照输入 | 执行前拒绝，无越权调用或材料泄露 |
| T-F08 | `look` 恢复已折叠原文 | 稳定 E 引用，零新 NETWORK_READ，实际发送资源计量 |
| T-F09 | 50 KB 捕获读取行范围和续页 | 精确实际字节映射、范围/游标安全；未读部分不可引用 |
| T-F10 | 目录/事实视图、空 Parser fact | 只登记真实内容层，无凭空全文或事实 Receipt |
| T-F11 | 目录截断后搜索原对象、认识/REPORT | 可重新定位，实际内容确认后可使用；不依赖当前列表位置 |
| T-F12 | `explore` 查询配置关系及候选路径 | 来源、类型、限制明确，无自动运行时/因果结论 |
| T-F13 | `learn` 不存在的 Skill / 混合合法读 | 无伪造知识；独立合法读仍成功，不认为已使用未交付 Skill |
| T-F14 | 有据结构提交与错误端点/来源 | 合法组原子保存；非法组不半提交，不写 E–C–H |
| T-F15 | Scoping PARTIAL 合法交接 | 可启动 GDA；不核销 Lead/Need，不继承 Receipt；退出真实审计 |
| T-F16 | 两个 H 无 basis 正常创建 | 返回 Host 正式 ID、null 状态；不要求 Claim/方向边 |
| T-F17 | 一组 H 含非法显式依据或归因 | 该原子组全部拒绝，一次给出可判定错误，不静默丢弃依据 |
| T-F18 | 同轮创建 H 与自拟 alias 委派 | 合法独立 H 保存；委派拒绝；下一轮正式引用成功 |
| T-F19 | status 更新与机制变更分别执行 | 普通 revision 不使适用报告失效；实质改变不继承旧评价/gate |
| T-F20 | HVA/GDA 对同一 C 独立评价 | 两者来源及评价保留，不最后写入覆盖；他者命题不得暗改 |
| T-F21 | 合法 E→H、C→H 方向边，非法 T→H SUPPORTS | 前者提交，后者拒绝；不自动改 H 状态 |
| T-F22 | E03 已交付折叠后新 Claim | 合法，不强制 look；未交付 E 或错误版本仍拒绝 |
| T-F23 | 新 E 首次出现在实际 SDK 输入，本次 Claim 引用 | 可信响应后先确认交付再提交；非法动作仍保留真实交付 |
| T-F24 | `verify` 提供未读 cap、已折叠 cap | 合法定位提示，不要求 Cite，不依赖当前摘要；实际签发/明确 BLOCKED |
| T-F25 | 非必要错误/越权 cue 与必要 H 无效分别测试 | 前者安全 warning 不泄露、不阻断合法必要 Goal；后者拒绝，不偷换目标 |
| T-F26 | HVA 在核定范围内直接读取，范围外请求 | 合法读取直接执行；扩展仅按父级授权核定，无自动邻居授权/归因改变 |
| T-F27 | HVA 复用自己的交付、尝试使用 GDA 未交付 E | 前者允许，后者拒绝；共享 Claim/REPORT 按 02 消费 |
| T-F28 | 判别 Goal 多目标、局部评价与完整评价 | 真实目标/范围明确；局部支持不得形成完整 H 支持；无复合枚举 |
| T-F29 | 正常完成调查但 UNDETERMINED | 真实 REPORT；执行成功不强制 SUPPORTED；GDA 实际收到理由与缺口 |
| T-F30 | HVA 批次错误、报告准入失败 | GDA 得到真实执行原因；无伪造 REPORT；中间 C/R 保留 |
| T-F31 | 完整 RCA gate 正例与负例 | 真实适用已交付独立完整 SUPPORTED 可进入其余准入；旧/他 H/局部/PROVISIONAL/未交付/后续完整反证不绕过 |
| T-F32 | 无完整报告但具有实质认识的 partial、无实质认识 abstain | 对应合法产物独立保存；不自动补因果，不把任意 partial 当成功完整诊断 |
| T-F33 | 完整 RCA 同时存在多个机械错误 | 一次报告所有可独立判定错误，指出未核验依赖；不泄漏候选 |
| T-F34 | Skill + 两个归档查询 + 合法网络读 | 无历史纯归档/Skill 单独禁令；逐项真实结果与资源 |
| T-F35 | 批次一项参数不合法，其余独立合法 | 独立项成功或按真实约束执行；无重复要求；依赖不明保守拒绝 |
| T-F36 | 同一 H 冲突写入、认识/终态混发 | 冲突组无半提交，未依赖读取仍可保留；不得使用旧报告绑定新机制 |
| T-F37 | 并发请求争抢最后一个可用读取额度 | 预留/准入真实原子，预算不超限，不借他角色预留 |
| T-F38 | 同一工具动作重放、不同 digest 的重复执行身份 | 返回原已提交引用或拒绝不一致；不重复 H/C/Goal/REPORT |
| T-F39 | 采集/交付/认识提交各边界故障注入 | 真实尝试可追踪、无伪造交付/业务成功；已提交认识可恢复 |
| T-F40 | 连续机械错误、合法无新材料、真实新进展 | 区分三类；机械失败冻结不回零，受真实预算及重试边界约束 |
| T-F41 | 完整不可用、接近真实终止边界 | 合法 partial/abstain 或 report 出口可用；无新的认知锁 |
| T-F42 | 实际 wire 与 Prompt 合同审查 | 不再要求内部 ID、旧两段授权或冲突的批次；真实工具 schema 与执行一致，无生产双轨 |

以上为目标验收用例，**未执行**。其中 T-F15、T-F25–T-F32、T-F37、T-F40–T-F41 涉及 04/05 的完整业务契约，需联合验收，不应以 03 单独测试通过宣布协作/结案已经达标。T-F04 中 CTBench 读取可使用合法冻结来源重放，不授权付费模型或外部真实环境实验。

### 14.3 必须复现的真实失败链

**D4 / Run 03：** 使用真实冻结 217 字节原文，生产 Host + SQLite 确认 GDA 自己的交付；创建 H；让 E 从默认切片折叠；用同源 cap 做 verify cue，期望 Goal 正常接受/签发或其他明确真实阻塞，而不是 EVIDENCE_NOT_DELIVERED。再做同源未读的可定位 cap cue、未交付 F 作为事实依据、他主体 Receipt、失效材料等反例。前者合法、后几类按用途核定，不放宽 Cite。

**D5 / Run 02：** 构造真实 HVA Assignment，发送 Learn 与合法独立 look/observe 的混合调用；直接执行两条合法范围内只读命令，不经逐命令 grant。使用合法实际交付 E 形成 REPORT；另造一份未交付 F 的非法报告，必须拒绝且给出真正交互错误，并保持其余合法中间认识。不能仅因批次通过就声称独立评价成立。

**D6 / Run 01：** HVA 对同一 H 产出合法 PROVISIONAL/局部报告，GDA 试图 complete。实际 gate 必须明确阻塞，不能先让模型经历无关字段试错，也不能将 HVA 局部支持自动变成完整机制支持。GDA 后续主动给出有实质依据的 partial，应正常准入。再构造有合法完整 SUPPORTED 和真实锚点/症状解释的正例，检查 gate 没有被误锁死。完整 RCA gate 的安全验收需包含后来反证等反例，不以三次 abstain 代替验证。

### 14.4 后续真实认知验收（必须另行授权）

只有 00–05 目标规格确认、源码差距分析、分阶段实施及免费工程验收后，才讨论真实模型运行。默认先聚焦 CTBench Q1，并按用户既有实验偏好在同一冻结配置下独立运行三次，逐次保存实际 trace、SDK 请求计量和 SQLite，区分工程缺陷、接口摩擦、认知问题与待验证推测。不擅自改模型、预算或扩大协议场景。

| 指标 | 计量口径 |
|---|---|
| First-attempt admitted intent rate | 首次符合确定性契约的动作实际受理比例；需要明确分母，不以主观猜测模型意图统计 |
| Mechanical correction ratio | 因机械参数/引用/批次等错误引发的模型调用数占相应调用数；同时报告失败事件数，避免混淆 |
| Schema / Payload overhead | 真实 SDK 最终 Tools 字节、System、动态上下文、重复原文及 provider tokens；与 33,094 bytes 基线按同口径比较 |
| Verification delivery path | 分别记录 Goal 接受、签发、启动、合法 REPORT、GDA 实际交付；不把 FAILED 当成功报告 |
| Cognitive effectiveness | 是否形成合理候选、识别判别问题、寻找反证、按真实反馈修订；需要可审查 trace 与离线语义评价 |
| Diagnostic quality | 诊断粒度、实际根因正确性、证据充分性、部分诊断边界；结合可靠 ground truth 或专家审核 |

不设置缺乏实测依据的固定 token 降幅、工具数量目标或每轮必须提两个 H 等阈值。合格部分诊断是一等认识产物，但须区分真正认识边界、执行失败、认知遗漏与资源限制，不以部分格式通过作为认知成功。工具变薄的效果是待检验主张；不能保证提高缓存命中、完整 RCA 比例或自动消除重读。离线评价与在线 Judge Agent 不同，不为指标新增在线裁判。

---

## 15. Migration Boundary：RETAIN / REPLACE / DELETE 的目标方向

以下仅是后续源码映射的审查入口，不是删除清单。实际消费者、测试和恢复路径必须逐个核查，发现冲突报告真实文件/符号/调用链，不擅自添加兼容架构。

| 现有位置或机制 | 目标方向 | 核查重点 |
|---|---|---|
| `diagnosis/agents/native_tools.py` | RETAIN / REFACTOR | 共用 schema 生成、解析、审计、错误映射；真实 SDK 工具合同一致 |
| `diagnosis/scoping/native_tools.py` | REPLACE 暴露面 | observe/look/explore/learn/structure_update/handoff；保留合法定向发现的结构提交与交接 |
| `diagnosis/general_diagnosis/native_tools.py` | REPLACE 暴露面 | propose/revise/submit/verify/conclude 的内部业务复用；删除模型自造身份与过时组合规则 |
| `diagnosis/hypothesis_verification/native_tools.py` | REPLACE 暴露面 | 去除正常逐命令 grant/read；独立批次、报告出口及合法 scope/discovery |
| `contracts/cognition.py` | RETAIN 权威语义 / REFACTOR 外部适配 | 稳定 H/C、Producer、Relation、版本、真实 commit；不再将内部 local alias 作为模型必学协议 |
| `contracts/goals.py`、`general_diagnosis/supervisor.py` | REFACTOR / REPLACE 对外合同 | Goal/REPORT/结案业务对象仍为权威；04/05 明确字段迁移；不恢复 Assessment |
| `case/orchestration/turn_admission.py`、`action_executor.py` | REFACTOR | 统一用途资格与独立准入、真实回执，避免巨型万能准入器 |
| `case/orchestration/verification_runner.py`、HVA Host | REFACTOR | 真实派发、直接授权、失败主因及实际报告交付；04 对照 |
| `case/evidence_access.py`、实际 SDK `ModelDelivery` | RETAIN / REFACTOR | 02 实际交付及稳定引用；01 物化与反馈，不另建账本 |
| `read_network` / `read_cli` 角色菜单 | REPLACE → observe | 内部 Gateway/CapabilityRegistry 继续可复用；真实只读校验不删 |
| `inspect_evidence` / `query_topology` | REPLACE → look / explore | 不保留同义查询；保留独立结构语义和现有算法 |
| `load_skill` | REPLACE → learn | 真实 Skill 能力不消失，删除历史组合禁令 |
| `propose_hypotheses` / `revise_hypothesis` / `submit_claims` | REPLACE → hypothesize / revise / claim / relate | 不为每个 CRUD 动作暴露内部字段；真实认识权威仍同一图 |
| `verify_open` | REPLACE → verify | 删除 agent-facing 命令剧本及混合 selector；04 明确业务 Goal |
| 正常调查 `request_verification_read` | DELETE 该对外两步机制 | 不删除实际权限核验；确有范围不足走 request_scope，04 明确 |
| `conclude` / `abstain` | REPLACE Agent-facing → respond | 保留真实业务准入及正式产物，05 明确，不删除独立 gate |
| `gate_gda_reads_until_first_handoff` | REMOVE FROM DEFAULT（目标） | 是否保留消融开关后续授权；不提前改生产；资源预留由 04/05 |
| 旧批次限制与单字段试错 | REPLACE | 真实依赖、原子组、独立部分成功；有界恢复 |
| 旧 Prompt 内部操作说明 | REPLACE | 与工具切换同步；角色认知原则冻结 |
| 既有 scoped discovery / Lead / Need | DEFER / 审查消费者 | 不擅自全仓清理，不恢复初始 Scoping 普通入口 |

禁止新增平行的 ModelToolAction/LegacyToolAction 生产分支长期共存。可以保留必要的确定性内部适配与历史事件读取（用于已存档 Case 审计），它们不应成为模型面对的第二套合同。若现有底层有效能力无法安全复用，先报告缺口并经用户确认再实施，不以“重构”名义任意替换权威状态或扩大范围。

---

## 16. Specification Handoff：已确定事项与后续责任

### 16.1 本文选择并冻结的 Agent-facing 设计

- 常见调查入口以 `observe / look / explore / learn` 为正式语义；observe 默认 fresh、显式 allow_reuse，look 支持受权目录、内容层、范围、续页，不触发物理读取。
- Scoping 使用有来源的结构补充和环境 handoff；不要求所有环境未知变成待办。
- 新 H/C 身份不由模型填写；hypothesize 原子提交候选组，claim 单目标、relate 明确已存在目标；新身份及新内容依赖分轮，合法折叠依据可直接使用。
- verify 表达实际目标、覆盖、目的、问题和理由；可选起点及线索不承载执行授权，错误的非必要 cue 只安全警告。HVA 正常调查不使用逐命令双步骤授权。
- report 与 respond 提供清晰认知出口，业务字段分别受 04/05 最终细化，执行成功/失败由 Host 绑定；独立完整机制准入不变。
- 批次按真实依赖、独立性及事务组织；有界逐项反馈、恢复和实际计量，不新增 Agent/Manager/状态机。

### 16.2 不在本文固化的细节

| 事项 | 责任及边界 |
|---|---|
| Goal 的正式内部结构、局部目标、多目标报告组织 | 04；不能新增 Assessment，不能让局部支持变完整支持 |
| HVA Assignment 初始范围、合法扩大、定向发现、租约与报告执行状态 | 04；不自动授权全邻居，不允许 GDA 重复审批合法读 |
| 完整 RCA 最小字段、报告采用、后来反证、部分结果及停止 | 05；不放松 gate，不把停止当作认识结论 |
| 具体批次上限、列表/文本容量、K/原文窗口、资源预留数值 | 源码差距分析及 01/04/05、后续验收；不扩大现有预算 |
| Provider 实际工具 schema 支持、并发安全、原子事务、异常恢复能力 | 获授权的源码核查及免费测试；本文不声明已经实现 |
| 工具命名与旧接口替换的具体 diff | 本文采用上述语义名，迁移只保留一套生产菜单；若选择等价现有名称须说明并确认 |

### 16.3 与现行 AGENTS.md 的关系

AGENTS.md §3、§4、§5.1–5.4、§6 定义三角色职责、E–C–H、独立 REPORT、合法知识消费及 Host 执行保护。P1 迁移了 `verify` 和 `respond` 的公开表达。经授权的 P2 将首交接 Read Gate 和逐命令 HVA grant 切换为 Case 启动时的预算保护与有界 Assignment。适用完整反证经既有报告查询入口实际交付后才可继续完整结案。结案与终态的后续迁移仍按 05 和单独授权实施。

### 16.4 依据与本次交付边界

本次直接阅读了 00、01、02 号规格，现行 `AGENTS.md`，C6-A 审计报告及相关三角色 `native_tools.py`、共用工具模块、`contracts/cognition.py`、`contracts/topology_update.py` 的部分源码。源码映射依据历史 package；未重新进行全仓审计、未验证全部消费者、未重放真实 SDK、未进行测试或付费实验。以上工具名、默认 fresh、范围选择、原子批次、可选 cue warning、统一结果包络等是本次在已冻结原则下作出的目标接口设计选择，需用户审阅；不是对生产已存在行为的描述。

参考文档（实际归档文件名以用户仓库为准）：

- `AGENTS.md`
- `Anthill_Agent_Harness_Architecture_Specification.md`
- `Anthill_Workbench_and_Context_Lifecycle_Specification.md`
- `Anthill_Knowledge_Access_and_Reference_Semantics_Specification.md`
- `archive_gda/Anthill_GDA_C6_A_Real_Agent_Stability_and_Engineering_Audit_Report.md`
- `archive_gda/Anthill_GDA_C5_1_Real_Trace_Interaction_Friction_Implementation_Report.md`
- `Anthill_Post_C6A_Harness_Cognition_and_Architecture_Discussion.md`
- `Anthill_Post_C6A_Agent_Harness_and_Authority_Discussion.md`
- `Anthill_Post_C6A_Harness_Reform_Opinions.md`

下一份：`Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md`（04），应重点冻结 Goal / Assignment / REPORT 的真实业务表达、命题范围、权限、独立评价和反馈、资源保障及恢复。最后 05 定义诊断响应、停止与结案准入。六份全部确认后再进行生产源码 RETAIN / REPLACE / DELETE 差距分析，禁止直接自由整改。
