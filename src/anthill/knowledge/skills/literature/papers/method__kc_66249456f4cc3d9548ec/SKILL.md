---
skill_id: kb.method.kc_66249456f4cc3d9548ec
version: 1.0.0
kind: diagnostic
summary: [method] BGP确定性节点检测算法
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - bgp
related_capabilities: []
references: []
---

# [method] BGP确定性节点检测算法

- Card ID: `kc_66249456f4cc3d9548ec`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network (BGP)`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
Plankton为BGP设计确定性节点检测：对每个可更新最佳路径的节点，检查是否存在一个待处理更新永远不会被替换，即该更新在BGP决策过程中明确胜出（local pref最高、AS path最短、IGP cost最小）。若找到明确赢家，该节点被选为确定性节点并允许先处理该更新，从而避免非确定性分支，减少模型检查搜索空间。

## Procedure
- 对每个启用更新最佳路径的节点，检查是否存在待处理更新永远不会被替换; 按BGP决策过程逐步判断：local pref最高、AS path最短、IGP cost最小; 若找到明确赢家，将该节点选为确定性节点并允许处理该更新

## Conditions
- 需要BGP决策过程知识
- 启发式可能漏检确定性节点
- 适用于单协议收敛验证

## Transfer note
迁移建议：EADR可借鉴该决策过程判断，从配置中提取local pref、AS path、IGP cost等属性，快速推断哪些路由选择是确定的，从而缩小配置根因排查范围。

## Limitations
- 原文未提供具体配置语法
- 启发式可能漏检，不保证完备

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
