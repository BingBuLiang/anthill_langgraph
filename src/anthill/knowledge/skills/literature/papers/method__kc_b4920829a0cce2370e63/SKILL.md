---
skill_id: kb.method.kc_b4920829a0cce2370e63
version: 1.0.0
kind: diagnostic
summary: [method] 控制提示增长并澄清角色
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

# [method] 控制提示增长并澄清角色

- Card ID: `kc_b4920829a0cce2370e63`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
BiAn 作者建议精简提示中不重要的信息，并通过清晰角色和指令约束输出。论文分别讨论了长提示性能下降和指令遵循不稳定，未证明前者导致后者。

## Procedure
- 减少提示中的不重要信息; 在提示迭代时关注长度增长; 澄清角色及预期任务

## Conditions
- other 指待维护的提示与任务定义。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 这是作者的工程经验，未给出通用长度阈值或保证。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
