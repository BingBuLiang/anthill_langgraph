---
skill_id: kb.case.kc_5f15bf1bc34358f1ceae
version: 1.0.0
kind: diagnostic
summary: [case] BGP waypoint实验中的配置错误导致非确定性路径
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
  - bgp
  - data
  - center
related_capabilities: []
references: []
---

# [case] BGP waypoint实验中的配置错误导致非确定性路径

- Card ID: `kc_5f15bf1bc34358f1ceae`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network (BGP data center)`
- Source: `plankton` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
在RFC 7938 BGP fat tree上，作者创建了一个阻止多路径且无法将路由导向waypoint的“misconfiguration”，导致所选路径是否经过waypoint取决于更新接收顺序（基于年龄的tie-breaking）。Plankton评估非确定性收敛路径并找到违规序列。这是合成示例，具体配置细节未给出。

## Case
- Observations: 路径是否经过waypoint取决于更新接收顺序; 存在非确定性收敛路径导致策略违规
- Investigation: 配置BGP fat tree并创建misconfiguration; 检查waypoint策略（路径应经过waypoint）; 用Plankton评估非确定性收敛路径并确定违规序列
- Reported root cause: 配置错误阻止多路径并无法将路由导向waypoint

## Conditions
- BGP配置按RFC 7938
- 存在阻止多路径和waypoint路由的配置错误
- 路径选择依赖更新顺序

## Transfer note
迁移建议：EADR在分析类似BGP非确定性路径问题时，应关注配置中影响多路径和waypoint路由的指令（如路由策略、tie-breaking设置），并考虑更新顺序对结果的影响。

## Limitations
- 未提供具体配置细节
- 合成示例，非真实事故

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
