---
skill_id: kb.mechanism.kc_f83e87a7defc0d3d7136
version: 1.0.0
kind: diagnostic
summary: [mechanism] RAG在物理网络中因语义相似≠物理可达而失败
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

# [mechanism] RAG在物理网络中因语义相似≠物理可达而失败

- Card ID: `kc_f83e87a7defc0d3d7136`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
在物理网络中，告警的语义相似性无法反映拓扑约束：两条文本几乎相同的告警可能拓扑上无关，导致RAG检索到看似合理但错误的先例，造成超过60%事故的检索失败。

## Mechanism
- Cause: 语义相似性不能代表物理可达性，拓扑约束未被捕获
- Effect: RAG检索到错误先例，超过60%事故检索失败

## Conditions
- 物理网络动态子拓扑
- 告警因果推断场景

## Transfer note
迁移建议：EADR在配置级根因中不应仅依赖文本相似性判断告警与配置的关联，需结合拓扑或配置对象关系进行约束。

## Limitations
- 论文未提供具体配置细节
- 未涉及配置回显

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
