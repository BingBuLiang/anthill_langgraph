---
skill_id: kb.method.kc_fe451d41efe4a39d3fbe
version: 1.0.0
kind: diagnostic
summary: [method] 抽象优先、策展其次的告警知识库构建
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
related_capabilities: []
references: []
---

# [method] 抽象优先、策展其次的告警知识库构建

- Card ID: `kc_fe451d41efe4a39d3fbe`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, other

## Statement
将开放式的告警签名空间抽象为有限的19种异常类型，使维护的关系对从8256个降至171个（约2%），关系数量随不同实体数二次增长，抽象后保持知识可管理。

## Procedure
- 将告警签名抽象为有限异常类型; 基于抽象类型策展关系对

## Conditions
- 依赖图变化快于事故语料增长的密集运维领域

## Transfer note
迁移建议：EADR可对配置对象和告警类型做抽象分层，减少配置-告警关系维护成本，但需验证抽象粒度对配置根因定位的影响。

## Limitations
- 未涉及配置对象的具体抽象方法
- 未给出异常类型定义

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
