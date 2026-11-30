---
skill_id: kb.method.kc_7851e0f85363c96b0784
version: 1.0.0
kind: diagnostic
summary: [method] Rank of Ranks减少随机性
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - llm
related_capabilities: []
references: []
---

# [method] Rank of Ranks减少随机性

- Card ID: `kc_7851e0f85363c96b0784`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `LLM故障定位`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
通过多次运行LLM评分并计算平均排名来确定错误设备，可减少单次输出的随机性，降低准确率方差，但平均准确率提升不明显。3次运行与5次差异不大。

## Procedure
- 多次运行评分; 计算平均排名; 根据平均排名确定错误设备

## Conditions
- LLM输出存在随机性时

## Transfer note
迁移建议：配置根因定位中，可多次运行LLM分析并取平均排名，提高结果稳定性。

## Limitations
- 原文针对故障定位，配置诊断中可类似应用。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
