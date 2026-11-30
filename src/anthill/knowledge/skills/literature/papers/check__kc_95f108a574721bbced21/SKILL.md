---
skill_id: kb.check.kc_95f108a574721bbced21
version: 1.0.0
kind: diagnostic
summary: [check] 预期路径变化及允许的副作用是否符合变更规格？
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

# [check] 预期路径变化及允许的副作用是否符合变更规格？

- Card ID: `kc_95f108a574721bbced21`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent, two_snapshots

## Statement
Rela 案例分别检查预期端到端变化、不应变化的部分和显式允许的 sideEffects。目标流量前后路径仍相同，可能构成预期迁移失败的反例；确认良性副作用后应更新规格再检查。

## Check
- Question: 预期路径变化及允许的副作用是否符合变更规格？
- Procedure: 准备变更前后行为及显式规格; 检查预期路径变化和不应变化部分的反例; 人工确认可接受副作用并显式纳入规格; 对更新后的规格重新验证
- Distinguishes: 预期变化未实现; 不允许的附带变化; 已显式允许的副作用
- Outcomes: {"supports": "与显式目标冲突的路径反例支持存在变更违例"}

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 需要可信意图和前后状态；单份配置不足。
- 反例不自动给出唯一根因。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
