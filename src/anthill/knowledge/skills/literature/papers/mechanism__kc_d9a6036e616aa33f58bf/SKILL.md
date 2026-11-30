---
skill_id: kb.mechanism.kc_d9a6036e616aa33f58bf
version: 1.0.0
kind: diagnostic
summary: [mechanism] 链路成本配置错误导致流量反弹
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
  - igp
related_capabilities: []
references: []
---

# [mechanism] 链路成本配置错误导致流量反弹

- Card ID: `kc_d9a6036e616aa33f58bf`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network (链路成本/IGP)`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
由于旧配置bug使A3-B3-D1链路成本低于A3-D1，T1流量从B2反弹到B3，即使已修复typo。链路成本影响路径选择，导致流量未按预期走最短路径。

## Mechanism
- Cause: 旧配置bug使A3-B3-D1链路成本低于A3-D1
- Effect: T1流量反弹到B3，未走A3-D1
- Configuration objects: 链路成本配置

## Conditions
- 链路成本配置影响路径选择
- 存在旧配置bug

## Transfer note
迁移建议：在EADR中，当流量路径异常时，应检查链路成本配置，特别是历史遗留配置。

## Limitations
- 未提供具体配置值

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
