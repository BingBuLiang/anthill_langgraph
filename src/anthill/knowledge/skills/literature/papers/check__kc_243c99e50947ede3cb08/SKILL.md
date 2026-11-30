---
skill_id: kb.check.kc_243c99e50947ede3cb08
version: 1.0.0
kind: diagnostic
summary: [check] 候选修复恢复了哪些原先违反的规格？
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

# [check] 候选修复恢复了哪些原先违反的规格？

- Card ID: `kc_243c99e50947ede3cb08`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, other

## Statement
Cornetto 从正常配置 Cgold 提取目标规格 Φ，并识别故障状态违反的集合 V。对 Cfix 提取行为后，恢复集合为 V 中被 Cfix 满足的规格。

## Check
- Question: 候选修复恢复了哪些原先违反的规格？
- Procedure: 用 Batfish 模拟配置的数据平面; 按前缀构建转发图并使用 Config2Spec 图算法提取规格; 从 Cgold 得到 Φ，并取得故障状态的违反集合 V; 检查 V 中哪些规格在 Cfix 下成立
- Distinguishes: 已恢复的原违反规格; 仍未恢复的原违反规格
- Outcomes: {"supports": "V 中被 Cfix 满足的规格属于已恢复集合", "refutes": "V 中未被 Cfix 满足的规格尚未恢复"}

## Conditions
- other 指正常配置 Cgold、故障状态及候选修复 Cfix；它们必须可用。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 没有可信正常基线时不能照搬该评估。
- 行为恢复不证明原配置根因唯一。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
