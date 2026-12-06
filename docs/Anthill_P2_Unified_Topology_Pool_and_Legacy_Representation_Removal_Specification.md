# Anthill P2 — Unified Topology Pool and Legacy Representation Removal Specification

**文档类型**：专项架构与工程实施规格

**日期**：2026-12-06

**状态**

| 事项 | 状态 |
|---|---|
| D-P2-1 至 D-P2-5 | ACCEPTED / FROZEN |
| §12.1 实施细则 | ACCEPTED / FROZEN |
| P2-A、P2-B、P2-C、P2-D | COMPLETED |
| Software Acceptance | PASSED（P2-T01 至 P2-T20） |
| Live Agent Acceptance | DEFERRED TO P4 |

[实施报告](Anthill_P2_Unified_Topology_Pool_and_Legacy_Representation_Removal_Implementation_Report.md)

**前置阶段**：P1 Legacy Discovery Execution Removal

**适用范围**：当前 Case 的拓扑结构、拓扑工具、持久化及生产消费者；不重构 Agent 调度体系。

上位契约：仓库级 `AGENTS.md`、`Anthill_Core_Execution_Realignment_and_Legacy_Removal_Plan.md`、P1 Specification（含已冻结的 D1/D2）。实施依据还包括 `Anthill_P1_Legacy_Discovery_Execution_Removal_Implementation_Report.md`。若实现与上述已冻结契约冲突，应报告具体冲突，不得自行重新设计。

## 1. 背景、问题与 P2 目标

P1 已按实施报告退出旧规则驱动 Discovery 执行链，产品源码净减少 4,002 行，15 项专项验收通过；全量免费回归为 2,195 passed / 8 failed / 1 skipped，八项失败均为既有基线失败。P1 尚未统一拓扑双轨表达，亦未完成真实 Scoping 能力验收。

本规格的初稿依据 12.06 上传的 P1 前快照。P2-A 已在实际 P1 提交 `1362881` 核对源码、SQLite、工具注册、恢复及实验消费者，并经生产入口复现 §1.1 的路径断点。实际调用路径、复测结果与需冻结的细节见 §12.1 和 §13。

### 1.1 已确认的结构断点

| 现有机制 | 实际职责 | 问题 |
|---|---|---|
| `NetworkContextView.relations` / `NetworkRelation` | 保存类型化关系，含来源和版本 | 按记录积累同语义关系，再经投影分组消费 |
| `NetworkContextView.discoveries` / `DiscoveryRecord` | 保存新 Scoping 的对象、属性、关系、候选、Lead 和 Need Answer | 同时承担结构表达和环境调查状态；关系形成第二套存储 |
| `commit_discovery_update()` | 提交 Agent 环境认识，生成独立 discovery 引用 | 合法 RELATION 仍进入 `topology_discoveries`，不直接进入关系索引 |
| `DiagnosisContextProjector.structural_projection()` | 生成关系投影并附加可见 discoveries | 两个集合共同展示，却未成为同一图 |
| `EvidenceAccess._topology()` | 拓扑查询入口 | GET_RELATIONS 能展示两类材料，FIND_PATH 使用不同消费路径 |
| `reconstruct_path()` / `_index()` | 有界结构路径搜索 | 遍历 `projection.groups`，不直接消费 `projection.discoveries` |

依据：`contracts/scoping_discovery.py`、`contracts/relations.py`、`network/context.py`、`case/orchestration/discovery_update.py`、`network/relation_projection.py`、`case/orchestration/context_projector.py`、`case/evidence_access.py`、`network/path_reconstruction.py`。用户提供的离线探针亦显示：仅有可支持类型的 `DiscoveryRecord(kind="RELATION")` 时仍出现 UNKNOWN、零路径。此前 Q1 的已提交认识没有 RELATION，故不能把该断点直接认定为那次真实失败的唯一根因。

```mermaid
flowchart TD
    P[Parser / 用户或实验声明 / Checker] --> R[NetworkRelation]
    S[Scoping Agent] --> D[DiscoveryRecord]
    R --> G[ProjectedRelation / groups]
    D --> V[visible_discoveries]
    G --> Q[GET_RELATIONS]
    V --> Q
    G --> F[FIND_PATH]
    V -. 未被路径索引直接消费 .-> X[RELATION_GAP]
```

### 1.2 P2 必须实现的结果

- 当前 Case 仅有一张带属性的异构网络图；所有结构生产者写入同一逻辑表示。
- 节点、属性和边直接可查询；可用于结构路径的合法边在提交成功后立即参与搜索。
- 删除独立的 `DiscoveryRecord` 结构存储、历史认识投影与相关兼容消费者；不得通过永久适配层维持两套表示。
- 候选、Lead、Unknown 从拓扑结构中分离，但不新增大型管理系统。
- 原始观测仍归 Evidence Pool；拓扑不是诊断证明，E–C–H 的证据基础不变。
- 代码减法贯穿执行、数据模型、工具 Schema、ContextPack、SQLite、恢复、测试和脚本。

### 1.3 非目标与阶段边界

P2 不调整 Scoping 的设备探索授权/足迹机制、物理读取和模型调用预算、capability probe、skip、进展和终止语义（P3）；不开展付费真实模型实验（P4）；不重构 GDA/HVA 委派与结案门槛（P5）。允许为统一数据表示而迁移这些 Agent 的结构引用消费者，但不得改变其认知职责或以新门槛阻塞推理。P2 不实现通用 VLAN/STP/BGP 转发模拟器，不引入新的图数据库、知识图谱框架、Manager、Registry、Resolver 或独立调度器。

## 2. 目标架构与组件职责

Topology Pool 属于 Shared Knowledge / State；不是 Agent，不规划调查、不判断根因、不执行形式化证明。一次只处理当前 Case，不需要多 Case 并发拓扑、跨 Case 合并、历史时序拓扑或独立版本体系。现有事务用于单 Case 内一致提交，不能因为单 Case 假设而删除事务及安全边界。

```mermaid
flowchart TD
    N[真实网络] -->|授权读取并归档| E[Evidence Pool]
    E -->|结构材料| S[Scoping / Parser / 获授权结构生产者]
    E -->|原始证据| G[GDA / HVA]
    S -->|提交节点 属性 关系| T[Topology Pool: 一张当前结构图]
    T -. 按需查询结构上下文 .-> S
    T -. 辅助调查与推理 .-> G
    G -->|证据 命题 假设| H[E–C–H Graph]
    S --> L[Case: Leads / Unknowns]
    L -. 交接线索 .-> G
    T --> Q[直接图查询 / 有界路径搜索]
```

| 组件 | 保留职责 | 禁止职责 |
|---|---|---|
| Evidence Pool | 保存原始回显和稳定观测/证据引用，按需读取 | 用拓扑摘要代替原始证据 |
| Topology Pool | 保存当前已知对象、属性、关系，支持图查询 | 证明因果、规划调查、维护历史认识演化 |
| Scoping | 理解回显、发现网络结构、提交候选与环境缺口 | 主动写 Claim/Hypothesis |
| Parser / Checker | 现有确定性提取或计算；结果可写统一图 | 强行成为模型诊断必经前置 |
| Host | 规范化、权限、来源完整性、事务、图查询 | 裁决开放式网络推理或为 Agent 规划调查 |
| GDA / HVA | 使用拓扑上下文，直接从 Evidence Pool 获取推理材料 | 将拓扑边自动当作证明 |

