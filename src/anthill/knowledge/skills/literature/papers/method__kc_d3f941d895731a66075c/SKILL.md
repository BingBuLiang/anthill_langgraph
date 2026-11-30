---
skill_id: kb.method.kc_d3f941d895731a66075c
version: 1.0.0
kind: diagnostic
summary: [method] 状态评估：独立评分与投票比较
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - general
  - search
  - llm
  - reasoning
related_capabilities: []
references: []
---

# [method] 状态评估：独立评分与投票比较

- Card ID: `kc_d3f941d895731a66075c`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `general search / LLM reasoning`
- Source: `tot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
ToT用LM评估状态，两种策略：独立评估每个状态（value prompt生成标量或分类），或投票比较多个状态选出最有希望的。评估可基于少量前瞻模拟和常识，无需完美，近似即可。

## Procedure
- 独立评估：用value prompt对每个状态生成标量或分类; 投票评估：用vote prompt比较多个状态选出最有希望的

## Conditions
- 状态可被LM评估
- 当直接评估困难时用投票比较

## Transfer note
迁移建议：在配置诊断中，可用LM对候选根因假设进行独立评分或投票排序，再结合配置证据验证。

## Limitations
- 原文未提供网络配置评估的具体标准

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
