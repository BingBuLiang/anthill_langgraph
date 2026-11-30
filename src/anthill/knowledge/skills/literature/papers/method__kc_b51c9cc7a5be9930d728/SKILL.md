---
skill_id: kb.method.kc_b51c9cc7a5be9930d728
version: 1.0.0
kind: diagnostic
summary: [method] 语义最小化工具集降低无效率
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - rca
  - apache
  - flink
related_capabilities: []
references: []
---

# [method] 语义最小化工具集降低无效率

- Card ID: `kc_b51c9cc7a5be9930d728`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud RCA (Apache Flink)`
- Source: `rcagent` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
RCAgent为本地LLM提供语义最小化的工具集，避免使用复杂SQL查询工具。实验显示替换为SQL工具后通过率下降33.54%，无效率高达70.95%，说明工具设计需匹配模型能力。

## Procedure
- 设计语义最小化的信息获取工具; 避免使用复杂查询语言（如SQL）

## Conditions
- 使用本地部署的LLM
- 工具集需保持语义简洁

## Transfer note
迁移建议：EADR若使用本地LLM，应提供简单直接的配置读取/查询工具，避免让模型生成复杂查询语句，可降低无效动作和幻觉。

## Limitations
- 原文未给出工具集的具体定义
- 未说明哪些工具属于语义最小化
- 未涉及网络配置查询场景

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
