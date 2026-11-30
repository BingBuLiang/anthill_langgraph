---
skill_id: kb.case.kc_6841f14ebd1bbb58d0fc
version: 1.0.0
kind: diagnostic
summary: [case] 导入策略typo导致意外流量路径改变
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
  - bgp
related_capabilities: []
references: []
---

# [case] 导入策略typo导致意外流量路径改变

- Card ID: `kc_6841f14ebd1bbb58d0fc`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network (BGP导入策略)`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
在第二次迭代中，工程师调整A2和B区域的本地优先级后，T1流量正确移动，但T2流量路径意外改变。调查发现根因是B2路由器的导入策略（import policy）存在typo。

## Case
- Observations: T1流量从B2移动到A2; T2流量路径改变
- Investigation: 调试发现根因是B2导入策略typo
- Reported root cause: B2路由器的import policy存在typo

## Conditions
- 变更涉及多个区域
- 存在配置typo

## Transfer note
迁移建议：在EADR中，当变更导致意外流量变化时，应检查相关路由器的导入/导出策略配置，注意typo等低级错误。

## Limitations
- 未提供具体typo内容

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
