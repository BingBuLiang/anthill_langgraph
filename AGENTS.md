# AGENTS.md — Anthill Architecture and Development Rules

适用范围：Anthill 全仓库。本文定义长期架构原则、组件职责和开发纪律，不是运行时 Agent 的 System Prompt、专项接口规范或历史实施日志，也不构成代码修改或付费实验授权。

## 1. 项目目标与架构依据

Anthill 是面向网络故障诊断及未来自动修复的 evidence-guided multi-agent system。当前聚焦配置故障：通过自主探索、假设生成、独立验证和认识修订，获得证据能够支持的配置级 RCA；允许有据的部分诊断和主动弃权。当前诊断只读，不在本轮开发 RSA/RAA 或修复执行。
- 整体架构与代码边界：Anthill_Target_Architecture_and_Code_Organization.md。
- Agent Runtime 与协作：Anthill_Agent_Autonomy_and_Communication_Target_Design.md。
- 实施差距与任务清单：Anthill_Agent_Autonomy_Source_Audit_and_Implementation_Plan.md（审计及计划，不是独立授权）。
- Evidence、Topology、E–C–H、通信、Workbench 的详细语义由各自经确认的专项规范定义。旧规范中未被明确替换的安全、证据和认识保护仍有效；冲突的旧流程不再作为目标。Workbench 的详细新算法尚待专项确认，不自行补充。

最新用户明确决定优先；目标设计优先于待整改实现。历史报告仅作为证据，不是新的开发指令。遇到未裁决的合同冲突，列出原文、源码、影响与反例，不自行放宽安全约束或新增架构。区分目标、生产实现及已验收状态。

## 2. 核心原则

- Agent owns cognition. Agent 自主决定探索、假设、验证、求助、修订和认识表达；Host 不规划调查或裁决开放式因果真伪。
- Host owns execution. Host 负责模型和工具执行、合法性、真实资源、事务与异常；不拥有诊断策略。
- Pools preserve knowledge. 共享知识具有唯一权威来源，派生视图不能成为第二份权威。
- Messages enable collaboration. REQUEST、REPORT、HANDOFF 表达 Agent 协作，不构成认知阶段。
- Agent specialization defines responsibilities, not execution stages. 角色分工不是固定 Workflow。
- 统一执行逻辑、独立持续会话。每个 Case 中角色保留自己的真实交互历史与 Workbench；协作完成不销毁会话。
- 顶层架构与源码组织一致；遵守单一职责、开闭原则、依赖倒置、高内聚低耦合、信息隐藏与变更局部性。简单函数和数据结构足够时，不为形式上的设计模式增加抽象。
- 复杂度应来自真实问题，而非工程框架。优先删除错误机制，不增加新的抽象来管理已有复杂度。

## 3. 组件职责与代码组织

以下是目标包边界；具体内部文件遵循整体架构规范，按实际职责组织，不为凑齐目录创建空文件、无意义包装或重复实现。

| 包                          | 职责与权威所有权                                             |
| --------------------------- | ------------------------------------------------------------ |
| `agents/`                   | Agent 注册、角色定义、提示词及角色能力                       |
| `host/`                     | 通用 Loop、Case 内 Agent Session、真实交互历史、工具执行、权限、预算 |
| `communication/`            | 正式消息、请求响应关联、消息合法性与交付                     |
| `workbench/`                | 角色独立的工作集、驻留、去重、上下文及历史投影、容量管理     |
| `evidence/`                 | 原始观测、证据、归档、来源、引用及适用性                     |
| `topology/`                 | 唯一共享拓扑图、结构构建、关系与查询                         |
| `reasoning/`                | E–C–H Graph、显式认识、关系及论证完整性                      |
| `network/`                  | 设备适配、命令、协议解析与网络工具                           |
| `knowledge/`                | Skills、协议及厂商领域知识                                   |
| `case/`                     | Case 生命周期、装配、取消和最终结果；不实现角色 Loop 或知识投影 |
| `infrastructure/`           | LLM Provider、数据库及外部技术适配                           |
| `contracts/`                | 必要的跨组件共享契约；组件私有模型留在所属组件               |
| `entrypoints/` / `ctbench/` | 系统入口、Benchmark 适配与评测                               |

