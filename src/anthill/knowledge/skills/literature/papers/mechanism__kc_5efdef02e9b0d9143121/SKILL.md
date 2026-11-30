---
skill_id: kb.mechanism.kc_5efdef02e9b0d9143121
version: 1.0.0
kind: diagnostic
summary: [mechanism] 配置故障注入后语义有效但偏离意图行为
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
  - configuration
related_capabilities: []
references: []
---

# [mechanism] 配置故障注入后语义有效但偏离意图行为

- Card ID: `kc_5efdef02e9b0d9143121`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network configuration`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model

## Statement
故障函数修改逻辑计划后，渲染出的配置可能违反语义约束（如remote-as不匹配），也可能保持语义有效但偏离预期行为（如route-map动作从permit改为deny）。两种情况都通过数据平面分析验证，确保故障确实改变转发行为。

## Mechanism
- Cause: 故障函数修改逻辑计划，渲染后配置可能违反语义约束或仅偏离意图行为
- Effect: 配置变化小但可能大幅影响转发行为，通过数据平面分析验证
- Configuration objects: route-map, remote-as

## Conditions
- 故障注入基于逻辑计划
- 配置通过模板渲染

## Transfer note
迁移建议：EADR在定位配置根因时，应同时考虑语义约束违反和仅偏离意图的配置变化，后者可能不违反语法但影响转发行为，需通过数据平面验证确认。

## Limitations
- 故障为合成注入，非真实事故
- 未提供具体配置细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
