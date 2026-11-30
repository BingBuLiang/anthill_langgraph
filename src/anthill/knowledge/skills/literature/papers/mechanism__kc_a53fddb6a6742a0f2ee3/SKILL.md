---
skill_id: kb.mechanism.kc_a53fddb6a6742a0f2ee3
version: 1.0.0
kind: diagnostic
summary: [mechanism] 告警到达顺序可能与异常因果顺序不同
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
related_capabilities: []
references: []
---

# [mechanism] 告警到达顺序可能与异常因果顺序不同

- Card ID: `kc_a53fddb6a6742a0f2ee3`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
XiHe 指出，由于遥测阈值不同，结果异常的告警可能比原因异常的告警先到达；实际原因先于结果不意味着告警也按同样顺序到达。

## Mechanism
- Cause: 不同异常采用不同遥测阈值
- Effect: 结果告警可能先于原因告警到达

## Conditions
- other 指带到达时间的告警及阈值/时序语义。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 不能仅用告警时间顺序推断因果关系。
- 本卡没有给出网络配置级检查方法。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
