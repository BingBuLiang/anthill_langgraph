---
skill_id: kb.mechanism.kc_9e4770b63c601a95c95f
version: 1.0.0
kind: diagnostic
summary: [mechanism] BGP本地优先级覆盖路径长度导致路径未改变
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
  - bgp
related_capabilities: []
references: []
---

# [mechanism] BGP本地优先级覆盖路径长度导致路径未改变

- Card ID: `kc_9e4770b63c601a95c95f`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network (BGP)`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
在BGP中，本地优先级（local preference）优先于路径长度。当区域B路由器对T1前缀配置高本地优先级时，即使A2添加了allow-list，A1仍偏好经B1的路径，导致流量路径未按预期改变。

## Mechanism
- Cause: 区域B路由器对T1前缀配置高本地优先级
- Effect: A1继续偏好经B1的路径，T1流量路径未改变
- Configuration objects: BGP local preference配置, allow-list

## Conditions
- BGP路由选择中本地优先级高于路径长度
- 不同区域路由器配置不一致

## Transfer note
迁移建议：在EADR中，当配置变更未生效时，应检查BGP本地优先级等路由策略，而不只检查路径长度。

## Limitations
- 未提供具体配置命令，仅描述机制

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
