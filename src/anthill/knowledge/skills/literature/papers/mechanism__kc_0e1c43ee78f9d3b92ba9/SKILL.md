---
skill_id: kb.mechanism.kc_0e1c43ee78f9d3b92ba9
version: 1.0.0
kind: diagnostic
summary: [mechanism] 慢查询与高并发在CPU和活动进程上的区分
applicability:
  protocols: []
topics:
  - mechanism
  - hypothesis
  - reference
  - database
related_capabilities: []
references: []
---

# [mechanism] 慢查询与高并发在CPU和活动进程上的区分

- Card ID: `kc_0e1c43ee78f9d3b92ba9`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: metrics

## Statement
慢查询执行导致CPU使用率和查询时长显著增加，但活动进程数保持较低；高并发工作负载不仅造成高CPU和内存使用，还显著增加活动进程数。该差异可用于区分两类异常。

## Mechanism
- Cause: 慢查询执行或高并发工作负载
- Effect: CPU使用率升高，活动进程数表现不同

## Conditions
- 数据库性能异常诊断场景

## Transfer note
迁移建议：在EADR中可借助类似指标区分慢查询与高并发类配置根因，但需结合网络设备指标验证。

## Limitations
- 原文为数据库场景，未涉及网络设备指标；活动进程数等概念需映射到网络上下文

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
