---
skill_id: kb.check.kc_09887b9ae49a7875f32c
version: 1.0.0
kind: diagnostic
summary: [check] 反例生成：从FSA差集提取违规路径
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

# [check] 反例生成：从FSA差集提取违规路径

- Card ID: `kc_09887b9ae49a7875f32c`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network verification`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent, two_snapshots

## Statement
当Rela规范不满足时，决策过程生成反例列表，每项包含流等价类(FEC)、前后路径和失败原因。通过计算P1\P2和P2\P1提取缺失和意外的路径，再按起始位置聚合到流，并匹配子规范生成可读原因。

## Check
- Question: 网络变更是否满足Rela规范，若不满足违规路径和原因是什么
- Procedure: 构造等式两边的FSA表示; 用自动机等价算法检查等式或包含关系; 计算P1\P2和P2\P1提取缺失和意外路径; 按起始位置聚合违规路径到流等价类; 匹配子规范生成失败原因
- Distinguishes: 区分缺失路径与意外路径; 区分不同子规范导致的违规

## Conditions
- 规范被翻译为等式P1=P2
- 前后路径以FSA表示

## Transfer note
迁移建议：EADR可类似地基于配置前后快照生成差异反例，但需将配置差异映射到转发路径差异，并给出配置级原因。

## Limitations
- 原文基于转发路径而非配置回显
- 需要前后快照和形式规范

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
