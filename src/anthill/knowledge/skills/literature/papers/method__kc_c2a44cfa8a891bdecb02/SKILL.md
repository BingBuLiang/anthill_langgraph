---
skill_id: kb.method.kc_c2a44cfa8a891bdecb02
version: 1.0.0
kind: diagnostic
summary: [method] CEL用SMT约束和MCS枚举定位配置错误
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - configuration
  - verification
related_capabilities: []
references: []
---

# [method] CEL用SMT约束和MCS枚举定位配置错误

- Card ID: `kc_c2a44cfa8a891bdecb02`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network/configuration verification`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
CEL将网络配置、控制逻辑和转发需求编码为SMT约束，通过最小修正集（MCS）枚举算法找出导致约束不可满足的配置片段。为定位配置错误，CEL将配置与控制逻辑分离编码，并显式编码缺失的配置语句。

## Procedure
- 将网络配置、控制逻辑和转发需求编码为SMT约束系统; 检查约束在所有故障场景下是否可满足; 若不可满足，使用领域特定的MCS枚举算法计算最小修正集; 根据修正集中的约束标记配置语句

## Conditions
- 需要将配置、控制逻辑和转发需求形式化为逻辑约束
- 需要枚举多个MCS以处理多个错误

## Transfer note
迁移建议：EADR可借鉴将配置与控制逻辑分离编码的思路，以区分配置错误与软件缺陷；显式编码缺失配置有助于定位遗漏型错误。

## Limitations
- 原文未给出具体SMT编码细节
- MCS枚举算法依赖领域特定实现，未提供通用接口

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
