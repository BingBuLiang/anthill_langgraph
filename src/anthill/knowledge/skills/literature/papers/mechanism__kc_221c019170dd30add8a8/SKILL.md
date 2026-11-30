---
skill_id: kb.mechanism.kc_221c019170dd30add8a8
version: 1.0.0
kind: diagnostic
summary: [mechanism] iBGP缺少next-hop-self导致下一跳不可达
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

# [mechanism] iBGP缺少next-hop-self导致下一跳不可达

- Card ID: `kc_221c019170dd30add8a8`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network/BGP`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
edge的iBGP配置缺少让路由器在转发给iBGP对等体时将自己设为下一跳的选项，导致edge转发给core1的路由中下一跳为provider，而core1无法直接到达该下一跳，从而违反转发需求FR1。

## Mechanism
- Cause: edge的iBGP配置缺少next-hop-self选项，导致转发给iBGP对等体的路由保留provider作为下一跳
- Effect: core1无法直接到达下一跳provider，导致FR1（所有部门可访问互联网）被违反
- Configuration objects: iBGP配置, next-hop-self选项

## Conditions
- iBGP对等体之间转发路由时，默认不修改下一跳
- 下一跳必须对接收方直接可达

## Transfer note
迁移建议：在EADR中，若发现BGP路由下一跳不可达，可检查iBGP对等体配置是否缺少next-hop-self等类似选项，但需结合具体设备厂商语法。

## Limitations
- 原文未给出具体配置命令语法
- 仅针对该示例网络，未覆盖其他BGP场景

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
