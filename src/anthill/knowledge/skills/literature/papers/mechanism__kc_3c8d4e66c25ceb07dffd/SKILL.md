---
skill_id: kb.mechanism.kc_3c8d4e66c25ceb07dffd
version: 1.0.0
kind: diagnostic
summary: [mechanism] 输入token过多稀释注意力
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - llm
related_capabilities: []
references: []
---

# [mechanism] 输入token过多稀释注意力

- Card ID: `kc_3c8d4e66c25ceb07dffd`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `LLM故障定位`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
在LLM故障定位中，将所有设备的所有管道数据都纳入输入会显著膨胀token数量，稀释模型注意力，导致准确率下降。因此需要过滤或筛选输入数据。

## Mechanism
- Cause: 输入token数量过多
- Effect: 模型注意力被稀释，准确率下降

## Conditions
- 使用LLM处理大量监控数据时

## Transfer note
迁移建议：在配置诊断中，若一次性输入所有设备的全部配置回显，可能因token过多稀释注意力，应优先筛选相关设备或配置片段。

## Limitations
- 原文针对监控数据，未涉及配置回显；配置数据可能更结构化，但同样存在长度问题。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
