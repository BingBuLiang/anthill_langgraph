---
skill_id: kb.method.kc_c37b2ced9b4c41aeb7ab
version: 1.0.0
kind: diagnostic
summary: [method] 用预训练QA模型从事故文档抽取根因与解决方案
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

# [method] 用预训练QA模型从事故文档抽取根因与解决方案

- Card ID: `kc_c37b2ced9b4c41aeb7ab`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud incident investigation / AIOps`
- Source: `ica` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
对非结构化PRB事故文档，用SQuAD微调的BERT/RoBERTa/SpanBERT等模型，以“What was the root cause of SYMPTOM?”等查询模板抽取根因和解决方案短句，多模型集成后词法去重。

## Procedure
- 从PRB主题提取症状（规则模块）; 构造查询模板如“What was the root cause of SYMPTOM?”; 用SQuAD微调的QA模型抽取答案短句; 多模型集成并词法去重

## Conditions
- 文档为自然语言事故调查记录
- 症状已从PRB主题提取

## Transfer note
迁移建议：可借鉴查询模板+抽取式QA思路，从网络配置变更记录或事故描述中抽取根因短语，但配置文本非自然语言，需适配。

## Limitations
- 原文针对自然语言事故文档，非网络配置
- 未涉及配置语义和命令级根因

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
