---
skill_id: kb.method.kc_79f37edce31d0098e584
version: 1.0.0
kind: diagnostic
summary: [method] 从 ETG 修改映射到配置位置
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

# [method] 从 ETG 修改映射到配置位置

- Card ID: `kc_79f37edce31d0098e584`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, other

## Statement
CPR 对比原 HARC 与修复 HARC，利用父子 ETG 所包含控制平面构件的差异判断修改类型，再按流量类/目的地、路由进程及接口找到 stanza 和配置行。

## Procedure
- 对比原始与修复 HARC 的边修改; 比较子 ETG 与父 ETG 是否同时修改以确定控制平面构件; 按流量类或目的地、相关进程和接口定位 stanza; 遍历子 stanza 定位修改、删除或插入位置

## Conditions
- other 指修复后的 HARC；模型需保留 ETG 与配置对象的对应关系。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 定位到一个可修复位置不证明这就是历史事故中的唯一错误来源。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
