---
skill_id: kb.mechanism.kc_a724b33ca17b604e4dec
version: 1.0.0
kind: diagnostic
summary: [mechanism] 路由邻接跨流量类影响机制
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
related_capabilities: []
references: []
---

# [mechanism] 路由邻接跨流量类影响机制

- Card ID: `kc_a724b33ca17b604e4dec`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
OSPF/BGP路由邻接默认适用于所有流量类（所有源-目的子网对），因此添加或删除一个邻接会同时影响多个流量类的转发路径，修复一个策略可能违反其他策略。

## Mechanism
- Cause: 路由邻接默认应用于所有流量类
- Effect: 添加邻接影响所有流量类，可能违反其他策略
- Configuration objects: routing adjacency

## Conditions
- OSPF或BGP路由邻接
- 传统分布式控制平面

## Transfer note
迁移建议：EADR诊断时，若发现某流量类路径变化，需检查共享路由邻接是否被修改，避免只关注单一流量类。

## Limitations
- 未涉及具体配置语法，仅机制层面

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
