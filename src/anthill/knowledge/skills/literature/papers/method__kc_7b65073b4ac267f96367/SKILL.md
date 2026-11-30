---
skill_id: kb.method.kc_7b65073b4ac267f96367
version: 1.0.0
kind: diagnostic
summary: [method] 基于策略的剪枝
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - configuration
  - verification
related_capabilities: []
references: []
---

# [method] 基于策略的剪枝

- Card ID: `kc_7b65073b4ac267f96367`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network (configuration verification)`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
Plankton根据策略定义的源节点集，只分析从这些节点出发的转发。当所有源节点做出最佳路径决策时，执行结束。对于单前缀PEC，基于影响关系，任何不能影响源节点的设备不允许执行。该优化不适用于有跨PEC依赖的情况。

## Procedure
- 策略定义源节点集，只分析从这些节点出发的转发; 当所有源节点做出最佳路径决策时，认为执行完成; 对单前缀PEC，基于影响关系禁止不能影响源节点的设备执行

## Conditions
- 策略需定义源节点集
- 仅适用于无跨PEC依赖的PEC
- 单前缀PEC可更激进剪枝

## Transfer note
迁移建议：EADR在定位配置根因时，可先根据目标策略（如可达性）确定相关源节点，只分析影响这些节点的配置，避免全网络扫描。

## Limitations
- 不适用于跨PEC依赖场景
- 需要策略明确源节点定义

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
