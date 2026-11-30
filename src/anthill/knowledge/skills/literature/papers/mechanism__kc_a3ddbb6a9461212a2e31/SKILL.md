---
skill_id: kb.mechanism.kc_a3ddbb6a9461212a2e31
version: 1.0.0
kind: diagnostic
summary: [mechanism] Rela规范语义：变换后网络应等于预期结果
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - network
  - verification
related_capabilities: []
references: []
---

# [mechanism] Rela规范语义：变换后网络应等于预期结果

- Card ID: `kc_a3ddbb6a9461212a2e31`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network verification`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent, two_snapshots

## Statement
Rela将变更规范解释为：若R是预期的网络变换，则对变更前网络应用R得到的结果应等于变更后网络。规范满足性定义为前后快照M、N满足S当且仅当布尔条件为真。

## Mechanism
- Cause: 变更规范要求应用变换R到变更前网络得到的结果等于变更后网络
- Effect: 若等式不成立则变更不符合规范，产生反例

## Conditions
- 规范以关系R描述预期变换
- 存在变更前和变更后网络快照

## Transfer note
迁移建议：EADR可将配置变更前后状态建模为快照，用关系规范表达预期转发行为变化，但需先获取配置回显生成路径快照。

## Limitations
- 原文基于转发路径快照而非配置回显
- 未涉及具体配置对象

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
