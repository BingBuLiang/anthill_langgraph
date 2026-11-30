---
skill_id: kb.mechanism.kc_f0b903afcbf08c0e0a5e
version: 1.0.0
kind: diagnostic
summary: [mechanism] 跨PEC依赖导致验证假阳性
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

# [mechanism] 跨PEC依赖导致验证假阳性

- Card ID: `kc_f0b903afcbf08c0e0a5e`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network verification`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model

## Statement
Plankton在检查存在跨PEC依赖（如iBGP）的网络时可能产生假阳性，因为它假设每个PEC的收敛状态可与其他依赖它的PEC的收敛状态任意共存，而实际通常只有单一收敛状态。

## Mechanism
- Cause: Plankton假设每个PEC的收敛状态可与其他依赖它的PEC的收敛状态任意共存
- Effect: 产生假阳性

## Conditions
- 存在跨PEC依赖（如iBGP）
- 每个递归PEC通常只有单一收敛状态

## Transfer note
迁移建议：在EADR中，当验证结果出现假阳性时，可考虑是否存在跨PEC依赖，并检查工具假设是否导致误报。

## Limitations
- 未提供具体配置细节，仅工具行为
- 未涉及如何消除假阳性的方法

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
