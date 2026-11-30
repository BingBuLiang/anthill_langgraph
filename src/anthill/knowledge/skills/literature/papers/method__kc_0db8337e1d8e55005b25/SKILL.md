---
skill_id: kb.method.kc_0db8337e1d8e55005b25
version: 1.0.0
kind: diagnostic
summary: [method] 因果图直接性规则与冗余边移除
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
related_capabilities: []
references: []
---

# [method] 因果图直接性规则与冗余边移除

- Card ID: `kc_0db8337e1d8e55005b25`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
构建因果图时保持最直接路径，若存在链1→2→3，不创建1→3冗余链接；NCR后处理移除冗余边，如异常5→1因已有5→2→1路径而被移除。

## Procedure
- 遵循直接性规则，不创建冗余链接; NCR后处理移除冗余边

## Conditions
- 因果图构建

## Transfer note
迁移建议：在配置因果链构建中，应保持直接路径，避免冗余关系。

## Limitations
- 未涉及配置具体语义

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
