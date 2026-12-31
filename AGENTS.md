# AGENTS.md — Anthill Architecture and Development Rules

适用范围：Anthill 全仓库。本文定义长期架构原则、组件职责和开发纪律，不是运行时 Agent 的 System Prompt、专项接口规范或历史实施日志，也不构成代码修改或付费实验授权。

## 1. 项目目标与架构依据

Anthill 是面向网络故障诊断及未来自动修复的 evidence-guided multi-agent system。当前聚焦配置故障：通过自主探索、假设生成、独立验证和认识修订，获得证据能够支持的配置级 RCA；允许有据的部分诊断和主动弃权。当前诊断只读，不在本轮开发 RSA/RAA 或修复执行。

### 可靠性优先（Reliability-First Diagnosis）

在允许的资源预算内，优先保障诊断结论的正确性、证据忠实性和根因覆盖率。Token 消耗与执行时间是资源约束和次级优化目标。不得为节省资源而降低证据要求、隐瞒不确定性或将未完成的调查报告为已完成。

对具备独立、确定性验证条件的网络命题，优先采用可复核的计算过程。接受验证结论前，核对证据范围与完整性、事实提取的忠实性、语义模型的适用性，以及断言与原命题的对象、条件和量词是否一致。程序执行成功或断言通过本身不足以证明原命题成立。

区分验证失败、证据不足和有效反例。验证未完成或超出当前能力时，明确保留证据依据、推理前提、适用范围及剩余不确定性，不得将自主推断标为已独立验证。证据不足时继续调查，或有据地部分结案、保留未知。评价可靠性时同时报告有效结论的覆盖率，避免以过度弃权掩盖漏诊。

# Coding Agent 开发要求

Behavioral guidelines to reduce common LLM coding mistakes. Merge with project-specific instructions as needed.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.


### Agent 接口简洁性（Agent-Facing Simplicity）

Agent 面向网络诊断任务进行探索、分析、推理、验证及协作，不承担底层运行时和数据管理职责。

向 Agent 提供含义明确、结构简单、易于使用的工具接口、数据对象及引用标识。隐藏内部存储结构、对象映射、任务归属、实例调度、事务管理及上下文管理等实现细节。

凡能够由 Host 根据当前执行环境确定性获取、推导、校验或补充的信息，不应要求 Agent 重复提供。对于影响诊断推理、证据有效性或假设验证的必要信息，应以清晰的业务语义提供给 Agent。

由 Host 保障引用完整性、权限、版本关联、消息路由及运行状态的一致性。对于工具调用错误，提供明确且可操作的反馈，不要求 Agent 理解或修复内部运行时机制。

工具接口应围绕实际诊断需求设计，不应直接暴露底层数据结构。新增底层实现机制时，优先保持 Agent 接口的稳定性，避免将工程复杂性转移给 Agent。

### 工具错误的完整反馈与可恢复性

Host 应在一次工具调用中汇总所有能够独立、确定性识别的参数、引用和业务约束错误。单项失败不应中断其他独立校验。缺少前置条件时，跳过依赖该条件的判断，避免产生误导性的衍生错误。

反馈应按原始输入定位字段和对象，说明失败原因及可执行的修正方法。同类错误可以合并说明，但必须列全受影响的字段和对象。使用 Agent 可见的标识，不泄露未授权信息。

完整反馈必须保持既有授权、证据要求和事务原子性。校验失败不得造成部分提交或其他非预期状态变更。

### 工具授权

调查目标、委托对象、故障定位范围和默认拓扑投影范围不自动收窄数据读取权限。Agent 可为完成当前任务，在 Case 授权和明确的访问限制内自主探索相关设备、上下游依赖及反证。委托范围仍约束任务归属和交付职责。

除通信工具外，角色可用的工具均在对应角色配置的 `tool_tags` 中显式声明。Host 根据配置和当前运行状态生成菜单，执行时统一检查工具是否属于当前实例的有效工具集合。通信工具由 Host 按既有通信协议和运行状态提供，无需在角色配置中重复声明。

执行层和工具实现不得按角色名另设工具授权表或专用授权分支。工具保留业务所需的数据所有权、任务归属、委托范围、引用合法性和实际交付检查。授予一个工具不隐含授予另一个工具。


