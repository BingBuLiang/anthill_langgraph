---
skill_id: kb.mechanism.kc_0b7f5285d2b769d63650
version: 1.0.0
kind: diagnostic
summary: [mechanism] 磁盘满导致数据库崩溃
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

# [mechanism] 磁盘满导致数据库崩溃

- Card ID: `kc_0b7f5285d2b769d63650`
- Type: `mechanism`
- Usage: `hypothesis_reference` - may generate a hypothesis; confirm it against current evidence.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: metrics

## Statement
数据库意外关闭的典型根因是磁盘空间满，导致无法写入新数据或执行必要操作，最终数据库失败并释放已获取资源。

## Mechanism
- Cause: full disk space
- Effect: database failure and releasing the acquired resources

## Conditions
- 数据库崩溃场景

## Transfer note
迁移建议：EADR可类比磁盘满导致服务不可用的机制，但需确认网络设备是否有类似存储耗尽场景。

## Limitations
- 未提供具体配置项或阈值；仅数据库场景

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