**生产者可以不同，但结构模型、语义键、存储与查询必须一致。** 不要求 Parser 与 Agent 使用相同的外部函数签名；要求其最终写入相同的图更新能力，不能各自维护权威数据集合。

## 3. 统一数据模型（目标契约）

### 3.1 当前图

令 `T=(V,E)`；V、E 分别由节点语义键和边语义键唯一索引。T 是当前已经发现的局部网络结构，并不等于真实全网拓扑；缺边不等于网络没有该连接。允许空图、孤立对象、部分属性和不完整的路径。

建议原地收敛 `network/context.py` 中的 `NetworkContextView` 为唯一当前图容器（可直接改名为 `TopologyPool`，但不得保留两个同义类型或双重状态）。复用 `ObjectRef`、现有 `ObjectType`、`object_fingerprint` 及必要 `RELATION_SPECS`。下例是数据契约，不要求引入额外框架或为每个字段创建类层次。

```python
# logical shape; implementation should reuse existing identity/catalog utilities
TopologyNode = {
    "id": "stable host-generated node ref",
    "object": ObjectRef,  # object_type + canonical identity
    "attributes": {"admin_status": "DOWN"},
    "sources": [...],  # lightweight current object sources
    "attribute_sources": {"admin_status": [...]},
}
TopologyEdge = {
    "id": "stable host-generated edge ref",
    "source": "node ref",
    "target": "node ref",
    "relation_type": NetworkRelationType,
    "attributes": {},
    "sources": [...],  # current support, not a version history
    "attribute_sources": {},
}
```

来源的最小逻辑形状为 `(origin, refs)`，复用必要 `RelationOrigin` 和已有稳定 observation/evidence/span 引用；用户报告或实验声明用对应真实材料引用，不伪造网络观测。来源可标识为 `USER_REPORTED`、`LAB_DECLARED`、`OBSERVATION_DERIVED`、`CHECKER_DERIVED`、`AGENT_PROPOSED`。模型结构提取保留模型来源，不因为引用了原始回显就变为确定性 Checker 或 Parser 结果。Host 从调用身份和材料上下文确定来源类别，不由模型自行选择可信等级。没有历史链、权威分数、独立的版本元组或重复的 `DiscoverySource` 摘要副本；必要 digest、字节区间和采集时间仍在 Evidence Pool 原始记录中，通过引用访问。

### 3.2 对象身份与关系键

| 对象 | 身份要求（可读示意，实际按现有 Catalog） |
|---|---|
| DEVICE | 规范设备名/已有 inventory 身份 |
| INTERFACE | 设备 + 接口规范名；不同设备的同名端口不合并 |
| VLAN | 设备 + VLAN ID；不能因 VLAN ID 相等就跨设备合并 |
| VRRP_INSTANCE | 设备 + 接口 + VRID 等现有必要身份 |
| BGP_PEER | 本地设备 + 必要路由实例/地址族/peer 身份；不把远端 IP 当成设备名 |
| ROUTING_POLICY | 既有设备、策略名称、必要 stage 等语义键；不合并 import/export 的不同绑定 |

Host 规范化完整对象引用并生成稳定节点 ID；不完整 ObjectRef 仍可作为查询选择器或 Lead，但不能冒充确定身份。禁止简单将任意自由文本拼接为可信设备 ID；别名只有在已有身份依据足够时才解析。不能因为 P3 尚未放开探索范围而为候选设备自动授予读取权限。

边唯一键为 `(relation_type, canonical_source, canonical_target)`，若现有关系语义还有必要限定，则由端点身份或已有明确语义限定表达。无向关系规范化两端顺序；有向关系不得合并反向边；不同语义类型不得因为端点相同合并。同语义边只保存一次，来源可合并去重；不能建立 Parser 边与 Agent 边的两套实体。节点和边 ID 不因属性更新、重复来源或重开数据库而变化。

保留现有类型及端点约束，包括 `PHYSICAL_LINK`、`NEIGHBOR_REPORTED`、`REPORTED_CONNECTIVITY`、`BGP_PEER_ON_DEVICE`、`BGP_PEER_CONFIGURED`、`VRRP_INSTANCE_ON_INTERFACE`、`VLAN_CONFIGURED_ON_INTERFACE`、`ROUTE_MAP_BOUND_TO_PEER`。类别/方向由关系定义派生，不作为模型重复填报字段。设备到接口的所属关系可直接由规范身份计算（或沿用已有明确所属关系），禁止同时保存两套独立所有权事实。扩展新协议关系不属于 P2 强制目标。

### 3.3 更新、冲突与失效

- upsert 是当前值更新而非追加历史认识。缺省属性不代表删除；明确的新值仅更新指定属性及其来源。相同语义值和来源的重复提交无新增认知变化，返回原 ID。
- 原始材料中的配置属性与运行状态分别命名，如 `admin_status` 与 `oper_status`；物理存在与当前链路 UP/DOWN 分离。不能由接口 DOWN 删除物理连线。
- 对同一属性的新材料，若已有确定的采集先后和相同适用范围，可使用明确更新的当前值；不得把迟到的旧材料按提交时刻覆盖新材料。不同语义、未知时序或不相容的观察不能强行选择真值：将受影响属性置为未知/暂不用于路径，记录简短 Unknown/Lead 和相关材料引用，待 Agent 再调查。不维护冲突版本集合或自动权威等级裁决。
- 关系被明确否定或已知不再适用时，移除当前边或从可用结构集合排除；不能根据一次截断输出、邻居没出现、缺少证据推定关系不存在。删除节点同步处理关联边，禁止悬空引用。模型不能无依据清空拓扑；使用现有授权及材料检查。结构删除的历史理由由已有事件/原始 Evidence 保留，不建立拓扑历史库。
- 修复或已知网络改变后，清除/更新受影响当前属性和边；若无法安全确定影响范围，保守失效相关局部图后重新采集。保留现有 Evidence applicability、修复 epoch、动作前置检查和安全授权。删除拓扑版本体系不等于删除全系统状态适用性。
- 已经生成的诊断/修复结论须依赖其原始证据与既有适用性检查，不能在重读某个稳定 topology ID 时把后来更新的值当成早先推理的依据。事件里可保留当时引用及必要值摘要作为审计材料，不再提供历史拓扑图查询，不复制完整图快照序列。

### 3.4 候选、Lead 和 Unknown

建议冻结：候选关系归入 **Discovery Leads**，不进入拓扑边集合，不为候选增加第二套图。接口 description 暗示远端、未解析的设备身份、缺少端点材料的关系，均作为待调查线索。明确已观测的本地端口、远端报告信息可在其真实语义和完整身份范围内记录，不伪造双向连通；真正确认结构后提交相应边并关闭 Lead。

