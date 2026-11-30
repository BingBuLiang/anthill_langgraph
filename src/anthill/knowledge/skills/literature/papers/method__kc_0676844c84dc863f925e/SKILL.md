---
skill_id: kb.method.kc_0676844c84dc863f925e
version: 1.0.0
kind: diagnostic
summary: [method] Rank of Ranks 减少LLM随机性
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - general
  - llm
  - reasoning
related_capabilities: []
references: []
---

# [method] Rank of Ranks 减少LLM随机性

- Card ID: `kc_0676844c84dc863f925e`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `general LLM reasoning`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
为减少LLM输出随机性，运行集成推理N次，每次按失败分数对设备排名，计算每个设备在N次试验中的平均排名，选平均排名最高的设备为错误设备。N设为3，增加N收益递减。

## Procedure
- 运行集成推理N次; 每次按失败分数对设备排名; 计算每个设备在N次试验中的平均排名; 选平均排名最高的设备为错误设备

## Conditions
- 需要多次运行LLM推理

## Transfer note
迁移建议：EADR中若使用LLM进行配置根因排序，可借鉴此方法降低随机性，但需结合配置证据。

## Limitations
- 未涉及配置内容，仅LLM输出处理

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
