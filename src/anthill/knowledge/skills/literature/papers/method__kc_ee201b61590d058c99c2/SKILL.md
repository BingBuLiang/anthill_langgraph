---
skill_id: kb.method.kc_ee201b61590d058c99c2
version: 1.0.0
kind: diagnostic
summary: [method] 先生成动作集合再选择下一步
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - service
related_capabilities: []
references: []
---

# [method] 先生成动作集合再选择下一步

- Card ID: `kc_ee201b61590d058c99c2`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud_service`
- Source: `flow` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
Flow-of-Action 在选动作前先生成候选动作集合。作者在其数据子集实验后将集合大小默认设为 5；这不是停止条件，也不是网络诊断通用最优值。

## Procedure
- 根据当前观察生成若干合理候选动作; 从动作集合中选择下一步; 执行并更新观察

## Conditions
- other 指当前观察、可用工具和 SOP flow。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 动作集合规模需在目标任务上另外验证。
- 不保证更优近似比或搜索收敛。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
