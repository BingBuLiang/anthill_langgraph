---
skill_id: kb.method.kc_4862c10830aea79ac164
version: 1.0.0
kind: diagnostic
summary: [method] 保留嫌疑设备关系的子拓扑压缩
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

# [method] 保留嫌疑设备关系的子拓扑压缩

- Card ID: `kc_4862c10830aea79ac164`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `bian` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
BiAn 通过最短路径、移除可经其他嫌疑设备表示的关系，以及合并同组非嫌疑设备，构建较小子拓扑；论文没有给出全局最小故障域保证。

## Procedure
- 计算设备对间最短路径; 嫌疑 A、B 的路径中存在嫌疑 C 时，以 A-C、B-C 表示关系; 由剩余路径构建子拓扑; 合并同设备组的非嫌疑节点

## Conditions
- other 指嫌疑设备清单及设备分组。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 不能据此确认当前事件的唯一根因；未提供精确厂商版本语义。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
