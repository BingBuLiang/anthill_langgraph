---
skill_id: kb.method.kc_f720d16f341a099b5ab2
version: 1.0.0
kind: diagnostic
summary: [method] 多代异常因果模式支持缺失中间环节推理
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - network
related_capabilities: []
references: []
---

# [method] 多代异常因果模式支持缺失中间环节推理

- Card ID: `kc_f720d16f341a099b5ab2`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, other

## Statement
生产环境中中间异常常因告警阈值或遥测延迟不可观测，XiHe将直接因果关系编译为多代因果模式，支持跨缺失链接的传递推理，例如Card Offline与BGP Flapping之间。26条直接因果关系，传播链最多3代，容忍最多2个缺失中间异常。

## Procedure
- 编译直接因果关系到多代模式; 支持传递推理跨缺失链接

## Conditions
- 中间异常不可观测
- 需要专家标注直接因果

## Transfer note
迁移建议：EADR可构建配置项之间的因果依赖图，在缺少中间状态回显时通过传递推理定位根因，但需验证配置语义。

## Limitations
- 因果模式基于告警类型而非配置对象
- 未提供具体配置依赖示例

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
