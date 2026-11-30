---
skill_id: kb.method.kc_6828b7aeffd95563d99c
version: 1.0.0
kind: diagnostic
summary: [method] 动作集机制缓解LLM规划困难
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

# [method] 动作集机制缓解LLM规划困难

- Card ID: `kc_6828b7aeffd95563d99c`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `microservices RCA`
- Source: `flow` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
Flow-of-Action提出thought-actionset-action-observation范式，先生成一组合理动作（动作集），每个动作附选择理由，再从中选择。动作集由ActionAgent生成，JudgeAgent补充（如找到根因则加入Speak），并基于流程规则确保完整性，如前一动作是generate_sop则加入generate_sop_code。

## Procedure
- 生成一组合理动作并附解释; 基于流程规则补充必要动作; 由MainAgent从动作集中选择最终动作

## Conditions
- 观察多样且多个动作可行
- 动作集包含ActionAgent生成和JudgeAgent补充的动作
- 基于流程规则补充遗漏动作

## Transfer note
迁移建议：网络配置诊断中，面对多种可能配置根因时，可先列出候选检查动作（如查看接口、路由、ACL）再选择，避免LLM直接跳转。

## Limitations
- 动作集机制依赖LLM生成质量
- 未提供网络配置场景下的动作定义

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
