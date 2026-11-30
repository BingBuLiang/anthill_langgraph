---
skill_id: kb.case.kc_04adf7e6bfc371ef4e42
version: 1.0.0
kind: diagnostic
summary: [case] 跨范围光纤故障解释 BGP 告警
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
related_capabilities: []
references: []
---

# [case] 跨范围光纤故障解释 BGP 告警

- Card ID: `kc_04adf7e6bfc371ef4e42`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs, other

## Statement
XiHe 的案例 4 中，光纤切断造成级联 BGP 会话丢失。光纤 Xilet 分享异常后，A1 的 Xilet 根据 OKB 的光纤故障—链路中断—BGP 丢失关系重新连接其局部异常。

## Case
- Observations: 光纤链路故障; A1 上出现 BGP 会话丢失
- Investigation: 设备 Xilet 形成 BGP 异常; 光纤 Xilet 验证并广播光纤异常; 按 OKB 关系把 BGP 异常挂到光纤故障下
- Reported root cause: 光纤链路切断

## Conditions
- other 指 OKB 异常传播关系及跨 Xilet 信息。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 依赖异常告警和 OKB；配置本身无法确认光纤物理损坏。
- 硬件故障案例不能变成 BGP 配置错误规则。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
