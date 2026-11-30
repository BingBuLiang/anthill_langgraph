---
skill_id: kb.method.kc_c842c5d09953a5fe4dd1
version: 1.0.0
kind: diagnostic
summary: [method] 按章节切分并建立摘要索引树
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - database
related_capabilities: []
references: []
---

# [method] 按章节切分并建立摘要索引树

- Card ID: `kc_c842c5d09953a5fe4dd1`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
D-Bot 按章节结构和内容拆分文档，对过长块递归细分，再按章节关系构建树；根为文档标题，节点保存章节内容及 LLM 摘要。摘要作为查找细节的索引。

## Procedure
- 按章节结构和内容切分文档; 对超出模型输入容量的块递归细分; 按章节/子章节关系建立树; 每个节点保留内容并生成摘要索引

## Conditions
- other 指具有可识别章节结构的诊断文档。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 摘要不替代原文证据，也不自动解决跨章节引用完整性。
- 论文中的 deterministic 不能理解为抽取事实必然正确。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