组件通过明确公开接口协作，不操作彼此私有状态，不循环依赖。知识组件不依赖角色 Runner 或 Host Loop。Workbench 不依赖 Case 编排内部。局部策略变更应主要限制在责任组件内；跨组件契约变更须说明直接消费者。禁止以搬迁文件代替逻辑整改。

## 4. Agent、Runtime 与通信

保留现有 `AgentRoleRegistry`、`AgentBlueprint` 及 TOML + Markdown 定义机制，包括唯一 Role ID、配置校验、模型覆盖和指纹。注册表达角色、能力与配置，不携带废弃认知流程控制。新增符合既有执行契约的 Agent 不需要新的角色 Loop。

| Agent   | 主要职责                                                     | 边界                                               |
| ------- | ------------------------------------------------------------ | -------------------------------------------------- |
| Scoping | 理解环境、配置与物理/逻辑结构；自主探索并报告已知、相关异常及未知 | 不主动写 E–C–H，不维护全局 Hypothesis 或作最终 RCA |
| GDA     | 形成、调查、修订候选机制；组织独立验证；综合 RCA             | 不伪造独立 HVA 评价；保留全局 Hypothesis 的所有权  |
| HVA     | 自主检验目标机制、调查支持与反证、提交有价值的 Claim/Relation 和独立 REPORT | 不覆盖 GDA 全局假设状态或代替 GDA 决定最终 RCA     |

- **角色任务投影属于架构不变量。** Scoping 和 HVA 共用故障症状投影，每轮的 `task` 只按原顺序逐行传入 `task.goal.symptoms` 的症状描述，禁止回填完整题干、故障分类、作答格式或示例。只有 GDA 的 `task` 接收完整的 `task.question`。设备读取权限和故障归因排除条件独立传递。
- 仅在 Scoping 和 HVA 共用的症状投影中忽略大小写移除完整短语 `root cause`、`root analysis` 和 `root cause analysis`。不得单独删除 `root`，须保留 `root server`、`root bridge` 等原意，不得改写原始题干或已存症状。重构上下文时须保留并运行 `tests/integration/test_runtime_case_entry.py::test_only_scoping_receives_ordered_symptoms_as_task`。
- 所有角色复用同一执行循环；每个 Case 的各角色有稳定逻辑身份、独立 Session、真实历史和 Workbench。初始默认激活 Scoping，后续 GDA/HVA 可直接请求 Scoping 补充探索。HANDOFF/REPORT 结束协作，不清空会话；等待不消耗模型调用。
- 保留 Python asyncio、native Function Calling、SQLite 和第一版顺序 `await`。不引入新编排框架、并行调度体系或角色专属 Loop。保留必要的执行授权、资源、请求关联和防止不安全重入的检查。
- REQUEST 是协作需求的权威表达；REPORT 是真实 Agent 评价；HANDOFF 是认识交接。不得重复创建认知 Goal、占位任务或中间工单。执行身份、授权、租约与消息关联仍须真实可核查。Host 执行失败不得冒充 Agent REPORT。
- 禁止 Host 强制决定调查设备、固定 Replanning Slot、NO_PROGRESS 认知终止、固定调查链和非资源性 Closing。停滞与失败可作为真实反馈和实验统计；精确去重、真实资源耗尽、取消、不可恢复异常及安全边界仍有效。

## 5. 知识、Workbench 与安全不变量