| 原 DiscoveryKind | 唯一新去向 |
|---|---|
| OBJECT | 图节点 |
| ATTRIBUTE | 节点/边当前属性及对应材料引用 |
| RELATION | 图边（符合类型、身份、来源与提交边界） |
| CANDIDATE | Case 的 Lead |
| LEAD | 同一 Case 的 Lead 集合 |
| NEED_ANSWER | Case 中既有环境 Need/Unknown 的解决状态 |

Lead 最小为 ID、描述、相关对象（可选）、材料引用（可选）、OPEN/CLOSED（可带认领人）。Unknown 最小为 ID、问题、相关对象（可选）、OPEN/RESOLVED/HANDED_OFF、可选答案与材料引用。优先复用 `CaseContext` 与现行 Need 中必要字段/评价，不新增独立的 Need Manager 或并行 Unknown 状态；P2 仅移除对 discovery record 的依赖、收敛结构数据去向，复杂停止/Need 认知策略移交 P3。保留 `need_evaluation.py` 对当前答案有效性仍有必要的能力，不恢复旧 planner。

## 4. 数据写入与 Function Calling 契约

### 4.1 唯一生产链路

```text
Authorized network read → Gateway → raw archive / Observation / Evidence Pool
    ├─ existing deterministic extraction → unified topology upsert
    └─ actual delivery to Scoping → model structural extraction → submit_topology_update
                                                  ↓
                       Host validates scope / identity / refs / structure
                                                  ↓
                  transaction: current graph + case metadata + existing event
                                                  ↓
                 same graph: query_topology / FIND_PATH / GDA / HVA
```

不允许为确保路径可用而把 Agent 提交额外复制到 `NetworkRelation`；成功提交本身就是图写入。所有结构查询只读同一个当前图。网络读取仍由已有 Gateway 和读协调器执行、归档、结算，拓扑提交及纯本地查询不产生物理网络读额度消耗。

### 4.2 Agent 工具 `submit_topology_update`

替换现有 `submit_discovery_update` 工具名、Schema、handler 及全部调用说明；不得保留两个生产写入入口。使用单批结构提交，允许只提交节点或只提交边。下面是逻辑 payload（示例身份字段以现有 Catalog 为准），不是要求模型生成存储对象。

```json
{
  "objects": [
    {"object_type": "INTERFACE", "identity": {"device": "SW1", "name": "GE1/0/7"}, "attributes": {"admin_status": "DOWN"}}
  ],
  "relations": [],
  "basis_refs": ["<实际已交付的证据引用>"],
  "leads": [],
  "context_need_updates": []
}
```

约定：节点提交以现有 ObjectRef 身份表示；边提交只需 source、target（已存在节点 ID 或同批局部别名/完整 ObjectRef，复用一种明确规范）、relation_type、可选 attributes 及必要材料引用。来源可以批次共用，存在歧义时才为单项或属性指定；不允许把任意最近一条不相关观察自动绑到整批。Host 在确有唯一且已实际交付的材料时补齐引用；其余情况提示模型选择材料。Leads 与 Need updates 为沿用现有提交动作的轻量 Case 元数据，不写入图节点或边；不为这两类元数据新增工具组。禁止 LLM 填写 `revision`、`config_epoch`、`state_epoch`、`delegation_id`、`digest`、`authority`、`revises`、`revision_reason`、`withdrawn`、覆盖域等旧认识管理字段。必要显式移除操作可在同一提交动作中表达，必须提供具体节点/边/属性与材料，不能使用未限定范围的批量删除。

Host 检查同 Case、当前授权、真实已归档且该 Agent 可消费的材料、对象身份、端点与关系类型、JSON 形状和批次界限。不要求所有 Agent 提取都拥有确定性解析器的证明；引用有效只说明来源可查，不说明关系语义已经被形式化验证。用户报告/实验声明与 Parser 等可信调用路径使用各自真实来源，不能由 Agent 借其名义伪装。

提交采用现有事务：有非法结构、跨 Case、未交付引用或写入失败时不提交非法内容，不留下图/Case/事件不一致；本规格推荐整批原子拒绝并返回具体字段错误，未确认身份作为 Lead 的合法提交不应被拒绝。回执仅含 COMMITTED/REJECTED、实际新增/更新/移除的 IDs、未变化 IDs 或简短错误，不返还整个图。现有预算、证据交付和失败回滚能力必须保留。禁止新增专用 Admission 状态机。

## 5. 查询与路径还原契约

### 5.1 `query_topology` 唯一读接口

复用 `contracts/evidence_access.py::QueryTopologyAction` 和当前执行入口；统一以下查询语义（内部可复用原有 helper，不为每个查询注册模型工具）。

| 模式 | 返回 |
|---|---|
| LIST_DEVICES | 当前已知设备和必要身份；授权目录不是已发现连接 |
| GET_NODE / GET_SUBGRAPH | 选定对象属性或有界局部子图（若已有等价查询则复用而非新增同义 mode） |
| GET_RELATIONS | 当前符合选择条件的统一边；来源信息可按需展开 |
| GET_NEIGHBORS | 当前相邻对象及连接类型，保留方向和报告语义 |
| GET_DEPENDENCIES | 配置/逻辑依赖关系，不混入物理转发断言 |
| GET_RELATION_DETAIL | 统一边 ID、端点、类型、当前属性及对应材料引用 |
| FIND_PATH | 直接在统一图的适用边上执行有界搜索 |

移除 `include_historical`、`historical_discoveries` 和旧双集合返回字段。保持现有合理分页/大小限制和按需上下文窗口；查询不应无条件把全图及所有原始回显放入 System Prompt。任何查询都遵守当前授权/可见范围；若路径必须穿越不可见对象，返回受限/未知而非泄露详情。纯查询无拓扑变更及网络读副作用。

### 5.2 保留网络语义，不保留无必要的关系治理层

当前 `contracts/paths.py` 已有 `TOPOLOGICAL`、`CONFIGURATION_DEPENDENCY`、`BEHAVIOR_CANDIDATE`，保留其有用语义及现有边界。P2 不要求新增路径类型或实现任意逻辑/转发计算。最小图索引只根据统一边构建，不再先拼接两个集合或要求 `ProjectedGroup` 才能搜索。

| 类型 / 材料 | 普通结构路径 | 边界 |
|---|---|---|
| PHYSICAL_LINK | 可作为物理结构边 | 不证明链路 UP 或业务可达 |
| NEIGHBOR_REPORTED | 可作为报告邻接的候选结构跳 | 单侧 LLDP 不等于互证；查询反向不能改变报告方向 |
| REPORTED_CONNECTIVITY | 可作为报告的连接跳 | 不推定物理直连、层次或当前转发 |
| VLAN_CONFIGURED_ON_INTERFACE、VRRP_INSTANCE_ON_INTERFACE | 仅对应逻辑/对象关系查询 | 不自动作为跨设备物理边 |
| BGP_PEER_ON_DEVICE、BGP_PEER_CONFIGURED | 仅对应逻辑邻居语义 | 不证明 Established 或路由可达 |
| ROUTE_MAP_BOUND_TO_PEER | 用于配置依赖路径 | 保留 import/export 和 prefix-list 局部组合的前提检查 |
| Lead / 未确认描述 / 冲突或失效边 | 不作为已知可遍历边 | 返回缺口或引导调查 |

