---
skill_id: kb.case.kc_442c62e257aabb5688a3
version: 1.0.0
kind: diagnostic
summary: [case] ICA 案例表：搜索索引延迟与 broker 故障
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - cloud
  - service
related_capabilities: []
references: []
---

# [case] ICA 案例表：搜索索引延迟与 broker 故障

- Card ID: `kc_442c62e257aabb5688a3`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `cloud_service`
- Source: `ica` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records

## Statement
ICA Table 3 将 search index delayed 的 SRE 根因列描述为三个 broker 中两个停机并重启。模型预测列提到 broker 调用超时及重启，不能把预测文字当作完整实际调查记录。

## Case
- Observations: search index delayed
- Reported root cause: 三个 broker 中两个停机并重启

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 不能据此推断停机的更深层配置原因或可直接执行的修复。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
