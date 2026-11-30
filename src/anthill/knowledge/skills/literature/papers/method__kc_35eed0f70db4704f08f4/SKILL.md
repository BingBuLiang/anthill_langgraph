---
skill_id: kb.method.kc_35eed0f70db4704f08f4
version: 1.0.0
kind: diagnostic
summary: [method] 拓扑关系辅助怀疑设备排序
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
related_capabilities: []
references: []
---

# [method] 拓扑关系辅助怀疑设备排序

- Card ID: `kc_35eed0f70db4704f08f4`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs

## Statement
BiAn 用设备间异常传播关系辅助定位：论文举例，若父节点 A 与子节点 B、C 都异常，A 是较可疑的源头。这是推断线索，不是已证明的配置因果规律。

## Procedure
- 结合设备异常与拓扑关系分析传播可能性; 将父子节点共同异常作为源头候选排序线索

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 父子关系和异常共现不能证明 A 是真实根因。
- 原系统需要异常监控信息，配置本身不能替代这些观察。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
