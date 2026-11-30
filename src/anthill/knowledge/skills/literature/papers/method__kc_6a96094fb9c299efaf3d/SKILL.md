---
skill_id: kb.method.kc_6a96094fb9c299efaf3d
version: 1.0.0
kind: diagnostic
summary: [method] 基于摘要树的诊断知识提取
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

# [method] 基于摘要树的诊断知识提取

- Card ID: `kc_6a96094fb9c299efaf3d`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
D-Bot将文档构建为摘要树，LLM解析每个文档块并与相似摘要比较，提取诊断经验；对疑似冗余知识采用混合保留策略，低冗余直接保留，高冗余人工审查后决定是否保留，以兼顾知识完整性与去重。

## Procedure
- 生成摘要树作为文本索引; LLM解析文档块并与相似摘要比较提取经验; 对检测到的知识按冗余度混合保留（低冗余保留，高冗余人工审查）

## Conditions
- 文档可划分为带摘要的块
- 有LLM可用的提取提示词

## Transfer note
迁移建议：可将网络配置手册、故障案例文档按此流程提取配置级诊断知识，但需人工审查冗余。

## Limitations
- 原文针对数据库文档，未涉及网络配置
- 需要文档摘要树构建

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
