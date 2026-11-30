---
skill_id: kb.method.kc_c5b344dc9c239e48a6d1
version: 1.0.0
kind: diagnostic
summary: [method] 确保MCS只含配置约束的初始化方法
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

# [method] 确保MCS只含配置约束的初始化方法

- Card ID: `kc_c5b344dc9c239e48a6d1`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
计算MCS时，将MSS初始化为所有非配置约束（逻辑、需求、故障），再逐步添加配置约束，从而保证MCS仅包含配置相关约束，避免无意义的修正集。

## Procedure
- 初始化κ为所有逻辑、需求、故障相关约束的集合; 逐个或分块添加配置约束到κ; 若添加后不可满足则回退，最终得到MSS，其补集为MCS

## Conditions
- 约束系统不可满足
- 使用MARCO算法

## Transfer note
迁移建议：EADR在枚举配置根因时，可先固定非配置约束（如协议逻辑、需求），只对配置约束求最小修正集，减少无关候选。

## Limitations
- 需要形式化约束模型
- 未涉及具体配置语法

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
