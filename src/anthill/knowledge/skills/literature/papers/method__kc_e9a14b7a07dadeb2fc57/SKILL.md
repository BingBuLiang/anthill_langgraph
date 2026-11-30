---
skill_id: kb.method.kc_e9a14b7a07dadeb2fc57
version: 1.0.0
kind: diagnostic
summary: [method] 基于异常指标的BM25知识检索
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

# [method] 基于异常指标的BM25知识检索

- Card ID: `kc_e9a14b7a07dadeb2fc57`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: metrics

## Statement
D-Bot用BM25算法按“metrics”属性对知识块排序，以异常指标集合为查询，匹配相关诊断知识。即使指标名称或含义不完全相同也能匹配，便于跨监控工具或系统复用知识。

## Procedure
- 将知识块按metrics属性建立索引; 用BM25计算异常指标集合与知识块的得分; 按得分排序选取最相关知识块

## Conditions
- 知识块带有metrics属性
- 有异常检测得到的异常指标集合

## Transfer note
迁移建议：可将网络设备配置项或告警指标作为查询，用BM25检索配置知识库，但需先为知识块标注相关指标。

## Limitations
- 原文针对数据库指标，网络指标需重新标注
- 未涉及配置回显

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
