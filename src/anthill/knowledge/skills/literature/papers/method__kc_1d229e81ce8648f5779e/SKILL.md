---
skill_id: kb.method.kc_1d229e81ce8648f5779e
version: 1.0.0
kind: diagnostic
summary: [method] 使用配置故障函数构造评测任务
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

# [method] 使用配置故障函数构造评测任务

- Card ID: `kc_1d229e81ce8648f5779e`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
Cornetto 的故障库包含 27 个面向协议功能的故障函数；配置影响从修改一个接口子网掩码到移除路由反射器功能等组织性修改。

## Procedure
- 选择面向协议功能的故障函数; 在配置上施加相应扰动构造评测场景

## Conditions
- other 指故障函数库。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 这是评测构造方法，不是现实故障分布或诊断正确性的证据。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