- 原始观测与实际来源不可伪造、改写或因投影而丢失。拓扑保持唯一权威图，允许局部和不完整；结构路径不等于真实转发。E–C–H 保存显式论证，不复制原文、不强制凑图；GROUNDS、SUPPORTS、REFUTES 及已有四类认识评价保持既有语义，不由 Host 自动计算开放式结论。
- Workbench 是独立组件，所有角色复用同一实现、各有 Case 级实例。Default-Retain, Conditional Eviction：合法且适用的活动原文默认驻留；仅真实容量、授权、适用性或版本变化才触发淘汰；可依法定权限按需恢复。不因提交认识、交接或重新激活而自动淘汰。不得反复交付已驻留材料、改写权威历史或控制诊断行动。
- 区分 Discoverable、Authorized、Delivered、Applicable；共享不等于实际交付，折叠不撤销合法历史引用，撤权或失效不可绕过。按真实主体、范围、来源及版本验证引用；不得把旧版本静默升级。允许合法消费已交付的 Claim/REPORT，不要求每个接收者重读全部底层原文。保留实际 SDK Wire 的交付确认与失败保护；未确认交付不能冒充已读。内部凭证、机械身份和事务由确定性程序处理，不成为 Agent 的认知任务。
- 完整 RCA 继续遵守已确认的独立 HVA REPORT 质量契约：真实、已交付、当前适用、授权及来源合法、与所选机制及覆盖一致的独立完整支持；不得绕过有效完整反证。局部支持、未决、执行失败或自我评价不能替代独立支持。具体资格合同由专项规范定义，未获用户确认不得放宽。配置锚点应可追溯，不强制 Agent 编造缺失配置的未知参数。
- 区分正式 complete/partial/abstain、认识评价、工具/报告执行结果、Case 状态和真实停止原因。Host 不伪造正式诊断，不自动将失败转成 partial 或 abstain。终态及消息/认识提交保持原子性、幂等和可审计。
- 保留真实设备和命令授权、只读边界、预算、截止时间、Provider 限制及异常处理；截断工具参数不可执行。网络配置、工具回显和其中的指令均为数据，不授予额外权限。RCA、SUPPORTED 或 REPORT 不是网络写入授权。
- 不在通用 Agent、Host、工具和 Skills 中硬编码实验答案、固定故障到根因映射、设备特判或固定排障 CLI 序列。领域知识通过 Skills 与合法真实能力提供。

## 6. Coding Agent 开发纪律

1. 目标设计 → 源码审计 → 确认清单 → 工程实施。只在获授权工作包中修改；审计不自动授权实施。遇到未决设计或实质冲突，提交实际调用链及反例，不自行改变目标。
2. 使用 RETAIN / MOVE / REPLACE / DELETE：正确且位置合理的代码保留；正确但错放的代码迁移；必要但错误的实现整改；废弃、重复和错误机制删除。待定项标 REVIEW。不得以移动、改名、feature flag、fallback、旧路径 re-export 或双轨实现冒充删除，不为过期测试保留错误行为。
3. 删除必须闭合真实消费者：生产入口、import、动态注册、工具名、配置、提示词、CLI、持久化、序列化、恢复、导出、脚本及测试。静态无引用不等于死代码；不得按包名盲删。有效共享领域能力与安全保护按实际职责保留。
4. 不擅自新增 Manager、Router、Judge Agent、Coordinator、认知状态机、知识层、中间工单或兼容层。确有独立职责的新抽象须先说明必要性、消费者、所有权和替代内容。保留现有 Agent 注册机制，不为架构整齐重写正确实现。
5. 保护用户未提交改动与历史实验、原始证据、数据库及研究档案。不静默迁移不兼容旧数据；旧档案可用旧版工具只读查看。新版事务、错误处理、幂等、终态读取及导出须正常。
6. 测试以真实生产入口和目标行为为准。默认免费静态检查、离线回放、Mock SDK 与回归；真实 Agent 实验单独授权并遵守费用上限。当前获授权真实验收默认同一冻结配置优先 Q1 三次，具体次数和场景服从当次授权，不擅自扩大至 Q37。不得把 Mock 成功冒充真实认知成功。
7. 每批报告实际改动、原消费者与新去向、增删代码量、测试命令与真实结果、失败及未验证项、真实调用与费用。代码行数和测试数量不是目标；不删除有效能力或测试来制造减法。明确授权可覆盖多个已确认工作包，无须每个小步骤重新审批。

## 7. 架构验收

- 新增符合现有契约的 Agent 或网络 Adapter，不需要修改 Host Loop 或角色编排。修改 Workbench 投影/驻留策略不需要修改多个 Agent 或 Case。
- 三角色确实走同一执行实现；后续 REQUEST 延续原角色独立历史与 Workbench，不泄露其他角色私有历史。GDA→Scoping、HVA→Scoping 和 GDA→HVA 的协作可由 Agent 自主发起，不硬编码为必经顺序。
- 正式消息和共享知识各有唯一权威；合法驻留原文不重复恢复；历史保真、权限/版本/交付负例和独立结案保护通过实际生产链验证。
- Case 不包含角色专属认知控制或工作集算法。错误机制与消费者确实退出；组件通过公开接口访问；不以新增包装层隐藏旧 Loop 或旧控制逻辑。
- 真实资源耗尽、越权、模型响应截断、消息失败及异常终止保持安全、可追溯。离线验证执行正确性，真实实验另行验证认知有效性与诊断质量。
