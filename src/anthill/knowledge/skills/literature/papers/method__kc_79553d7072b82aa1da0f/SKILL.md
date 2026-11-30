---
skill_id: kb.method.kc_79553d7072b82aa1da0f
version: 1.0.0
kind: diagnostic
summary: [method] 因果知识图谱增强检索式RCA
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - service
  - incident
  - rca
related_capabilities: []
references: []
---

# [method] 因果知识图谱增强检索式RCA

- Card ID: `kc_79553d7072b82aa1da0f`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud service incident RCA`
- Source: `ica` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
在检索式RCA中，将Incident Search与Causal Knowledge Graph结合，通过显式聚类图对相关或相似事故施加结构，并集体学习，显著优于仅用搜索。即使仅用1%噪声边训练，根因预测Max BLEU提升15%，分辨率提升11%。

## Procedure
- 从PRB文档提取症状、根因、解决措施并聚类; 构建症状-根因、症状-解决措施的因果知识图谱; 对目标症状执行Incident Search，再在图谱上推理细化预测

## Conditions
- 基于PRB文档提取的症状、根因、解决措施
- 使用无监督和预训练NLP模型

## Transfer note
迁移建议：EADR可借鉴因果知识图谱思想，将历史配置故障的症状与根因关联成图，辅助新故障的根因定位，但需适配网络配置领域。

## Limitations
- 方法针对PRB文本数据，未涉及配置回显
- 图谱构建依赖历史事故记录，对未见故障效果有限

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
