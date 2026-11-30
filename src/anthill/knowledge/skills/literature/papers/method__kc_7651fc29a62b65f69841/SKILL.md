---
skill_id: kb.method.kc_7651fc29a62b65f69841
version: 1.0.0
kind: diagnostic
summary: [method] 设备绑定智能体的水平融合与垂直聚类
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - network
related_capabilities: []
references: []
---

# [method] 设备绑定智能体的水平融合与垂直聚类

- Card ID: `kc_7651fc29a62b65f69841`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
XiProxy以内存感知的两阶段策略确定设备绑定Xilet作用域：水平融合合并同网络层且告警同质的设备，垂直聚类仅聚合被同一告警共同引用的物理相邻设备（如对端设备相关丢包），以平衡内存负载与通信开销。平均6.04个Xilet，大规模事件13.87个，最多27个。

## Procedure
- 按设备粒度初始化Xilet; 水平融合同层同质告警设备; 垂直聚类被同一告警引用的相邻设备

## Conditions
- 告警量大超出单智能体内存
- 需要保持跨设备因果关联

## Transfer note
迁移建议：EADR在按设备读取配置回显时，可先按告警关联和物理相邻性分组设备，减少配置读取次数并保持因果上下文。

## Limitations
- 论文针对告警而非配置回显
- 未涉及配置读取的具体操作

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
