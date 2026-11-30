---
skill_id: kb.method.kc_1a9720b9429e00fcb8fe
version: 1.0.0
kind: diagnostic
summary: [method] 基于SCC的PEC依赖调度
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

# [method] 基于SCC的PEC依赖调度

- Card ID: `kc_1a9720b9429e00fcb8fe`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network configuration verification`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
Plankton识别PEC间依赖（如iBGP依赖OSPF），构建有向图，强连通分量（SCC）内需同时分析，SCC间按依赖顺序调度。拓扑变化需跨PEC匹配，避免无效执行。

## Procedure
- 识别PEC间依赖（递归路由、BGP会话等）; 构建有向图，找强连通分量; 按依赖顺序调度，上游SCC结果写入内存文件系统供下游使用; 匹配拓扑变化跨PEC

## Conditions
- 存在递归路由、BGP会话等依赖
- 拓扑变化需跨PEC一致

## Transfer note
迁移建议：EADR诊断时可按依赖顺序分析配置，避免孤立判断，不声称已实现。

## Limitations
- 需要识别依赖关系，复杂配置可能SCC大
- 未涉及具体根因定位

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
