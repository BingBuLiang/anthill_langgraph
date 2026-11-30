---
skill_id: kb.method.kc_cc244e70cae2a3897521
version: 1.0.0
kind: diagnostic
summary: [method] 策略剪枝优化验证
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - verification
related_capabilities: []
references: []
---

# [method] 策略剪枝优化验证

- Card ID: `kc_cc244e70cae2a3897521`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network verification`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
Plankton在检查特定策略（如waypoint）时，通过策略剪枝只生成与策略相关的收敛数据平面，避免生成所有数据平面；关闭该优化会导致检查超时。

## Procedure
- 关闭策略剪枝时，需要生成每个收敛数据平面，导致超时; 启用策略剪枝时，只生成与策略相关的数据平面

## Conditions
- 检查特定策略（如waypoint）
- 存在多个收敛数据平面

## Transfer note
迁移建议：在EADR中，当需要验证特定策略时，可考虑只检查相关配置，避免全量分析。

## Limitations
- 未提供具体实现步骤，仅效果
- 未说明策略剪枝的适用边界

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