## Architecture Boundaries and Change Discipline

### 1. 分层架构原则（Layered Architecture）

本项目采用分层、模块化架构。每一层和每个组件具有明确的职责、接口与边界。

- 每一层负责正确实现自身职责，不应承担属于其他层的职责。
- 组件通过明确的公共接口进行协作，不依赖其他组件的内部实现。
- 上层不应关心下层如何实现其能力，下层也不应感知上层的具体业务意图，除非既有接口契约明确要求。
- 优先保证各组件的独立正确性，再通过接口完成系统组装。
- 不得因局部实现问题而擅自重新划分组件职责、改变架构层次或调整组件之间的依赖关系。

### 2. 局部修复原则（Locality of Change）

修复问题时，首先确定问题实际归属的层次和组件，并优先在该组件内部完成修复。

遵循以下原则：

- 哪一层出现问题，就修复哪一层。
- 哪个组件违反了接口契约，就修复哪个组件。
- 不得通过修改其他正常工作的组件来迁就存在缺陷的组件。
- 不得将局部 Bug Fix 扩大为跨组件重构或系统性架构调整。

例如，链路层的内部实现存在缺陷，应当修复链路层，而不是同时修改已经正确工作的网络层和传输层。

在既有接口能够正确表达需求的情况下，不得修改接口。

### 3. 最小必要变更（Minimum Necessary Change）

当前任务的需求构成变更范围的边界，而不是整个代码库的改进机会。

仅修改实现当前任务所必需的代码、测试和相关文档。

禁止未经授权进行以下操作：

- 重构与当前任务无关的代码。
- 重命名或删除已有公共接口。
- 修改无关组件的数据结构、状态机或行为契约。
- 调整无关模块的目录结构、依赖关系或代码组织。
- 删除暂时未被当前调用路径使用的既有能力。
- 为解决局部问题引入新的框架、抽象层或通用管理组件。
- 以代码清理、优化、一致性或技术债治理为理由扩大修改范围。

发现其他缺陷或改进机会时，应独立记录并报告，不得在当前任务中擅自修复。

### 4. 跨层变更审批（Cross-Layer Change Approval）

默认保持既有架构、公共接口、数据模型和组件行为契约不变。

如果发现当前问题无法在归属组件内部正确解决，且必须修改其他层次或公共接口，应在实施前：

1. 说明问题的实际根因和归属组件。
2. 说明为什么现有接口无法支持局部修复。
3. 列出必须修改的其他组件及其必要性。
4. 说明对已有行为及兼容性的影响。
5. 提供最小跨层变更方案。
6. 等待用户批准。

未经批准，不得实施超出当前任务授权范围的架构或契约变更。

已经由任务明确授权的跨层变更，以及维持既有契约所必需的局部调用适配，不需要重复审批，但必须说明其必要性。

### 5. 变更前检查（Pre-Change Review）

修改代码之前，明确：

- 当前任务的目标。
- 问题归属的层次与组件。
- 根因及被违反的行为契约。
- 预计修改的模块。
- 必须保持不变的接口和行为。

如果实际调查发现需要扩大变更范围，应重新评估，而不是直接扩大修改范围。

### 6. 测试与验收（Verification）

测试应验证修复后的正确行为，而不是通过修改测试掩盖生产代码缺陷。

- 保留与当前任务无关的测试及其保护的行为契约。
- 仅在需求明确改变原有契约时，调整相应测试。
- 不得通过删除测试、放宽断言或绕过检查获得虚假的测试通过结果。
- 不得覆盖、回退或删除用户已有的无关修改。

完成任务后，检查完整 Git Diff，逐项确认所有变更均与当前任务直接相关。

最终报告应明确：

1. 修复了什么问题。
2. 修改了哪些组件，以及为什么必须修改。
3. 保留了哪些公共接口和原有行为。
4. 是否存在跨层修改及其授权依据。
5. 发现但本轮未处理的其他问题。

### 7. 核心准则

正确性优先于代码美观，架构边界优先于局部便利，最小必要变更优先于机会性重构。
不要因为某个组件需要修复，就重新设计整个系统。
如果已有设计能够通过局部修改正确运行，则优先修复实现，而不是修改设计。