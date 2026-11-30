---
skill_id: kb.method.kc_13386bfdebcd52c53839
version: 1.0.0
kind: diagnostic
summary: [method] 以 SOP 流程对动作编排施加软约束
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - service
related_capabilities: []
references: []
---

# [method] 以 SOP 流程对动作编排施加软约束

- Card ID: `kc_13386bfdebcd52c53839`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud_service`
- Source: `flow` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
Flow-of-Action 将 SOP flow 写入提示，指导 MainAgent 的动作编排和 ActionAgent 的候选动作生成。它是保留灵活性的软约束，而不是强制执行的工作流。

## Procedure
- 先匹配与事件相关的 SOP; 缺少匹配 SOP 时考虑生成 SOP; 将 SOP flow 放入相关 agent 提示以引导动作

## Conditions
- other 指 SOP、相关工具和事件输入。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 生成的 SOP 不自动成为可信知识；仍须审核。
- 提示软约束不能保证全局收敛。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
