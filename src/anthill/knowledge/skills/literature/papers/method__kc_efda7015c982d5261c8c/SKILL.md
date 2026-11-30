---
skill_id: kb.method.kc_efda7015c982d5261c8c
version: 1.0.0
kind: diagnostic
summary: [method] 多智能体协作减少信息过载
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - microservices
  - rca
related_capabilities: []
references: []
---

# [method] 多智能体协作减少信息过载

- Card ID: `kc_efda7015c982d5261c8c`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `microservices RCA`
- Source: `flow` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, logs, metrics, traces

## Statement
Flow-of-Action设计多智能体系统，MainAgent主导，ObAgent从海量多模态数据中提取故障类型和关键信息，JudgeAgent判断是否已找到根因，ActionAgent提供可行动作集，CodeAgent生成SOP代码。分工减轻主智能体负担，使其仅需综合各智能体意见做判断。

## Procedure
- ObAgent从多模态数据中提取故障类型和关键信息; ActionAgent生成可行动作集; JudgeAgent判断根因是否已识别; MainAgent综合意见并决定是否继续或Speak

## Conditions
- 多模态数据量大
- 各智能体职责明确
- MainAgent拥有最终决策权

## Transfer note
迁移建议：网络配置诊断中，可用辅助智能体从配置回显中提取关键配置项（如接口状态、路由条目），并设判断智能体评估是否已定位根因。

## Limitations
- 论文针对微服务多模态数据，未涉及配置回显文本
- 智能体协作依赖LLM能力，配置场景需重新设计提示词

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
