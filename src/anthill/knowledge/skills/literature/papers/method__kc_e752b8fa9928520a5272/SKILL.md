---
skill_id: kb.method.kc_e752b8fa9928520a5272
version: 1.0.0
kind: diagnostic
summary: [method] 多管道集成推理（拓扑与时间线）
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - monitoring
related_capabilities: []
references: []
---

# [method] 多管道集成推理（拓扑与时间线）

- Card ID: `kc_e752b8fa9928520a5272`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network monitoring`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs, other

## Statement
BiAn在监控告警分析之外，引入网络拓扑和事件时间线两个数据维度，形成三条管道，对空间和时间关联进行综合推理，生成更全面的设备评分和解释。

## Procedure
- 管道1：基于监控告警的单设备异常分析; 管道2：结合网络拓扑分析设备间空间关联; 管道3：结合事件时间线分析时间关联; 综合三条管道结果进行联合评分

## Conditions
- 故障可跨设备传播，不同设备异常时间不同
- 需要拓扑和事件时间线数据

## Transfer note
迁移建议：EADR在配置诊断时也可结合拓扑和变更时间线，例如将配置变更事件与故障时间关联，辅助定位配置根因。

## Limitations
- 原文未给出拓扑和时间线数据的具体格式或处理细节
- 未涉及配置变更与故障的关联

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
