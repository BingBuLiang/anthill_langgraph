---
skill_id: kb.method.kc_5c664ce665d49efe720e
version: 1.0.0
kind: diagnostic
summary: [method] 微调Sentence-BERT匹配诊断工具
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - database
related_capabilities: []
references: []
---

# [method] 微调Sentence-BERT匹配诊断工具

- Card ID: `kc_5c664ce665d49efe720e`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
数据库工具API名称与诊断上下文可能不直接相关，BM25和通用嵌入误差高。D-Bot微调Sentence-BERT，用标注的(上下文,工具)对训练，匹配时计算上下文与工具嵌入的余弦相似度，取top-k工具加入提示词。

## Procedure
- 构建类别-工具-API层次并编写工具利用规范; 用标注数据微调Sentence-BERT; 计算上下文与工具嵌入余弦相似度，取top-k

## Conditions
- 有标注的(诊断上下文,工具)训练数据
- 工具按类别-工具-API层次组织

## Transfer note
迁移建议：可对网络诊断工具（如配置查询、抓包命令）做类似匹配，但需先构建工具层次和标注数据。

## Limitations
- 原文针对数据库工具，网络工具需重新构建
- 需要标注数据

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
