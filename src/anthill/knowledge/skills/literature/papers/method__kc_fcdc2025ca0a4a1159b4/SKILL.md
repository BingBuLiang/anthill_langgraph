---
skill_id: kb.method.kc_fcdc2025ca0a4a1159b4
version: 1.0.0
kind: diagnostic
summary: [method] 逻辑计划生成与厂商配置渲染
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - configuration
  - generation
related_capabilities: []
references: []
---

# [method] 逻辑计划生成与厂商配置渲染

- Card ID: `kc_fcdc2025ca0a4a1159b4`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network configuration generation`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
从物理拓扑扩展逻辑分组，定义控制平面层次：划分AS、分配OSPF/IS-IS区域、定义iBGP全互联和路由反射簇，再分配子网和IP地址，根据特性依赖生成BGP通告等资源。最后用上下文无关文法模板渲染为厂商特定配置，保证语法正确性，语义约束单独处理。

## Procedure
- 扩展物理拓扑为逻辑分组，定义控制平面层次; 将拓扑划分为AS，分配OSPF/IS-IS区域; 定义iBGP全互联和路由反射簇; 分配子网和IP地址; 根据特性依赖生成额外资源（如BGP通告）; 用上下文无关文法模板渲染配置

## Conditions
- 需要物理拓扑
- 需要选择IGP和特性

## Transfer note
迁移建议：EADR在分析配置时，可参考逻辑分组思想，将物理拓扑与控制平面层次关联，帮助定位配置根因涉及的AS、区域或BGP关系。

## Limitations
- 面向配置生成而非诊断
- 未涉及真实网络中的动态状态

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
