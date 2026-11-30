---
skill_id: kb.case.kc_424a491e0c3e848e374b
version: 1.0.0
kind: diagnostic
summary: [case] 利用变更反例区分目标变化与可接受副作用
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

# [case] 利用变更反例区分目标变化与可接受副作用

- Card ID: `kc_424a491e0c3e848e374b`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent, two_snapshots

## Statement
Rela 的迭代案例中，第一次验证揭示预期流量未移动，同时出现可接受的其他变化；工程师把这些变化加入 sideEffects 规格。下一次验证仍报告目标变化错误和附带损害，并抑制已允许的副作用。

## Case
- Observations: 目标流量未按预期改变路径; 存在可接受副作用及后来发现的附带损害
- Investigation: 检查变更规格的反例; 将确认可接受的变化显式纳入规格; 对下一版本重新验证

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 需要变更前后行为及显式变更意图。
- 本卡未给出造成问题的具体配置行。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
