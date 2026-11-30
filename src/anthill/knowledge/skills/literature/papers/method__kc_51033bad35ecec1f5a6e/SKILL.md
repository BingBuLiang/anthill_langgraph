---
skill_id: kb.method.kc_51033bad35ecec1f5a6e
version: 1.0.0
kind: diagnostic
summary: [method] 多智能体协作与交叉审查
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - database
  - diagnosis
related_capabilities: []
references: []
---

# [method] 多智能体协作与交叉审查

- Card ID: `kc_51033bad35ecec1f5a6e`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database diagnosis`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
D-Bot平均使用两个以上专家（最多三个），各专家利用不同指标和领域知识探索根因，并通过交叉审查选择、精炼根因，提高诊断准确率。异步机制减少单专家树搜索迭代次数，提升效率。

## Procedure
- 选择多个专家（基于指标和领域知识）; 各专家独立探索根因; 交叉审查并精炼根因

## Conditions
- 多个专家具备不同领域知识
- 需要交叉审查机制

## Transfer note
迁移建议：网络配置诊断可模拟多专家视角（如路由、接口、安全策略），分别分析配置回显后交叉验证，减少单一视角遗漏。

## Limitations
- 原文为数据库指标，未涉及网络配置
- EADR中专家角色需映射到网络领域，本片段未提供映射

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
