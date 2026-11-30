---
skill_id: kb.mechanism.kc_c5f18e466f3c95ef9768
version: 1.0.0
kind: diagnostic
summary: [mechanism] 静默告警访问机制
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
  - monitoring
related_capabilities: []
references: []
---

# [mechanism] 静默告警访问机制

- Card ID: `kc_c5f18e466f3c95ef9768`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network monitoring`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
标准监控阈值会抑制部分告警，使其成为静默告警。XiHe的search_local_anomalies工具可扫描设备内部状态访问这些被抑制的事件，从而提供灰色故障的细粒度可见性。

## Mechanism
- Cause: 标准监控阈值抑制了部分告警记录
- Effect: 通过search_local_anomalies可访问静默告警，提供灰色故障可见性

## Conditions
- 设备内部状态可被扫描
- 存在被标准监控阈值抑制的告警

## Transfer note
迁移建议：在EADR中可考虑类似机制，通过访问被常规阈值抑制的告警来发现灰色故障，但需明确设备状态扫描的权限和范围。

## Limitations
- 未涉及具体配置项如何导致静默告警
- 未提供实际故障案例

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
