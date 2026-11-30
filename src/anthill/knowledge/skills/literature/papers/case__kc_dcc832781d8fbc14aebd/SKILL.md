---
skill_id: kb.case.kc_dcc832781d8fbc14aebd
version: 1.0.0
kind: diagnostic
summary: [case] 重叠备用路径上的错误前缀列表
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
related_capabilities: []
references: []
---

# [case] 重叠备用路径上的错误前缀列表

- Card ID: `kc_dcc832781d8fbc14aebd`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
在 NetComplete 的 WAN 模板案例中，主链路失效后，重叠备用路径上的路由过滤器阻止了部分边缘路由器互通。CEL 将问题定位到匹配条件；作者发现不同规则误用同一前缀列表，列表仅包含一个边缘前缀。

## Case
- Observations: 主路径失效时边缘路由器不可达; 不同路由器对的备用路径重叠
- Investigation: 定位重叠路由器上过滤器的匹配条件; 核查各规则所引用的前缀列表
- Reported root cause: 不同规则共用了仅含一个边缘路由器前缀的列表

## Conditions
- 模板目标为边缘路由器间通过固定主路径或备用路径互通。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 不能据此确认当前事件的唯一根因；未提供精确厂商版本语义。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