对于有明确结构材料、合法提交的 Agent 边，必须能在相应结构搜索中被使用，即使没有 Parser 边。返回 hop 的实际来源及证据引用；不能提升为 verified/operational reachable。模型仅推测的连接归 Lead，不属于上述合法结构边。Host 不负责判断任意网络文本的语义充分性；Agent 应按材料表达相称关系，HVA/Checker 仍需直接核对 Evidence。

### 5.3 路径算法的最小实现约束

复用 `network/path_reconstruction.py` 的 BFS/有界搜索及 `PathGoal` 限制。索引直接使用统一图的节点和边；允许按设备聚合接口连接用于设备级结构路径，但具体接口路径必须保留真实端点，不允许把不同 VRF/接口上下文拼成已验证转发。不得因聚合丢失原边方向和来源。保留必要的环路去重、hop/path/state/deadline 限制。

`PathResult` 继续区分 COMPLETE/PARTIAL/UNKNOWN，并保持 `operational_status=UNVERIFIED`。COMPLETE 只表示在当前图与所选关系语义下抵达目标，不等于证明故障或真实转发。没有完整图、超出搜索预算、关系类型不适用、缺少证据或存在冲突，应返回相应 gap；不得推导全网不可达。保留现有配置依赖组合、互证和原始证据适用性所承担的有效保障；可以简化实现，但不可为追求减行数而删掉真实语义。若旧 `relation_projection.py` 的复杂组成逻辑仍有消费者，应将必要计算收敛为查询时的纯 helper，而不是保留独立持久图或按来源分组的第二真相源。

## 6. 消费者迁移：Scoping、GDA/HVA、恢复与修复

### 6.1 Scoping

迁移 `ScopingDiscoveryUpdate`、`commit_discovery_update`、`_ScopingPass` 的 tool dispatch、上下文渲染、回执统计和交接字段。用统一 `topology_refs`（可区分 node/edge refs）替代 `discovery_refs` 的结构语义；Lead/Need refs 归各自集合。`ScopingResult` 只交付相关节点/边引用、证据引用、必要简短摘要和未解决项，不再重复携带另一套全量 `relations`/`discovered_objects` 知识副本。若现有消费者需要对象详情，按统一图查询或有界投影；旧字段同步迁移，不双发新旧 payload。

P2 不改变 `ANSWERED`/PARTIAL/BLOCKED 的判断策略和 Scoping 局部预算，只将其读取的数据改为统一图与实际提交回执；进展/终止策略留 P3。不得为了测试通过预先构造真实 Q1 拓扑、硬编码故障相关设备或由 Host 代替 Scoping 作出调查计划。

### 6.2 GDA 与 HVA

`ContextPack`、`DiagnosisContextProjector`、`turn_admission`、`verification_host`、`verification_admission`、`reasoning_update` 等须核查旧 `discovery:` 引用、当前性判断、结构 material 的交付和使用。合法新拓扑引用可作中性环境上下文；不得因删除旧引用而禁止 GDA 提出假设或 HVA 使用已交付材料。诊断 Agent 仍直接读取 Evidence Pool，拓扑只提供结构上下文，不能用 topology ID 替换 E–C–H 的证据引用。

现有 HVA `RequestDiscoveryAction`/scoped Scoping 及反馈保留，改为消费统一拓扑，不重启旧 Discovery 工作流。必须保留 HVA 验证、Assessment 以及 GDA 假设更新的原有权限/门槛。形式化 Checker 不因统一图而自动信任模型提议关系；需要实际证据的 Checker 仍从可信输入获得材料。

### 6.3 Case 恢复、导出与修复

`case/epistemic_recovery.py` 的 `discovery:` 分支、CLI checkpoint、project-diagnosis、export-graphs、报告和实验脚本均应消费统一节点/边 ID 和已有 Evidence 引用。恢复后读取当前图，不再从 topology history 复建多版本视图。保持诊断事件记录与原始证据可追溯；若旧推理记录引用后来失效的拓扑结构，应根据其原始 Evidence 和记录时的材料解释，不能默认为当前有效。

修复阶段保留 Evidence epoch/失效、独立授权及真实配置操作安全。P2 只迁移共享拓扑数据与其引用，不修改修复准入政策。不新增双写、兼容解析器或历史 topology 查询服务。

## 7. SQLite 与持久化（延续 D2）

建议采用最简单的物理结构：`topology_nodes`、`topology_edges` 两张当前状态表，按 Case + canonical ID 唯一；边端点与同 Case 节点的完整性由数据库约束或现有事务校验保证。若复用现有表名更简单，必须在冻结时指定唯一方案；本规格推荐上述两表，以明确退出 append-only `network_relations` 与 `topology_discoveries`。节点/边当前属性与材料引用可使用既有 JSON payload 方式，不为属性历史、边来源历史、认识 epoch 建立附加表。Lead/Unknown 使用现有 CaseContext 或其现行轻量存储；不设专属执行/恢复表。

| 旧机制 | P2 目标 |
|---|---|
| `network_relations`（旧 append-only 记录格式） | 替换为唯一当前边存储 |
| `topology_discoveries` | 删除 |
| `append_topology_discoveries` 等专属 Repository API | 删除，迁移为当前图 upsert/load |
| 旧关系登记/读取 API | 原地替换或删除；所有生产者进入统一图事务 |
| network revision/history | 删除拓扑知识版本语义；仅保留已有事务所需的通用 Case revision/CAS，不新建拓扑版本系统 |
| Evidence、预算、诊断事件、修复存储 | 保留必要能力及安全约束 |

P1 报告当前 `user_version=9`。建议 P2 的不兼容 Schema 版本为 10（P2-A 核对实际最新版本；冲突需报告，不能猜测改写）。延续冻结的 D2：新版在写操作前拒绝旧库（包括 P1 v9）和未知 Schema；不迁移、不覆盖、不删除、不双写旧库。复用 P1 只读预检及原有字节完整性保护。用户原始实验通过原库和对应 Git 版本保留；新实验新库。当前 Schema 的恢复、事务回滚、外键/引用完整性与只读 CLI 继续可用。若有必须保留的 Case event 字段用于审计，可存当时的必要引用/值，不以其作为第二套当前拓扑存储。

## 8. 文件及符号级处置矩阵（实施前必须核对闭包）

路径相对 `src/anthill/`。下表规定目标处置，§13 补充当前 P1 提交的实际调用路径与隐藏消费者。共享文件按具体符号和实际职责处置。

