---
skill_id: kb.method.kc_0be71e708496d14fc22e
version: 1.0.0
kind: diagnostic
summary: [method] 基于熵的早停机制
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

# [method] 基于熵的早停机制

- Card ID: `kc_0be71e708496d14fc22e`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `LLM故障定位`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
BiAn根据失败分数的熵决定是否进入第二阶段推理。熵阈值越高，更多案例提前停止，延迟降低但准确率下降；阈值0.75时，处理时间降至70%，准确率仅损失0.5%。

## Procedure
- 计算失败分数的熵; 若熵低于阈值则早停，否则进入第二阶段

## Conditions
- 需要权衡准确率和延迟的场景

## Transfer note
迁移建议：配置诊断中可根据候选根因的置信度熵决定是否继续深入分析，节省时间。

## Limitations
- 原文基于失败分数，配置诊断中需定义类似的置信度度量。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
