---
skill_id: kb.method.kc_fef420796f5d7673fb8f
version: 1.0.0
kind: diagnostic
summary: [method] 符号配置变量分离配置与控制逻辑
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

# [method] 符号配置变量分离配置与控制逻辑

- Card ID: `kc_fef420796f5d7673fb8f`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
CEL将配置表达式替换为符号配置变量，并添加等式约束将变量与当前配置值绑定，从而将配置与控制逻辑分离，使后续MCS只包含配置约束。

## Procedure
- 识别路由导入/导出、路由选择、包转发约束中仅基于配置的表达式; 将这些表达式替换为符号配置变量; 为每个配置变量添加等式约束，使其等于当前配置中的具体值

## Conditions
- 配置基于Cisco IOS
- 使用OSPF/BGP等路由协议

## Transfer note
迁移建议：在EADR中可将设备配置中的关键参数（如ACL、路由成本、宣告前缀）建模为符号变量，与转发需求约束分离，便于定位配置根因。

## Limitations
- 未提供具体配置语法细节
- 需要已知拓扑和转发需求

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