| 文件 / 符号 | 处置 | 目标及限制 |
|---|---|---|
| `contracts/scoping_discovery.py`：DiscoveryRecord / DiscoverySource / DiscoveryBasis / 旧对象属性关系候选契约 | REPLACE / DELETE | 提取必要轻量输入形状、Lead/Need 字段；删除独立认识记录、历史修订、权威及来源副本。旧文件若无其他职责则整文件删除 |
| `case/orchestration/discovery_update.py::commit_discovery_update` | REPLACE | 改为统一图提交 handler；复用真实材料校验和现有事务，移除专用认识登记、修订、覆盖域和撤回链路；旧入口不保留 |
| `network/discovery_projection.py::visible_discoveries` | DELETE | 不再维护独立当前/历史 discovery 投影，合法范围过滤改为统一查询 |
| `network/context.py::NetworkContextView`、`register_relations`、`RelationRegistration`、`RelationGroup` | REPLACE / SIMPLIFY | 唯一节点/边图、直接 upsert；移除 append-only 语义、独立 discovery tuple、`versions`、`relations_at_epoch` 等纯拓扑历史接口，核查 `co_temporal` 的有效证据消费者后迁移 |
| `contracts/relations.py::NetworkRelation`、`NetworkRelationType`、`RelationSpec`、`RelationOrigin` | REPLACE / RETAIN | 收敛记录形状；保留类型、身份、方向、来源与真实配置依赖前提。删除冗余 kind/版本字段或仅从类型派生 |
| `network/relation_projection.py::ProjectedRelation/ProjectedGroup/RelationProjection/project_relations` | SIMPLIFY / DELETE | 删除按记录来源生成多套投影的机制；保留必要权限过滤、证据适用性及配置组合纯计算并迁移。不得直接删除 `RECIPROCAL_LLDP_REPORTS` / `BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE` 的有效语义 |
| `network/derivation.py`、关系生产者（读取协调器、用户/实验声明、Checker） | REPLACE CALLERS | 同一 upsert 和 canonical key；不增加 Parser 专属图 |
| `network/path_reconstruction.py` / `contracts/paths.py` | RETAIN / REPLACE INPUT | 直接消费图边；保留有界搜索和配置依赖语义、来源及未知缺口 |
| `contracts/evidence_access.py::QueryTopologyAction`、`case/evidence_access.py::_topology` | REPLACE | 单图查询、节点/边详情，删除历史 query 参数和双集合返回；保留 evidence raw/receipt/权限能力 |
| `case/orchestration/context_projector.py`（structural_projection、query_path、current_epistemic、pack 等） | REPLACE | 按需单图渲染、合法结构引用解析；删除附加 discovery 投影和旧引用过滤分支 |
| `contracts/context_pack.py`、`case/context_pack.py` | REPLACE | 移除 `discoveries`、`historical_discoveries`、旧关系分组专属字段；保留有效的 Evidence/Need/ReadFeedback 等上下文 |
| `contracts/scoping.py`（ScopingDiscoveryUpdate、ScopingResult、RelationSource/StructuralRelationGroup 等） | REPLACE / SIMPLIFY | 新提交与交接契约；删除冗余历史关系输出，保留实际 PathGap/材料信息 |
| `case/orchestration/dynamic_scoping.py`、`scoping_runner.py`、实际 native tool 注册 / system prompt | REPLACE CALLERS | 统一提交/query、回执和新 IDs；不调整预算、探索范围、skip、停止策略 |
| `case/orchestration/turn_admission.py`、`verification_host.py`、`verification_admission.py`、`reasoning_update.py` | REPLACE CALLERS / VERIFY | 清理旧结构引用、交付与使用分支；保留因果推理权限、证据与验证门槛 |
| `case/epistemic_recovery.py`、`case/diagnosis_trace.py`、CLI/export、修复消费者 | REPLACE CALLERS | 清理 `discovery:` 解码及历史拓扑读取；保留审计、证据适用性与 Case 恢复 |
| `case/need_evaluation.py`、`contracts/scopes.py`、`CaseContext` | RETAIN / SIMPLIFY | Need 的有效答案校验保留；来源由统一图/原始材料提供，无旧 DiscoveryRecord 依赖，不增加并行 Unknown 存储 |
| `case/sqlite_schema.py`、`case/sqlite_store.py`、Repository/DomainTransaction 协议 | REPLACE | 一套当前节点边持久化，删除旧表、API、序列化及无效字段；不删旧实验文件 |
| `diagnosis/agents/definitions/*.md`、实际模型描述/skills | REPLACE REFERENCES | 仅修正工具名称、数据字段及角色边界，不增加针对 Q1 的解题提示 |
| `scripts/run_ctbench.py`、Scoping/HVA 实验脚本、测试/fixture/报告 | REPLACE / DELETE | 新库与新引用；历史行为测试退出，有效网络/安全测试保留；外部消费者在 P2-A 实查 |

明确不要求继续删除所有含有 `discovery` 的标识符：`Discovery Leads` 是合法的轻量概念，HVA `request_discovery` 是仍保留的 scoped 环境调查请求，不等同于历史 Discovery 执行链或记录体系。删除依据是职责，不是字符串。

## 9. 分阶段实施与门槛

### P2-A — 消费者闭包与冻结清单

只分析，核对实际 P1 独立提交、未提交用户改动、AGENTS.md、完整 tests/scripts/配置。输出 `NetworkContextView`、旧 record/projection、关系登记、SQLite API、旧 IDs 的全部生产者与消费者；核对动态注册、字符串分派、持久化反序列化和修复失效路径。确认 P1 已删除机制未被重新引入。记录实际测试基线及 P1 的八项既有失败；如果有额外失败、重要语义未纳入规格或旧 ID 仍不可替换，列明冲突等待冻结，不得擅自扩大范围。

输出：实际文件处置表、统一类型和表名、唯一提交与查询入口、原消费者→新去向、必要提取能力及测试映射。P2-A 完成不等于授权后续未冻结的架构决定。

### P2-B — 核心统一数据流垂直切换

实现唯一当前图和 upsert、身份及去重、轻量来源、统一持久化；将 Parser/用户声明/Checker 和 Scoping 提交迁入同一写入能力。同步切换 query/path 的数据源和最小消费链；本阶段工作提交可以分小 commit，但不得把新旧双写/双图作为生产过渡方案提交验收。通过单图、Agent-only 边、重复边、更新/冲突、原子事务专项测试。

### P2-C — 消费者迁移与完整遗留删除

同步清理 ContextPack、ScopingResult、GDA/HVA 引用、恢复、导出、工具 Schema/Prompt、脚本和测试；删除旧模型、表、API、历史投影和冗余字段。所有已替换机制必须完成依赖闭包清理；必要纯计算保留在现有合适模块，不建新治理层。若配置依赖路径等有效语义尚未迁移，不允许用删功能/放宽断言宣称完成。

### P2-D — 免费工程验收与退出审查

运行本规格专项测试及免费全量回归，提交具体运行轨迹和删除证明。严禁真实付费 LLM 调用；真实独立 Scoping 仍在 P4。不得擅自修复所有历史失败；与 P2 直接相关的失败须核对并解决，其他按阶段登记且不能产生新增失败。最终切换必须完整，不能把“以后再删旧图”作为 P2 完成的理由。

## 10. 专项验收矩阵

以下测试必须进入项目实际生产调用链或其边界；孤立 graph 单元测试仅证明数据结构，不能替代 Host/工具/SQLite 的软件链路验收。使用合成网络、Mock SDK、临时 SQLite、受控回放，不调用付费模型，不改真实设备。

