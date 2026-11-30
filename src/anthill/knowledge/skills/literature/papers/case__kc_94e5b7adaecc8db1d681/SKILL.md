---
skill_id: kb.case.kc_94e5b7adaecc8db1d681
version: 1.0.0
kind: diagnostic
summary: [case] 管理VLAN缺失ACL导致违规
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

# [case] 管理VLAN缺失ACL导致违规

- Card ID: `kc_94e5b7adaecc8db1d681`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
UnivA要求仅允许可信源访问设备管理VLAN，但两个管理VLAN未应用ACL，导致违规。CEL计算约十几个MCS，定位到缺失ACL。

## Case
- Observations: 两个设备管理VLAN的转发需求被违反
- Investigation: CEL报告违规; 计算约十几个MCS，包含VLAN接口状态或缺失ACL的约束
- Reported root cause: 管理VLAN上缺少ACL

## Conditions
- 大学网络
- 使用OSPF
- 管理VLAN有访问控制需求

## Transfer note
迁移建议：EADR在检查ACL应用时，可结合转发需求判断缺失ACL的接口，而不依赖一致性检查。

## Limitations
- 未给出具体ACL规则内容
- 未提供验证步骤

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
