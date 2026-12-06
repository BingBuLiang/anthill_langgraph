# Anthill P2 统一 Topology Pool 实施报告

**状态** P2-A 至 P2-D 完成。P2-T01 至 P2-T20 定向软件验收通过。

**日期** 2026-12-06

**基线** `1362881`（P1 独立提交）

**工作分支** `codex/p2-unified-topology-pool`

**实施依据** [P2 Specification](Anthill_P2_Unified_Topology_Pool_and_Legacy_Representation_Removal_Specification.md#121-已冻结的实施细则)。D-P2-1 至 D-P2-5 和 §12.1 已冻结。

## 1. 实施范围和真实执行链路

P2-B 将当前结构收敛到 `TopologyPool` 的节点和边。P2-C 迁移 Scoping、GDA、HVA、查询、诊断恢复和实验消费者。P2-D 删除旧模型、旧表、历史查询及其专属消费者，并进行免费软件验收。

```text
授权读（Gateway）→ 原始归档、Observation 与 Evidence（SQLite）
    ├─ relations_from_observation_evidence
    │     → TopologyPool.ingest → put_node / put_edge
    └─ EvidenceAccess 确认材料送达 → Scoping 提取结构
          → submit_topology_update → Host 核对身份、权限与材料
          → put_node / put_edge
               ↓
         DomainTransaction.replace_topology
               ↓
        同一 Case 的 topology_nodes + topology_edges
               ↓
         select_topology（授权、当前性、必要前提）
         ├─ GET_NODE / GET_NEIGHBORS / GET_RELATIONS / GET_DEPENDENCIES
         ├─ FIND_PATH（现有有界 BFS）
         └─ ContextPack.topology / ScopingResult.topology_refs
```

- 任务初始化由 `VerificationCaseApplication._seed_domain` 写入有出处的报告连接。Scoping 与 GDA 的确定性采集由 `DiagnosisReadCoordinator` 归档并提交同一张图。HVA 与显式验证计划的确定性产物在其现有材料提交事务内调用相同的图更新操作。
- Scoping 原生工具在 `investigate_structure` 解码，`_ScopingPass.submit_topology` 传递当轮材料、设备权限和当前可见 ID。Host 使用临时更新副本校验整个提交，图、Case CAS、Need/Lead、诊断事件同事务持久化。
- `select_topology` 当场校验 Evidence applicability、原始窗口及同 Case 端点。LLDP 互证、现有配置依赖组合、前提和有限搜索仍由确定性代码完成。查询对象、路径和上下文直接使用当前图 ID。
- GDA 可在中性假设依据中引用已送达且仍适用的结构。接受时在既有 `diagnosis_turn` 事件保存实际采用的语义和材料；后续读取和恢复判断该引用是否仍适用。E–C–H 的方向性支持、反证及 RCA 继续使用原始 Evidence、Span、Finding、Assessment 的原有准入。
- 报告保留 规格 §13.1 的 P1 对照。P1 的 Agent 边只能在查询的旧发现列表出现，路径得到 `UNKNOWN / RELATION_GAP`。P2 对相同结构断点走 native SDK 和本地回放，得到一条 `COMPLETE / UNVERIFIED` 结构路径。

## 2. 数据与 Function Calling

| 数据 | 身份和当前状态 | 来源 |
|---|---|---|
| `TopologyNode` | `id`、`object`、`attributes`、`sources`、`attribute_sources`。ID 由 Case、类别、规范 ObjectRef 生成。 | 对象和每个已知属性分别保留轻量 `{origin, refs}`。 |
| `TopologyEdge` | `id`、`source`、`target`、`relation_type`、`attributes`、`sources`、`attribute_sources`。无向关系规范端点顺序，有向关系保留端点角色。 | Parser、Agent、声明等来源可支持同一条边；原始来源保留稳定材料引用。 |
| `CaseLead` | ID、描述、可选 ObjectRef/选择器、`OPEN/CLOSED`。 | 可附已授权材料。 |
| `ContextNeed` | 现有 Need 状态和修订，新增当前部分回答的 `answer_summary`、`answer_refs`。 | 完整回答仍经既有 Need 评价，并保留 `resolution_refs`。 |

同一设备的接口、VLAN、VRRP、BGP peer 和策略使用 Catalog 规范身份；跨设备同名接口、不同实例、不同地址族分开。LLDP 远端的报告方本地身份为 `reporter + reported_device + name`，只有适用的 attested alias 才参与解析。路由策略的 import/export 在策略端点身份中已区分，未发现需要额外关系身份机制的现有关系类型。

Host 将原始 `obs:` 绑定到该调用角色已确认且可用的 `receipt:` 窗口；保留的 `span:` 和已实际交付的结构化 Evidence 也可用。来源判断依采集区间、Epoch 和适用范围。明确较新的观测更新指定属性，未提交的属性继续使用自身来源，迟到旧值不会覆盖当前值。无法确定的冲突属性从当前值中排除；竞争物理边阻止路径继续，调查线索保留对应材料。明确移除须提交更新的、完整且适用的来源；节点删除与关联边同事务提交。已诊断引用的历史语义只保存在实际采用它的诊断事件中。

原生调用以 T01 实际请求为例。这次 Case 为 `case:p01`，以下 UUID 为该次回放的真实值。

```json
{
  "objects": [
    {"ref":"CE","object_type":"INTERFACE","identity":{"device":"CE","name":"eth0"},"basis_refs":["obs:e458e556-58bb-4e68-a06b-63400a08ebe5"]},
    {"ref":"ISP","object_type":"INTERFACE","identity":{"device":"ISP","name":"eth0"},"basis_refs":["obs:f0c1ca90-dddd-4d91-b737-1a24b4887f93"]}
  ],
  "relations": [
    {"ref":"link","source":"CE","target":"ISP","relation_type":"PHYSICAL_LINK","basis_refs":["receipt:3cf47edfa35e4566a841e10978a2b283","receipt:bd6a745cbc694324ad5b97a0e1c0b40f"]}
  ]
}
```

| 步骤 | 实际结果 |
|---|---|
| 授权读取、归档、交付 | CE、ISP 各一次 `display interface brief`。Scoping 分别收到上述两个原始窗口，各为 stdout `[0,56)`。读前数据库中图为空。 |
| `submit_topology_update` | `COMMITTED`。CE 节点 `topology:node:df28c08a2b91ccef0527dd8e442d6fd1`，ISP 节点 `topology:node:81e5128669855b51ddbc1bb7728180cf`。 |
| SQLite | 重开后两节点一边，边 `topology:edge:8f927134dc51039af9cb6343dcabae77`。持久来源为上述两个 receipt，origin 为 `AGENT_PROPOSED`。 |
| `GET_RELATIONS`、`GET_NEIGHBORS` | 都返回同一个 edge ID 和来源，无新增物理读取。 |
| `FIND_PATH(CE, ISP)` | `COMPLETE`，一跳，`edge_refs` 和 `material_refs` 指向同一边与同一窗口。运行状态 `UNVERIFIED`，联合适用性仍为 `UNKNOWN`，无 `RELATION_GAP`。 |
| GDA 原始证据 | GDA 上下文携带同一 edge ID；独立 `inspect_evidence(read)` 针对原始 obs 获取或复用自身交付。CE 的 GDA receipt 为 `receipt:5c3587dd94b94048b160f59ab47b9684`。未产生 Finding、Assessment 或 Scoping 写入的 Claim/Hypothesis。 |

对已有节点可按 `node_ref` 增量更新，例如 `{"objects":[{"node_ref":"topology:node:…","attributes":{"oper_status":"DOWN"},"attribute_basis":{"oper_status":["receipt:…"]}}]}`。新增节点必须提供规范身份和材料。已有边可引用现有两个节点与关系类型，提交变更属性的材料。新 ID 由 Host 生成，因此 Agent 可以继续引用原 ID。

T02 的独立合成回放在 Case `case:p01` 写入 **2 个节点、1 条边**。Parser 先写入 `topology:edge:9f413c87d1a8b69fe42375af7a184bce`（`BGP_PEER_ON_DEVICE`），Scoping 使用相同端点和已交付的 `ev:obs:1f79ca71-de37-400c-aafc-e016214f9782:bgp-peer` 提交后得到同一 ID，边合并 `OBSERVATION_DERIVED` 与 `AGENT_PROPOSED` 两项来源。重复提交返回相同 ID，无数据变化。

T15 的独立 HVA 回放通过规范 BGP 边 ID 读取拓扑，并按 Assignment 单独获取原始材料。作用域允许后，Scoping 收据 `receipt:9a0f8d0ccf514f9aa94ccac96e382f23` 和 HVA 收据 `receipt:6295aef2b81e4f0ab957e51435882074` 对应同一 `obs:196f2e16-646c-4f04-9e7a-4a0d25989892` 的 `[0,167)`。HVA 使用原始读的结果及结构化 Evidence 完成现有 Assessment 流程。

## 3. 删除清单与消费者闭包

| 操作 | 文件或符号 | 原职责、消费者与最终去向 | 验证 |
|---|---|---|---|
| DELETE | `contracts/scoping_discovery.py` 中 `DiscoveryRecord`、`DiscoverySource`、Discovery proposal/basis/object/attribute/relation/candidate/lead/answer 类型 | 旧存储、工具 Schema、回放、交接共同依赖的模型。结构进入图；未确认事实进入 Case Leads；Need 答案进入 CaseContext 的 Need。 | T04–T07、T11、T17、T19 |
| DELETE | `case/orchestration/discovery_update.py::commit_discovery_update` 及旧 ID、局部别名、defer、revision/withdraw 路径 | Scoping dispatch 原先写独立记录。由 `topology_update.py::commit_topology_update` 原子写图、Lead 和 Need。 | T01、T11–T13、T19 |
| DELETE | `network/discovery_projection.py::visible_discoveries` | 原 ContextPack、GDA 投递、EvidenceAccess 和恢复的发现可见性分支。统一使用当前图/Case Context 的授权查询。 | T05、T15–T19 |
| DELETE / EXTRACT | `network/relation_projection.py` 中 `RelationProjection`、旧逐记录与分组投影、历史查询 | 原路径索引、ContextPack、查询、进展及 HVA 的第二套结构。保留 LLDP、证据适用性、配置依赖的纯查询计算于 `network/topology_query.py`，临时结果一直指向规范图 ID。 | T01、T03、T08–T10、T19 |
| REPLACE | `network/context.py` 中 `NetworkContextView`、关系登记、记录版本/切片与分组 API；`contracts/relations.py::NetworkRelation` | 初始化、读协调器、HVA、Need 评估、持久化和展示。唯一状态为 `TopologyPool`；`RelationInput` 是确定性提取到提交前的输入，不形成可查询的持久集合。 | T02、T03、T09、T13 |
| RETAIN | `RELATION_SPECS`、`ObjectRef`、Catalog、关系类型/来源、规范配置 Parser 与路径 BFS | 保持网络类型、方向和身份；兼用已有 Evidence 和授权。 | T03、T04、T08–T10 |
| REPLACE | `sqlite_schema.py`、`sqlite_store.py` 的三张旧表及 `network_view`、`create_network_view`、`register_relations`、`append_topology_discoveries` | 唯一图落盘使用 `topology` / `replace_topology`。保留 Case CAS、事务、Evidence、诊断事件和修复存储。 | T13、T14、T19 |
| REPLACE | `diagnosis/scoping/native_tools.py`、`dynamic_scoping.py`、`scoping_runner.py` 和 Scoping prompt | 旧 submit 注册和动态分派退出。新工具、实际变更回执及有界 `topology_refs` / `lead_refs` 用于交接和进展。 | T01、T11、T15、T19 |
| REPLACE | `case/evidence_access.py::_topology`、`contracts/evidence_access.py`、`diagnosis/agents/native_tools.py` | 删除 `include_historical` 解析、旧发现/关系响应。保留分页、访问开销、权限；支持 GET_NODE。授权目录由任务/Inventory 交付，LIST_DEVICES 读图中的 DEVICE。 | T01、T03、T10–T11、T19 |
| REPLACE | `case/context_pack.py`、`contracts/context_pack.py`、`contracts/scoping.py`、`context_projector.py`、`presentation.py`、`coordination.py` | 移除 `PackNetworkContext`、旧关系列表/分组、ScopingResult 重复对象/关系及图修订。ContextPack 交付当前有界节点和边，Case Leads 单列。 | T05、T15、T17、T18 |
| REPLACE | `turn_admission.py`、`epistemic_state.py`、`epistemic_recovery.py` | 删除旧 `discovery:` 中性引用及恢复分支。诊断事件只记录实际引用的语义和材料；恢复重新校验当前引用。 | T15、T16、T18 |
| REPLACE / RETAIN | `verification_host.py`、`verification_runner.py`、`diagnosis/hypothesis_verification/agent.py` | 正式读产生的结构进统一图；`RequestDiscoveryAction` 仍是 scoped Scoping 委派，现有 REPORT 与 Assessment 规则继续适用。 | T02、T09、T15 |
| REPLACE | `tests/integration/run_scoping_experiment.py`、README 与测试脚本 | 运行脚本使用 `tx.topology` 并输出当前 `topology-pool.json` 和规范交接 ID。CLI checkpoint/project/export 通过原诊断事件读取新引用。 | T18、T19 |
| REPLACE | `test_scoping_discovery_update.py` → `test_scoping_topology_update.py`；`test_relation_projection.py` → `test_topology_query.py` | 旧部分提交、append-only revisions、历史查询测试迁移为原子拒绝、幂等、当前性和稳定 ID。保留真实材料、未授权访问、时序和边方向断言。新链路用 `test_unified_topology_acceptance.py` 覆盖。 | T01–T20 |
| RETAIN | 修复 `repair/handoff.py`、`repair/reading.py`，任务权限和采集能力门槛 | 修复使用已采纳诊断结果、Evidence 与 Epoch，沿用原授权/失效保护，无旧拓扑加载器。 | T16、T18 |
| INVESTIGATE | P3 的 Capability Probe、Scoping Skip 和局部探索策略 | 由后续规格重新确认职责边界。 | §7 |

保留的协议词汇包括 `RequestDiscoveryAction`、`DISCOVER`、`discovery_report` 和 Discovery Leads，分别表示现有的认知任务、交接和未确认环境线索。`require_available_network_view` 属于 BGP pre-policy route view 的能力校验。关系查询与路径前提仍可使用关系参数名，引用值为规范边 ID。源码、活动脚本与 README 中旧类、旧表、旧 submit、旧历史参数和旧 projection 的扫描结果为空；测试的负向断言与历史规格中的审计记录保留。

## 4. SQLite Schema 核对

`PRAGMA user_version = 10`，`PRAGMA foreign_key_check` 返回零项。图表只有 `topology_nodes(case_id,node_id,payload)` 和 `topology_edges(case_id,edge_id,source_id,target_id,payload)`。每条边以两个复合外键引用该 Case 的节点。替换事务按边、节点顺序删除，再写节点与边。Lead 保存在既有 `case_contexts.leads_json`，Need 继续使用既有 `context_needs`。

对 v9、v8、v1、非空 v0、未知版本及未 checkpoint 的 WAL 做读写和只读打开测试。检查发生在 Schema 初始化和写连接之前。数据库、WAL/SHM 和原始归档原样通过逐文件字节比较；另从 P1 提交的实际 DDL 创建 v9 数据库，带 255,472 字节 WAL 的夹具也通过。整批提交的 SQLite/预算故障注入在图写入后抛错，事务回滚后能重新提交，原始观测及两次合法设备读取的结算保留。

## 5. P2-T01 至 P2-T20

| 编号 | 验证证据 |
|---|---|
| T01 | `test_p2_t01_path_and_neighbor_use_same_persisted_edge`。证据、调用参数及同边 ID 见 §2。 |
| T02 | `test_current_topology_is_neutral_and_preserves_adopted_material`。Parser 先生成 BGP_PEER_ON_DEVICE，Scoping 提交同语义边，重开后一边拥有两种来源；重复提交为零变化。 `test_parser_and_agent_share_the_same_undirected_edge` 验证逆序、两节点一边及同来源重复幂等。 |
| T03 | `test_directed_reports_and_physical_edge_keep_distinct_semantics`、`test_reciprocity_requires_both_directions_and_a_joint_slice`。区分相同端点的关系类型，单侧只保留实际报告方向。 |
| T04 | `test_graph_keeps_namespace_boundaries_and_rejects_incomplete_identities`、`test_topology_identity_preserves_vrrp_namespace_and_requires_family`、T05。 |
| T05 | `test_p2_t05_unconfirmed_selector_is_a_lead_without_an_edge`。说明文字和不完整端点进入 Case Leads，图为空，路径 `UNKNOWN`。 |
| T06 | `test_p2_t06_and_t07_current_attributes_and_conflicting_links`。UP 后观测 DOWN，迟到的 UP 不覆盖，description 保留各自来源，物理边存在。 |
| T07 | 同一测试提交不具先后顺序的状态和竞争物理边；查询保留材料，冲突属性无当前值，路径出现 `CONFLICT_GAP`，Case 记录两条 Lead。 |
| T08 | `test_path_no_physical_connectivity_for_logical_configuration`。VLAN、VRRP、BGP 配置关系无法拼出物理链路，明确结构边的路径仍为 `UNVERIFIED`。 |
| T09 | `test_binding_relations_are_scoped_and_new_complete_config_supersedes_old_sources`、`test_current_config_conflict_preserves_both_sources_and_blocks_premise` 及 LLDP 互证测试。保留 import/export、VRF、AFI、prefix-list 绑定和共同时间前提。 |
| T10 | `test_p1c_path_honors_joint_time_and_bounds`、`test_path_state_budget_and_required_target` 及 T05/T08。覆盖环路、缺边/目标及 hop、state、deadline。 |
| T11 | `test_invalid_alias_and_independent_cli_on_native_wire`、`test_cli_topology_survives_stop_and_failed_transaction`、`test_span_access_is_case_local`。未交付/错误来源、越角色来源、跨 Case、非法端点与部分非法批次无法落盘，独立合法读正常。 |
| T12 | `test_p2_t12_explicit_current_removal_cascades_without_inventing_absence[wire/CE]`。保留只因未见邻居的边，拒绝旧材料和截断材料；新材料后可显式移除边或节点，关联边一致删除。 |
| T13 | `test_topology_reopens_and_merges_sources_on_one_edge`、T01、T11 的故障注入、`test_scoping_read_commit_rolls_back_material_after_journal_failure`。 |
| T14 | `test_refuses_legacy_schema_without_touching_database_or_archive`、`test_refuses_legacy_schema_still_in_wal_without_opening_for_write`、`test_open_refuses_newer_schema`、`test_new_schema_only_creates_current_tables`。 |
| T15 | T01 的真入口 Scoping → GDA 及 `test_native_verification_discovers_structure_and_resumes` 的 scoped Scoping → HVA。后者核对原有委派、交接、Verifier 的 Evidence 检查、Assessment 与跨授权拒绝。Scoping 和 HVA 对同一 167 字节 stdout 分别取得各自的 receipt，HVA 在自己的 Assignment 中执行 read，命中自身当前已交付窗口。 |
| T16 | `test_current_topology_is_neutral_and_preserves_adopted_material`。置换同 ID 的属性或改变 Epoch 后恢复不再采用旧结构，诊断事件继续保留原值；方向性使用被拒。修复原有适用性和授权由 `test_repair_entry.py` 回归。 |
| T17 | T05、T07 和 `test_current_topology_is_neutral_and_preserves_adopted_material`。Lead 交接、关闭、部分与完整 Need 答案、Case 重开。 |
| T18 | 已在 T01 实际 v10 库执行 `resume --diagnosis`、`--project-diagnosis`、`--export-graphs`，两个 JSON/SVG 图和 checkpoint 成功生成。同一套修复入口测试通过。旧实验脚本的迁移以本地 Q1 fixture + MockTransport 实际运行，得到一节点以及 mock GDA 输入。脚本记录了三次请求，另有一次 mock GDA 截取。 |
| T19 | 动态功能注册、原生 dispatch、实际数据库 Schema、全仓活动引用扫描；`ruff check --select F src tests`、`compileall`、`git diff --check`。 |
| T20 | 全量免费软件回归及 P1 失败 node ID 对照见 §6。 |

## 6. 全量软件回归与源码统计

以同一 Python 环境和四组 pytest 分片执行。从单元、Agent 到全部集成测试关闭 Live lab，使用软件 fixture。结果按 pytest 的准确 node ID 对照。

| 检查 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| P1 `1362881` 基线 | 2,195 | 8 | 1 |
| P2 工作树 | 2,187 | 7 | 1 |

新增失败 0。一个拓扑相关的基线失败通过迁移到新工具拒绝流程得到覆盖，七个基线失败仍待后续处理。Live lab 跳过 1 项。付费模型调用 0。测试数量变化来自移除旧版本/分组/部分提交的重复契约及补充当前图、权限、事务和 SDK 验收。

| 基线失败 node ID | P2 结果 |
|---|---|
| `tests/diagnosis/test_agent_roles.py::test_packaged_role_uses_full_prompt[diagnosis.verifier]` | 仍失败，Verifier prompt 版本预期值与现有版本不符。 |
| `tests/integration/test_diagnose_entry.py::test_p1a_scoping_host_admission_and_partial_stops[bad-relation]` | 通过。新拓扑工具拒绝非法结构，按现有 CLOSING 流程有界结束。复核零物理读取、零 Finding、零拓扑边。 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[False]` | 仍失败，软件 fixture 缺少预期的 read_feedback。 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[True]` | 仍失败，软件 fixture 缺少预期的 read_feedback。 |
| `tests/unit/test_device_config_capability.py::test_permission_policy_allows_bgp_by_default` | 仍失败，当前策略拒绝 BGP 配置段。 |
| `tests/unit/test_p4_a_1_open_goal_and_assessments.py::test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope[True]` | 仍失败，父级作用域用例的 BGP 配置读取未获权限。 |
| `tests/unit/test_raw_outputs.py::test_committed_case_authority_and_legacy_observations` | 仍失败，归档读取按当前 Case 权限拒绝 BGP 配置段。 |
| `tests/verification/test_plan_admission.py::test_model_planner_proposes_policy_while_frr_profile_awaits_attestation` | 仍失败，计划记录后没有批准的设备调用。 |

以下统计相对 P1，计入新增文件，按 `git diff --numstat` 的行数规则计算。完整替换的文件以删除和新增单列。用户原有 .gitignore 改动和报告文档不计入产品变更。

| 类别 | 涉及文件 | 新增 | 删除 | 净变化 |
|---|---:|---:|---:|---:|
| 产品源码（含运行时 prompt） | 43 | 2,380 | 3,314 | -934 |
| 测试 | 41 | 2,535 | 2,695 | -160 |
| 活动实验脚本 | 1 | 6 | 11 | -5 |
| README | 1 | 11 | 23 | -12 |

仍保留的计算主要是权限/证据适用检查、带时间和方向的 LLDP 互证、路由策略前提以及有界路径搜索。图本身由两张当前表持久化。四个旧产品模块完全退出。

## 7. P3 交接和长期约束

- 沿用 AGENTS.md 的 Agent/Host/Pool 职责。Topology Pool 仅持有当前结构；Host 校验身份、范围、材料及事务；开放认知由 Agent 完成。原始 Evidence 与 E–C–H 继续独立。拓扑引用不能代替诊断证据或配置执行授权。
- Capability Probe 的职责边界和 Scoping Skip 的适用条件留给 P3。P3 继续审查授权边界、种子与调查足迹、读取/交付预算、进展与退出策略。P2 的适配仅针对实际结构及材料变化。
- 保留现有 HVA 委派、Assessment 与 GDA 结案契约。Q1 的本地回放只验证软件路径。真实 Scoping 能力验收仍在 P4，需另行授权预算。
- 用户已有 `.gitignore` 修改保持原样，Git blob 为 `44b290c9975ec9495d2c32962e461f27e3f0dc28`。历史数据库、归档与已有实验文件保留。

## 8. Finalization

### 8.1 最终状态与 Git 基线

| 事项 | 最终状态 |
|---|---|
| D-P2-1 至 D-P2-5 与 §12.1 | ACCEPTED / FROZEN |
| P2-A 至 P2-D | COMPLETED |
| Software Acceptance | PASSED，P2-T01 至 P2-T20 全部通过 |
| Live Agent Acceptance | DEFERRED TO P4 |

P3 的唯一代码基线为 `9fc746f4d9279f338a0e4d6a11894480e0a5b2f7`（`refactor: unify topology pool and remove legacy topology representations`）。本节由后续仅修改本报告的文档提交补记该哈希。所引用的代码树为通过软件验收的 P2 实现，相对 P1 产品源码净减少 934 行。

### 8.2 遗留代码闭包

| 核验项 | 结果 |
|---|---|
| 类型与独立投影 | 活动源码中未发现旧 `DiscoveryRecord`、`DiscoverySource`、`NetworkContextView`、`NetworkRelation`、`RelationProjection`、`visible_discoveries`、`historical_discoveries` 的定义、导入或生产调用。Scoping、GDA 和 HVA 的结构消费者读取统一图的 `TopologySelection`；路径查询、CLI 导出、诊断事件与恢复均沿用 P2 迁移后的引用。 |
| 原生工具与历史字段 | 检查了 Scoping、GDA、HVA 的注册、Schema、分派和 prompt。Scoping 注册 `submit_topology_update`，三个角色共享 `query_topology`。旧 `submit_discovery_update` 与查询字段 `include_historical` 无生产注册。测试中的 `include_historical` 和 `discovery_refs` 命中分别用于验证字段未注册和旧字段被拒绝。 |
| SQLite 和 Repository | 从最终工作树实际创建临时库。版本为 v10，`foreign_key_check` 无错误，拓扑表只有 `topology_nodes`、`topology_edges`。旧 `network_views`、`network_relations`、`topology_discoveries` 及 `network_view`、`create_network_view`、`register_relations`、`append_topology_discoveries` 均未注册。 |
| 合法 Discovery 术语 | `RequestDiscoveryAction`、`request_discovery`、`DISCOVER` 和 `discovery_report` 用于 HVA 发起的 scoped Scoping 委派及反馈。Discovery Leads 是 Case 的轻量调查线索。它们的生产消费者使用 P2 当前图和证据契约。 |
| 文档和数据命中 | [README 的旧关系字段说明](../README.md#L217) 仍列有 `NetworkRelation`、`source_object`、`target_object`、`version_anchor` 等旧关系记录字段，会误导阅读初始化与拓扑契约的开发者。实际运行使用 `TopologyEdge` 及来源引用。按本次只读核验范围登记此处文档偏差。P1 历史记录、P2 删除清单及 CTBench 归档日志中的设备字段 `DiscoverySource` 保留原语义。 |

闭包复核中，工具、SQLite、原生 Scoping/HVA 和拓扑回放共 56 项通过。Ruff 未定义名称和导入检查、暂存差异检查均通过。扫到名称相似的 `read_relation_projection` 时，核对了它实际返回当前图的授权查询结果。

### 8.3 AGENTS.md 同步

已更新 §1、§4、§4.2 和阶段边界。长期规则明确当前 Case 只有一张 Topology Pool，Parser 和 Agent 使用同一套节点、边，禁止双轨存储、独立 Discovery Record、兼容投影和拓扑认识历史。Evidence Pool、Topology Pool 和 E–C–H Graph 各负其责。结构关系只提供诊断上下文，结构路径不证明业务可达。Agent 负责开放认知，Host 负责确定性执行和数据完整性。

### 8.4 冻结的软件回归基线

**2187 passed，7 failed，1 skipped，新增失败 0。** 以下处理阶段为建议，具体整改需经相应阶段授权。

| pytest node ID | 本次观察到的失败 | 建议处理阶段 |
|---|---|---|
| `tests/diagnosis/test_agent_roles.py::test_packaged_role_uses_full_prompt[diagnosis.verifier]` | Verifier blueprint 版本为 27，测试期望 25。 | P5，核对 HVA prompt 与角色契约。 |
| `tests/unit/test_device_config_capability.py::test_permission_policy_allows_bgp_by_default` | `ReadPermissionPolicy.check` 拒绝 BGP 配置段，报 `config section not allowed by policy: bgp`。 | P3 授权边界审查时登记给独立的 Host 权限与 fixture 维护。 |
| `tests/unit/test_p4_a_1_open_goal_and_assessments.py::test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope[True]` | 父级设备范围用例中，`permits_observation` 对 CE 的 BGP 配置读取返回 False，测试期望 True。 | P5，核对 HVA 父级委派与已有授权的交集。 |
| `tests/unit/test_raw_outputs.py::test_committed_case_authority_and_legacy_observations` | 从已提交 Case 重开并读取 stdout 时，任务契约拒绝 BGP 配置段，报 `config section not allowed by task: bgp`。 | P3 Evidence Delivery 审查时核对归档 fixture 与当前任务授权。 |
| `tests/verification/test_plan_admission.py::test_model_planner_proposes_policy_while_frr_profile_awaits_attestation` | 已记录一条验证计划，fake adapter 零次调用，测试期望一次。 | P5，复核验证计划的准入、能力证明与派发。 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[True]` | fixture 读取缺失的 `read_feedback`，Case 为 FAILED，期望 COMPLETED。 | P5，复核 GDA–HVA 反馈与诊断恢复。 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[False]` | 同一 fixture 缺少 `read_feedback`，Case 为 FAILED，期望 ABSTAINED。 | P5，复核反馈缺失分支与部分结论恢复。 |

收尾沿用已通过验收的实现和测试断言。付费 LLM 调用为 0。

### 8.5 P3 待审查

| 事项 | 审查问题 |
|---|---|
| Task Interpretation 与自主 Scoping | 明确任务解释应交付的症状、意图和种子信息，以及 Scoping 自主决定调查方向的职责。 |
| Capability Probe | 明确能力探测的职责、时机、授权、结果和成本。 |
| Scoping Skip | 明确哪些 Case 条件和材料覆盖足以跳过初始 Scoping。 |
| Authorization Boundary、Initial Seeds、Investigation Footprint、Exploration Frontier | 分清访问授权、起点、真实调查足迹与待查边界，以及各自更新依据。 |
| Function Calling 与 Evidence Delivery | 检查工具投递、材料窗口、真实送达和接收方引用的契约。 |
| Scoping Context Projection | 审查初始与后续上下文需要交付的授权、结构、证据和未解问题。 |
| Investigation Budget | 审查调用、读取、归档/交付、上下文和耗时的预算边界。 |
| Progress、Sufficiency 与 Termination | 分清调查进展、证据充分性和停止条件，保留实际缺口。 |

这些事项在 P3 规格正式冻结后才进入代码实施。

### 8.6 最终工作区

基线提交及本节的文档补记提交位于 `codex/p2-unified-topology-pool`。用户原有的 `.gitignore` 修改仍未暂存，Git blob 为 `44b290c9975ec9495d2c32962e461f27e3f0dc28`。历史数据库、证据归档及其他忽略文件保留在原位置。
