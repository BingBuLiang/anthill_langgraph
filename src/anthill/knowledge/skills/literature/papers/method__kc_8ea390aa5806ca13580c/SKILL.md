---
skill_id: kb.method.kc_8ea390aa5806ca13580c
version: 1.0.0
kind: diagnostic
summary: [method] 从事故文档建立症状—根因—处置关系
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - service
related_capabilities: []
references: []
---

# [method] 从事故文档建立症状—根因—处置关系

- Card ID: `kc_8ea390aa5806ca13580c`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud_service`
- Source: `ica` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
ICA 为每份 PRB 文档中的症状、根因和处置构建节点，连接症状—根因及症状—处置。节点表示采用 GloVe 词向量平均，并以归一化词频加权。

## Procedure
- 从 PRB 文档提取症状、根因和处置; 分别连接症状—根因和症状—处置; 用归一化词频加权的 GloVe 平均向量表示节点描述

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 事故记录关系不自动等同于经验证的普适因果规律。
- 需要历史事故文档，当前论文库不能代替企业 PRB。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
