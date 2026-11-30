---
skill_id: kb.case.kc_4fe9c90d005cf229e352
version: 1.0.0
kind: diagnostic
summary: [case] 无告警设备软件bug根因定位
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
related_capabilities: []
references: []
---

# [case] 无告警设备软件bug根因定位

- Card ID: `kc_4fe9c90d005cf229e352`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs

## Statement
软件bug导致设备B1丢包但不发出诊断告警，启发式系统因缺少B1告警而失败。XiHe通过下游不可达告警和软件更新日志，依据OKB链“软件故障→静默丢包→不可达”推断B1为根因。

## Case
- Observations: B1丢包无告警; 下游不可达告警
- Investigation: C层智能体发现不可达告警路径经过B1; 通过check_topology确认共同下一跳; 向B1发送REQ，B1智能体依据软件更新日志创建软件异常
- Reported root cause: 软件bug

## Conditions
- 设备无本地告警
- 下游有症状

## Transfer note
迁移建议：EADR可结合配置变更日志和下游症状推断静默设备根因，但需注意配置细节缺失时的推断边界。

## Limitations
- 未提供具体配置或软件版本
- 根因非配置，配置细节缺失

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
