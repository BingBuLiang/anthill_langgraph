---
skill_id: kb.case.kc_0e8b95633ce55688697a
version: 1.0.0
kind: diagnostic
summary: [case] ACL未放行dept3流量导致外部无法访问
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
  - acl
related_capabilities: []
references: []
---

# [case] ACL未放行dept3流量导致外部无法访问

- Card ID: `kc_0e8b95633ce55688697a`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network/ACL`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
示例网络中，edge上的edgeFilter ACL不允许目的为dept3的流量发送到core1，导致外部主机无法访问dept3，违反FR1。这是作者构造的合成示例，用于说明配置检查器无法检测此类ACL错误。

## Case
- Observations: 外部主机无法访问dept3; edgeFilter ACL不允许目的为dept3的流量到core1
- Investigation: 检查edge上的ACL规则; 对比转发需求FR1
- Reported root cause: edgeFilter ACL缺少允许dept3流量的规则

## Conditions
- ACL应用于入站或出站方向
- ACL规则未包含允许特定目的地址的条目

## Transfer note
迁移建议：EADR在定位ACL相关配置错误时，可对比ACL规则与转发需求，检查是否存在未放行的目的地址；但需注意ACL应用方向及隐式拒绝规则。

## Limitations
- 该示例为合成示例，非真实事故
- 未提供ACL具体规则语法

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
