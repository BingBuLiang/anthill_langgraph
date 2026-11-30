---
skill_id: kb.method.kc_7590fdc58338bd047d60
version: 1.0.0
kind: diagnostic
summary: [method] 基于向量检索与因果图谱的根因预测
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - incident
  - investigation
  - aiops
related_capabilities: []
references: []
---

# [method] 基于向量检索与因果图谱的根因预测

- Card ID: `kc_7590fdc58338bd047d60`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud incident investigation / AIOps`
- Source: `ica` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
用RoBERTa将事故句子编码为向量，FAISS索引；查询时检索最相似事故，将检索相关度与因果图谱预测的根因分数相乘，得到根因分布。

## Procedure
- 用RoBERTa平均词向量表示句子和查询; FAISS索引句子向量; 检索top-K相似句子，max-pool得到文档分数; 用因果图谱预测根因，分数与检索分数相乘并归一化

## Conditions
- 已有因果知识图谱和向量索引
- 查询为自然语言症状描述

## Transfer note
迁移建议：可对网络配置回显文本做向量索引，检索相似故障案例，但配置回显是半结构化，需预处理。

## Limitations
- 原文针对自然语言事故文档，非配置回显
- 未涉及配置命令级验证动作

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
