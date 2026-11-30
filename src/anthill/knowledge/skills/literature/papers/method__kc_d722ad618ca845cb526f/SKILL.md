---
skill_id: kb.method.kc_d722ad618ca845cb526f
version: 1.0.0
kind: diagnostic
summary: [method] OBSK快照机制保留完整环境观察
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - rca
  - apache
  - flink
related_capabilities: []
references: []
---

# [method] OBSK快照机制保留完整环境观察

- Card ID: `kc_d722ad618ca845cb526f`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud RCA (Apache Flink)`
- Source: `rcagent` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
RCAgent通过OBSK机制向控制器提供环境快照，避免仅使用截断数据，从而保留大部分环境观察信息。消融实验显示移除快照后根因预测指标下降，说明快照对分析有显著贡献。

## Procedure
- 通过OBSK机制获取环境快照; 将快照作为观察头提供给控制器

## Conditions
- 控制器需要基于环境观察进行决策
- 数据量可能超出模型长度限制

## Transfer note
迁移建议：在EADR中可考虑为LLM提供配置快照（如两个时间点的配置差异）而非仅截断文本，以保留完整环境信息，但需验证快照格式对本地模型的适配性。

## Limitations
- 原文未给出OBSK的具体实现细节
- 快照内容未明确是配置还是日志
- 未涉及网络配置场景

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
