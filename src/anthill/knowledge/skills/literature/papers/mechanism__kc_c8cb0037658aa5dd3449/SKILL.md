---
skill_id: kb.mechanism.kc_c8cb0037658aa5dd3449
version: 1.0.0
kind: diagnostic
summary: [mechanism] 差分数据平面分析将配置偏差转化为行为症状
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

# [mechanism] 差分数据平面分析将配置偏差转化为行为症状

- Card ID: `kc_c8cb0037658aa5dd3449`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model

## Statement
通过比较故障网络与golden参考状态的转发行为，将配置错误转化为具体行为差异（如“A无法到达B”），作为症状化问题描述。违反规格的集合构成症状，指示网络行为问题。

## Mechanism
- Cause: 配置错误导致数据平面偏离预期行为
- Effect: 违反规格，产生行为差异症状（如不可达）

## Conditions
- 需要golden参考状态和故障状态
- 使用Batfish模拟数据平面

## Transfer note
迁移建议：EADR可借鉴差分数据平面分析，将配置差异映射为可验证的行为症状，但需要golden参考配置或规格。

## Limitations
- 需要golden参考状态，实际运维中可能缺失
- 未提供具体配置错误细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
