---
skill_id: kb.method.kc_a492bb66f03dfa308cdb
version: 1.0.0
kind: diagnostic
summary: [method] 分治计算 MSS 加速 MCS 枚举
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - configuration
  - fault
  - localization
related_capabilities: []
references: []
---

# [method] 分治计算 MSS 加速 MCS 枚举

- Card ID: `kc_a492bb66f03dfa308cdb`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network configuration fault localization`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
CEL 使用分治方法计算最大可满足子集（MSS），进而生成最小修正集（MCS），将单个 MCS 的计算时间降低约两个数量级。

## Procedure
- 将约束系统划分为子问题; 递归计算 MSS; 从 MSS 推导 MCS

## Conditions
- 适用于 SMT 网络模型
- 需要枚举 MCS 的场景

## Transfer note
迁移建议：EADR 在枚举配置根因候选时，可借鉴分治策略处理大规模配置约束，降低单次根因计算开销。

## Limitations
- 未给出 MSS 计算的具体算法步骤
- 未说明分治的划分依据

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
