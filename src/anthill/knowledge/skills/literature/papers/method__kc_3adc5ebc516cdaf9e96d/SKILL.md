---
skill_id: kb.method.kc_3adc5ebc516cdaf9e96d
version: 1.0.0
kind: diagnostic
summary: [method] 按需注入的上下文管理避免提示词幻觉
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

# [method] 按需注入的上下文管理避免提示词幻觉

- Card ID: `kc_3adc5ebc516cdaf9e96d`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, other

## Statement
静态提示词前置所有运维规则会导致LLM臆造尚未到达的告警。采用just-in-time策略，仅在相关告警到达时注入对应规则，将每条规则与告警到达绑定，减少幻觉并提升大规模事故稳定性。

## Procedure
- 将规则与告警到达事件绑定; 仅在证据表明规则适用时注入上下文

## Conditions
- 知识型agent
- 大规模事故场景

## Transfer note
迁移建议：EADR在配置诊断中应避免一次性注入全部配置规则，可按告警或症状动态加载相关配置片段，减少无关上下文干扰。

## Limitations
- 未提供具体规则注入实现
- 未涉及配置回显内容

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