| ID | 场景与操作 | 必须观察到的结果 |
|---|---|---|
| P2-T01 | 从空图，通过生产 Scoping tool handler 提交两个设备/接口及合法有来源边；不预置任何 Parser 边 | 写入统一图；GET_RELATIONS、GET_NEIGHBORS、FIND_PATH 都看到同一 edge ID；无 RELATION_GAP 假缺口，路径仍 UNVERIFIED |
| P2-T02 | 同一边经 Parser 与 Agent 重复提交，无向端点逆序 | 图只有一条语义边；来源合并去重，重复提交 ID 不变 |
| P2-T03 | 相同端点的不同类型、单侧 LLDP 的两个方向 | 保留不同语义与方向；逆向查询不假造反向报告 |
| P2-T04 | 两设备同名接口、同 VLAN ID、不同 VRF/BGP peer、缺失必要身份 | 不错误合并；不完整身份只作选择器/Lead，不伪造设备 |
| P2-T05 | 只观察到 description 暗示邻居或未确认关系 | Lead 可查询/交接；无伪造物理边；FIND_PATH 返回未知缺口 |
| P2-T06 | 依次获取接口 UP、更新的 DOWN、迟到旧 UP；另一属性未提交 | 当前 DOWN 及对应证据引用正确；不覆盖未提交属性；物理边保留 |
| P2-T07 | 同一属性/连接存在未解决冲突、时序不可判 | 不盲目覆盖；该属性/边不作已确认运行路径依据；保留材料可查的 Unknown/Lead |
| P2-T08 | 只有 VLAN/VRRP/BGP 配置对象关系，缺跨设备连接；另有完整结构路径 | 前者不产生伪物理路径；后者只声明结构路径，不能宣称业务可达 |
| P2-T09 | 现有 route-map import/export 与 prefix-list 依赖案例；LLDP 互证/单侧场景 | 保留有效配置依赖方向和前提检查；缺材料不能生成已证实的组合；互证不由 Agent 来源冒充 |
| P2-T10 | 搜索环路、无边、缺目标、hop/state/deadline 耗尽 | 有界退出、UNKNOWN/PARTIAL 与正确 gap；无全网不可达结论 |
| P2-T11 | 未授权对象、跨 Case/伪造/未交付材料、非法端点、批次部分非法 | 明确拒绝或按冻结事务契约无非法提交；无权限提升、无额外物理读取、无部分脏数据 |
| P2-T12 | 对已确认不存在的边显式移除、节点移除、归档材料截断或仅未观察到 | 前两者一致更新、无悬空边；后者不推导结构不存在；相应路径即时改变 |
| P2-T13 | SQLite 新建、提交、关闭重开、事务故障注入 | 节点边 ID、属性及当前来源不变；Case/图/事件提交一致回滚；纯查询无网络读收费 |
| P2-T14 | 用 P1 v9、其他旧版、未知版本/WAL 文件尝试打开 | 延续 D2，在写操作前拒绝；旧数据库及伴随文件字节不变；新 schema 无旧关系/发现表 |
| P2-T15 | Mock SDK Scoping 读取→归档→交付→提交→查询→GDA/HVA 消费；GDA/HVA 另行读取原始材料 | 真实生产入口的统一 IDs 可解析；拓扑上下文与原始 Evidence 不混淆；Scoping 零 Claim/Hypothesis 写入 |
| P2-T16 | 更新/移除某个已被诊断引用的节点/边；已知修复或网络变化导致当前结构失效 | 后续查询不复用失效值；既有诊断证据不被悄悄替换，修复适用性和授权保护仍有效 |
| P2-T17 | Lead/Unknown 交接、解决与 Case 重开 | 数据仍可用且不保存为拓扑边；无独立 DiscoveryRecord/版本体系 |
| P2-T18 | CLI checkpoint、project-diagnosis、export-graphs 与修复输入/实验脚本 | 新引用可消费、原始证据可查、无旧解码分支；使用新格式 fixture，不需要旧数据库 |
| P2-T19 | 完整仓库静态扫描、动态工具注册、schema 检查、生产 dispatch | 单一写入与查询路径，无 `submit_discovery_update`、`DiscoveryRecord`、`topology_discoveries`、独立 discovery projection 的活跃实现；保留合法 RequestDiscoveryAction/Leads |
| P2-T20 | 全量免费回归与基线比较 | 无新增失败；P2 相关历史失败有明确处理依据；旧测试删除有消费者和目标契约替换证明 |

T01 和 T15 必须提供实际 tool arguments、回执、新图记录、路径结果及材料引用的连续轨迹；测试不能用 mock graph 直接返回预设路径、先向旧 relations 注入相同边、或绕过 Host/原始材料交付来冒充通过。T02 应报告真实节点/边数量及 ID；T13/T14 提供 schema 和旧库完整性验证。对 P1 报告的 `bad-relation`、`test_raw_outputs` 相关失败，只在确认与本阶段修改有关后处理；BGP 权限失败不得通过降低权限限制解决。

## 11. Coding Agent 实施约束及报告

遵守 `AGENTS.md`，只按冻结的目标契约实施。不得擅自新增 Agent/Manager/Registry/Resolver、第二图、双写、永久桥接、旧引用兼容、复杂版本治理或通用 workflow。不要为追求代码行数删去有效网络语义、安全权限、证据完整性、事务和测试保障。旧记录、旧投影、旧工具和旧表删除必须同步到所有生产消费者；历史 Markdown、Git 与明确的负向断言不算生产遗留实现。

每一项删除必须有 `(原路径/符号 → 原职责 → 原消费者 → 新去向或不再需要的依据 → 测试)`。建议使用 `git diff --numstat`、静态引用扫描、工具 Schema 注册/实际派发测试、数据库表集合检查、编译/lint 和全量 pytest；不能单靠文本 grep 证明动态可达性。对存在的旧语义与目标冲突应具体报告源码和证据，不允许以“合理优化”为开放授权。真实付费实验为零，免费回归不连接真实设备；保留用户工作区改动和旧数据库文件。

交付 `Anthill_P2_Unified_Topology_Pool_and_Legacy_Representation_Removal_Implementation_Report.md`，内容如下：

1. 实际 Git 基线、冻结决策、阶段范围及差异。
2. 修改前后生产数据流，Parser 与 Scoping 的统一写入证明。
3. 最终模型/工具/SQLite 契约及实际示例（真实测试产出）。
4. 文件级 RETAIN / DELETE / REPLACE / EXTRACT 表及消费者闭包，列明所有仍保留的旧名及理由。
5. T01–T20 逐项结果，关键连续轨迹、失败注入与权限检查。
6. 源码、测试、脚本分别统计增删及净变化；解释仍存在的复杂性，不设人为删行配额。
7. 全量免费回归基线与结果，列出新增/既有失败 ID、未执行的测试。
8. P3 交接事项，未完成或冲突之处与最终退出判断。

## 12. 冻结决策与 P2 退出标准

用户于 2026-12-06 确认 D-P2-1 至 D-P2-5 全部采用推荐方案，并冻结 §12.1 实施细则。上位约束继续适用。

