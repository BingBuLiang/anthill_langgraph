---
skill_id: kb.method.kc_8686efb1866bd8e89ebb
version: 1.0.0
kind: diagnostic
summary: [method] 包头等价划分结合显式状态模型检查
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
related_capabilities: []
references: []
---

# [method] 包头等价划分结合显式状态模型检查

- Card ID: `kc_8686efb1866bd8e89ebb`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
Plankton 用等价划分处理大包头空间，再用显式状态模型检查探索协议执行行为。其论文报告的优化包括状态哈希、偏序归约和按策略剪枝。

## Procedure
- 按行为等价性划分包头空间; 对协议行为执行显式状态模型检查; 在模型允许的范围内应用状态哈希、偏序归约和策略剪枝

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 仅在已实现的协议及模型范围内检查。
- 配置验证不等同于自动找出实际根因。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
