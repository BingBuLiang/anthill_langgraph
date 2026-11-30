---
skill_id: kb.method.kc_0d17314be10983a667da
version: 1.0.0
kind: diagnostic
summary: [method] 按 MCS 大小排列候选配置集合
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

# [method] 按 MCS 大小排列候选配置集合

- Card ID: `kc_0d17314be10983a667da`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
CEL 汇总各违反转发需求对应的 MCS，再按集合大小升序排序。CELThree 是评估中选取三种最小集合大小的方案，并非只选三个 MCS。

## Procedure
- 汇总违反转发需求对应的 MCS; 按 MCS 大小由小到大排序; 评估候选选择策略时区分最小大小与三种最小大小

## Conditions
- 已获得各违反需求的 MCS。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 小集合优先是一种排序选择，不能保证覆盖唯一真实根因。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