| 决策 | 推荐实施契约 | 状态 |
|---|---|---|
| D-P2-1 统一模型 | 原地替换 NetworkContextView 为一套节点/边当前图，复用 ObjectRef/catalog 与关系类型；只保留一种最终容器名称 | ACCEPTED / FROZEN |
| D-P2-2 候选归属 | 仅存 Case Leads；不进入图的路径边；Unknown 复用 CaseContext 的有效 Need 能力 | ACCEPTED / FROZEN |
| D-P2-3 轻量来源与更新 | 当前节点/边及属性保留轻量来源引用；无历史拓扑；冲突置未知/暂排除；整批原子提交；不自动升格 Agent 来源 | ACCEPTED / FROZEN |
| D-P2-4 持久化 | `topology_nodes` + `topology_edges` 当前表；删除旧双轨表；按 P1 v9 基线升级至 v10，继承 D2 拒绝旧库策略 | ACCEPTED / FROZEN |
| D-P2-5 工具及引用 | `submit_topology_update` + `query_topology`；统一节点/边 IDs 和 `topology_refs`；旧 tool/record/projection/引用格式退出，不设兼容入口 | ACCEPTED / FROZEN |

**P2 退出需同时满足**：唯一结构存储、唯一逻辑写入路径、查询/路径直接消费、所有旧结构表示的生产消费者退出、有效配置依赖/权限/证据/事务语义保留、T01–T20 通过且无新增回归失败、实际代码减法及完整报告。单独加入 `DiscoveryRecord(kind="RELATION") → ProjectedRelation` 适配不算完成；仅关闭历史投影开关不算完成；仅因真实模型没有调用旧工具而认定死代码也不算完成。

### 12.1 已冻结的实施细则

状态为 **ACCEPTED / FROZEN**。用户已确认全部细则，包括 §3.1 至 §3.3 的字段、身份去重、更新和冲突规则。

| 决策 | 推荐细则 | 需保持的行为 |
|---|---|---|
| D-P2-1 图、身份和并发 | 原地将 `network/context.py` 的唯一容器改为 `TopologyPool`。复用 Catalog 的规范身份和 `RELATION_SPECS`。节点和边使用由 Case、实体类别和语义键生成的 `topology:node:…`、`topology:edge:…`。 | 对象查询选择器允许部分身份。图写入要求完整身份。LLDP 单侧报告的远端标识保持报告方局部语义，仅以当前适用的 attested alias 安全合并。 |
| D-P2-2 Case Leads、Need 与部分答案 | Leads 为 `CaseContext.leads` 的当前轻量集合，候选关系直接转入 Leads。可靠的完整答案通过现有 Need 评价和状态提交持久化，可使用本批已校验的暂存图计算充分性。部分答案保留简短当前摘要及其来源，Need 仍开放。 | `INTENT_CLARIFICATION` 继续需要用户意图。保留 scoped Need 的目标约束、答案引用和 Case CAS。Lead、Need 引用与图 ID 分开。 |
| D-P2-3 原子提交、材料定位及失效 | 使用批次或逐项材料。Agent 提交引用的结构化材料须已交付。原始回显使用现有 `receipt:` 或 `span:`；对 raw `obs:`，仅在提交时可绑定已确认交付范围时由 Host 归一为具体材料引用。非法成员整批拒绝，返回字段级错误；可在合法 Lead 中保留未确认身份。 | 在既有事务中重核 Case、材料归属、有效性和原始归档。不同来源可支持同一边，单一来源失效时检查剩余依据。当前查询继续过滤越权、失效和不可用来源。沿用已有 Evidence epoch/失效与修复安全边界。 |
| D-P2-4 Schema 和事务 | v10 仅用 `topology_nodes`、`topology_edges` 持久化图，外键关联同 Case 节点。删除 `network_views`、`network_relations`、`topology_discoveries`。Leads 存在既有 `case_contexts` 的当前 JSON 字段，Need 继续在 `context_needs`。图变更、Case CAS、元数据及事件同事务。 | 维护现有并发及故障回滚断言。Scoping 的进展和重复判断仍基于相关可见材料及当前结构，使用当前数据指纹或实际变化回执；避免把无关 Case 修订计作进展。D2 拒绝 P1 v9 及其他不兼容库。 |
| D-P2-5 工具与引用 | 写工具仅 `submit_topology_update`。边端点统一用当前节点 ID 或本批对象别名。读工具复用 `query_topology`，增加按 `node_ref` 的 `GET_NODE`，沿用其余模式。 `LIST_DEVICES` 读取已知图节点，授权目录继续经现有 inventory 投影交付。 | ScopingResult 与 scoped HVA 交接使用 `topology_refs`。GDA 对已交付的当前结构引用继续按既有中性上下文规则受理；在已有诊断记录中保存引用当时的必要语义和来源，覆盖或移除后不得用新值替换既有依据。保留原始材料与 Assessment 的独立准入。 |

P3 接收统一图与两类拓扑工具之后，再处理 Scoping 固定调查边界、授权与调查足迹分离、默认预算、证据交付摩擦、capability probe/skip、进展及终止条件。P4 使用经用户明确预算授权的 CTBench Q1 真实模型独立验收，经过生产 Host、实际网络工具、原始证据归档、拓扑提交与持久化；P2 的 Mock 测试不得冒充自主拓扑还原能力。P5 再完善 GDA–HVA 反馈闭环。

**最终目标：Topology Pool 就是一张当前 Case 的网络结构图。关系只保存一次，所有合法生产者写入同一张图，所有查询读取同一张图；Evidence Pool 独立提供原始证据，Agent 才是认知和推理主体。**

## 13. P2-A 实际基线与消费者核对

### 13.1 基线和生产路径复现

Git 基线为 `1362881`（P1 独立提交），SQLite `SCHEMA_VERSION` 为 9。进入审计时唯一已有的 Git 工作区修改是 `.gitignore`。核验期间源码、测试及脚本与基线一致。检查旧模块定义、构造参数、CLI 和 SQLite 表后，P1 删除的规则调查入口在本基线仍已退出。

在当前提交上用 `ANTHILL_LIVE_LAB=0` 分组运行完整 pytest，结果为 **2195 通过、8 失败、1 跳过**。失败 ID 与 P1 实施报告 B01–B08 全部一致。跳过项为需显式启用的真实 Containerlab E2E。P2 需重点回归 B02 的无效关系反馈以及 B07 的原始材料授权。保留权限断言，后续仅在确认失败由 P2 的表示迁移直接影响时处理。

使用 OpenAI SDK `MockTransport`、CTBench 合成回放和临时 SQLite 走当前生产入口。两次 `read_cli` 分别采集 CE、ISP 的合成接口材料，双方 stdout 各 63 字节，均经现有交付确认。Scoping 调用 `submit_discovery_update`，按同批别名引用两个已提供身份和来源的接口，提交一条 `PHYSICAL_LINK`。回执为 `COMMITTED`，数据库的 `topology_discoveries` 含该边，`network_relations` 为零条。`GET_RELATIONS(PHYSICAL_LINK)` 在 `discoveries` 返回该边；`FIND_PATH(CE, ISP)` 返回 `UNKNOWN`、零路径、`RELATION_GAP`，`operational_status` 为 `UNVERIFIED`。两次查询没有额外设备调用。

### 13.2 当前调用闭包

