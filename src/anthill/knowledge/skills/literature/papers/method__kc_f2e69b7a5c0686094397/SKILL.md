---
skill_id: kb.method.kc_f2e69b7a5c0686094397
version: 1.0.0
kind: diagnostic
summary: [method] 监控摘要—异常场景—联合设备评分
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

# [method] 监控摘要—异常场景—联合设备评分

- Card ID: `kc_f2e69b7a5c0686094397`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs, other

## Statement
BiAn 将 11 类监控工具的告警交给专门 agent 摘要，用 7 个场景 agent 分析设备异常，再综合报告及运维人员设定的严重性对嫌疑设备评分。异常本身不等于根因。

## Procedure
- 分别摘要各类监控告警; 按异常场景分析单个嫌疑设备; 结合场景严重性联合评分并选择最高分设备

## Conditions
- other 指场景与告警映射及运维人员设定的严重性。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 监控未告警的静默丢包可能在范围之外。
- 最高分设备不是配置级根因证明。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
