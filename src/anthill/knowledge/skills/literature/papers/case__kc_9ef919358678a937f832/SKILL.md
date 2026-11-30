---
skill_id: kb.case.kc_9ef919358678a937f832
version: 1.0.0
kind: diagnostic
summary: [case] 核心路由器B2故障定位案例
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - data
  - center
  - network
related_capabilities: []
references: []
---

# [case] 核心路由器B2故障定位案例

- Card ID: `kc_9ef919358678a937f832`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `data center network`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, logs

## Statement
监控检测到数据中心大量丢包，4分钟内合并多个事件：B2-A1和B3-A1抖动、B2不可达、ICMP告警。运维先怀疑服务更新，检查更新历史后排除，后聚焦流量下降，最终根因定位为B2，通过主动探测和追踪数据确认，22分钟后隔离B2完成缓解。

## Case
- Observations: 数据中心大量丢包; B2-A1和B3-A1抖动; B2不可达; ICMP告警; 多个事件在4分钟内报告
- Investigation: 怀疑服务更新，检查更新历史后排除; 聚焦流量下降; 根因定位为B2; 主动探测确认B2不受邻居影响; 追踪数据确认B2; 隔离B2完成缓解
- Reported root cause: B2设备故障

## Conditions
- 案例来自生产网络
- 监控告警和响应日志

## Transfer note
迁移建议：EADR可参考此案例的验证流程，在配置级根因定位后通过主动探测或追踪数据确认，避免误判邻居设备。

## Limitations
- 未提供B2的具体配置细节或故障类型
- 主动探测和追踪的具体命令与结果未描述

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