路径以 `src/anthill/` 为根，测试和脚本路径以仓库为根。

| 类别 / 实际符号 | 当前生产者 → 消费者 | 拟处置与需保留的保障 |
|---|---|---|
| 初始结构与显式计划 | `case/application.py::_seed_domain` 使用 `relations_from_reported_context`。 `_initial_result` 和 `_verification_result` 把关系交给 ContextPack、Presenter 和 SQLite。 | REPLACE 为同一图写入。报告的连接保留真实来源与连接层次。显式计划继续使用现有入口和范围保障。 |
| 读取及 HVA 关系生产 | `read_coordinator.py::commit_read` 解释已归档读取并登记关系；`verification_host.py` 累积读取派生关系；`verification_runner.py` 在提交资料及推进 Case 时消费；`application.py::_verification_result` 也使用 Host 关系。 | REPLACE 为同一 upsert，维持失败回滚、证据先提交及预算路径。 |
| Checker 的关系值消费者 | `network/derivation.py::policy_binding_relation` 同时被 `verification/extended_support.py` 与 `verification_admission.py` 用于素材识别、绑定范围和配置覆盖判断。 | EXTRACT 必要纯计算。Checker 继续直接验证 Evidence 范围和 import/export 语义，拓扑边不获得授权或 checker 权威。 |
| Scoping 提交与回执 | `diagnosis/scoping/native_tools.py` → `dynamic_scoping.investigate_structure` → `_ScopingPass.submit_discovery` → `discovery_update.commit_discovery_update` → `DomainTransaction.append_topology_discoveries`。 | REPLACE / DELETE。保留同 Case、实际交付、来源设备、对象身份、边类型以及事务内原始归档校验。候选、Lead、Need 迁入 Case 元数据。 |
| 进展、交接、跳过与取消 | `scoping_runner.py` 当前按 delegation 选择记录，跟踪新关系、读取材料和取消时已提交引用。`dynamic_scoping.py` 消费旧回执的 committed/deferred。`progress.py` 使用可见关系和材料。 | REPLACE CALLERS。用本轮成功回执和实际图变化保留交接、取消审计及进展约束。P3 继续审查 skip、预算和停止策略。 |
| Query 和可见性 | 三个 Agent 的 native tool 经 `diagnosis/agents/native_tools.py` 共享 Schema，调到 `EvidenceAccess._topology`。 `DiagnosisContextProjector.structural_projection` 同时产生类型化组、当前记录和历史记录。 `EvidenceAction` 的通用分派含拓扑动作，原生入口已拒绝通过 `inspect_evidence` 嵌套调用。 | REPLACE / DELETE。收敛内部查询分派并移除历史开关。保留直接工具、嵌套调用拒绝、现有可见设备/来源范围、分页、按需投影和证据访问计费。 |
| 路径与适用性计算 | `network/relation_projection.py` 做报告端点别名、证据适用性、反向 LLDP 前提及 route-map/prefix-list 组合；`path_reconstruction._index` 仅消费旧 groups。 | EXTRACT / REPLACE。以授权的当前图边为索引输入，复用共同时间窗口、互证、配置方向、搜索边界与 gap 计算。 |
| 共享协议类型与读取安全 | `knowledge/protocols.py` 使用关系类型声明协议结构。 `references.py` 提供旧引用的模型错误说明。 `session.py::require_available_network_view` 约束 BGP 预策略路由读取，使用设备视图能力和证据，独立于旧拓扑视图存储。 | RETAIN 协议目录、通用引用错误和读取能力保障。替换旧引用说明，按职责保留 BGP 读取检查。 |
| Need、ContextPack、Presenter | `discovery_update.py` 保存 `NEED_ANSWER` record，`context_projector.pack` 将其临时投影为已答。 `case/context_pack.py`、`contracts/context_pack.py` 和 `case/presentation.py` 消费双轨字段，`coordination.ContextRevisions` 展示旧图 revision。 | REPLACE。复用 `resolve_context_need` 与 `need_evaluation.py`，将实际回答持久化。保留对授权目标、来源和材料的核对。移除旧拓扑 revision 的产品展示。 |
| GDA/HVA 结构引用 | `turn_admission.check_hypothesis_basis` 只允许已交付且当前的 `discovery:` 引用作为中性上下文。 `context_projector.current_epistemic` 和 `epistemic_recovery` 复核。HVA `agent.py` 和 `verification_runner.py` 返回 scoped Scoping report。 | REPLACE CALLERS。以统一图引用和记录时的最小来源信息延续中性用途。保留 `RequestDiscoveryAction`、验证权限和原有判断门槛。 |
| SQLite、恢复、图导出与 Repair | `sqlite_store.py::network_view` 反序列化两类关系。 `epistemic_recovery` 回看 discovery 当前性，checkpoint/图导出消费诊断事件及终态。 `repair/handoff.py::load_handoff` 读取结论、证据、观察及 epoch；`repair/reading.py` 核对环境和读取权限。 | REPLACE 持久化与旧引用解析。Repair 当前是建议路径，交付不执行配置。T16 使用已知 epoch 变化或现有证据失效做软件验收，沿用 Repair 材料与授权门槛。 |
| 外部脚本、说明与验证 | `tests/integration/run_scoping_experiment.py` 导出 `tx.network_view`。 `scripts/run_ctbench.py` 及 Q1 HVA 脚本经当前 Store、trace 和回放材料读写。 `README.md`、Scoping prompt 和 GDA prompt 有真实工具或投影说明。 | REPLACE 当前脚本数据字段和工具名。临时 v10 fixture 走生产读写，历史实验通过原库与原 Git 版本查阅。 |

### 13.3 验收迁移对照

| 目标 | 可复用的基线用例与应替换的断言 |
|---|---|
| T01–T08 | `test_scoping_discovery_update.py` 的 Mock SDK 读取、提交、纠正与来源反馈，以及 `test_network_derivation.py`、`test_network_context.py` 的关系身份和去重保障。T01 将 §13.1 复现改为成功路径验收。跨设备同名节点和跨地址族 peer 不得合并。 |
| T09–T10 | `test_relation_projection.py` 的 LLDP 双方向、端点别名、时间窗口、配置冲突、路径范围及搜索边界。迁移输入和输出，保留真实语义与断言。 |
| T11–T14 | `test_scoping_discovery_update.py` 的未交付材料、错误目标、归档、写入失败，以及 `test_sqlite_domain_store.py` 的 reopen、WAL、并发和字节保护。部分提交用例改为验证整批拒绝与合法 Lead 提交。`test_f1_replay_admission_state.py` 的写入快照同步改为检查新表，保留拒绝后零领域变更的断言。 |
| T15–T18 | `test_runtime_p01.py` 的 HVA scoped discovery 往返，`test_p4_a_5_epistemic_recovery.py`、`test_diagnosis_visualization.py`、`test_repair_entry.py` 的恢复、图导出、修复输入与证据权限。补充稳定 ID 更新后诊断引用不会悄悄重绑的验证。 |
| T19–T20 | 全库旧符号与公开入口扫描，实际 native wire、SQLite 表和生产 dispatch 验证。用 §13.1 的 P1 复测比较失败 ID。 |
