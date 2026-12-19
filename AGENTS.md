# AGENTS.md — Anthill Architecture and Development Rules

适用范围：Anthill 全仓库。本文定义长期架构原则、组件职责和开发纪律，不是运行时 Agent 的 System Prompt、专项接口规范或历史实施日志，也不构成代码修改或付费实验授权。

## 1. 项目目标与架构依据

Anthill 是面向网络故障诊断及未来自动修复的 evidence-guided multi-agent system。当前聚焦配置故障：通过自主探索、假设生成、独立验证和认识修订，获得证据能够支持的配置级 RCA；允许有据的部分诊断和主动弃权。当前诊断只读，不在本轮开发 RSA/RAA 或修复执行。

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

### 工具授权

除通信工具外，角色可用的工具均在对应角色配置的 `tool_tags` 中显式声明。Host 根据配置和当前运行状态生成菜单，执行时统一检查工具是否属于当前实例的有效工具集合。通信工具由 Host 按既有通信协议和运行状态提供，无需在角色配置中重复声明。

执行层和工具实现不得按角色名另设工具授权表或专用授权分支。工具保留业务所需的数据所有权、任务归属、委托范围、引用合法性和实际交付检查。授予一个工具不隐含授予另一个工具。
