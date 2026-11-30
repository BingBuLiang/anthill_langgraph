---
skill_id: kb.method.kc_732a9fe08e40b966cbb1
version: 1.0.0
kind: diagnostic
summary: [method] 文档知识匹配区分相似根因
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - database
  - diagnosis
related_capabilities: []
references: []
---

# [method] 文档知识匹配区分相似根因

- Card ID: `kc_732a9fe08e40b966cbb1`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database diagnosis`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
D-Bot在提示中注入相关文档知识，帮助LLM区分表面相似但实际不同的根因，如“many inserts”与“large data insert”需依据插入次数和表大小等细节区分。缺少知识匹配时，冗余根因数量增至2.05倍，诊断准确率下降19.2%–64.1%。

## Procedure
- 从文档中提取相关知识并匹配到提示中; LLM专家依据知识区分相似根因; 对比无知识匹配时的冗余根因数量

## Conditions
- LLM专家依赖角色、任务、步骤等设置调用工具
- 需要外部知识匹配补充预训练知识

## Transfer note
迁移建议：网络配置诊断中，可注入配置手册或历史案例知识，区分如“接口双工不匹配”与“速率协商失败”等相似根因，需依赖具体参数（如协商模式、速率值）而非仅凭现象。

## Limitations
- 原文为数据库场景，未涉及网络配置
- 所需文档知识在EADR中需从配置手册或知识库获取，本片段未提供具体格式

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
