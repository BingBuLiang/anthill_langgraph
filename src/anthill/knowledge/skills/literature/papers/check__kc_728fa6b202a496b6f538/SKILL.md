---
skill_id: kb.check.kc_728fa6b202a496b6f538
version: 1.0.0
kind: diagnostic
summary: [check] 候选修复是否破坏原先正常的规格？
applicability:
  protocols: []
topics:
  - check
  - verification
  - template
  - network
related_capabilities: []
references: []
---

# [check] 候选修复是否破坏原先正常的规格？

- Card ID: `kc_728fa6b202a496b6f538`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, other

## Statement
Cornetto 将 Φ 中原先不属于违反集合 V、但在 Cfix 下不成立的规格计为回归。只检查原故障是否恢复会漏掉这类新问题。

## Check
- Question: 候选修复是否破坏原先正常的规格？
- Procedure: 准备从 Cgold 得到的规格 Φ、原违反集合 V 及 Cfix 的行为; 逐项检查 Φ 去掉 V 后的规格是否仍成立; 记录在 Cfix 下失效的原正常规格
- Distinguishes: 修复引入回归; 对已建模原正常规格未发现回归
- Outcomes: {"supports": "存在原正常而在 Cfix 下失效的规格，支持发生回归", "refutes": "该回归集合为空时，仅对这些已建模规格未发现回归"}

## Conditions
- other 指可信 Cgold、故障状态和候选修复。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 覆盖范围限于已提取的规格，不能证明所有网络行为均安全。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
