---
skill_id: kb.method.kc_cfedfbcd79b5122f1c05
version: 1.0.0
kind: diagnostic
summary: [method] LLM专家代理分担复杂数据分析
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

# [method] LLM专家代理分担复杂数据分析

- Card ID: `kc_cfedfbcd79b5122f1c05`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud RCA (Apache Flink)`
- Source: `rcagent` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
RCAgent引入LLM专家代理作为分析工具，让控制器不必直接分析复杂数据，从而显著提升根因预测性能。消融实验显示移除专家代理后性能大幅下降，仅略优于ReAct。

## Procedure
- 构建LLM专家代理作为分析工具; 控制器调用专家代理获取分析结果

## Conditions
- 存在复杂数据需要专门分析
- 控制器需要专注于决策而非底层分析

## Transfer note
迁移建议：EADR可设计专门的配置分析专家（如解析配置语义、比对差异），让主控LLM专注于根因推理，但需明确专家代理的输入输出接口。

## Limitations
- 原文未描述专家代理的具体实现
- 未说明专家代理如何与配置数据交互
- 未涉及网络协议细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
