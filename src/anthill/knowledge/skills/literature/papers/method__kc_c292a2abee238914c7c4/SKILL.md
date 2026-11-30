---
skill_id: kb.method.kc_c292a2abee238914c7c4
version: 1.0.0
kind: diagnostic
summary: [method] 区分配置行修改量与受影响流量类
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

# [method] 区分配置行修改量与受影响流量类

- Card ID: `kc_c292a2abee238914c7c4`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
CPR 的最小化目标避免改变额外 ETG。论文示例中，禁用 Y-Z 邻接影响两个流量类，而添加 ACL 只影响一个；两种修复改动的配置行数相同且均满足策略。

## Procedure
- 比较候选修复是否满足策略; 区分配置行改动数量与 ETG/流量类受影响范围

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 论文指出这种最小化可能比策略合规所需更严格。
- 示例不证明真实根因唯一。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
