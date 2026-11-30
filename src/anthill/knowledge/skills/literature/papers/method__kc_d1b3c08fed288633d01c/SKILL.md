---
skill_id: kb.method.kc_d1b3c08fed288633d01c
version: 1.0.0
kind: diagnostic
summary: [method] 配置生成的语义约束确保配置有效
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

# [method] 配置生成的语义约束确保配置有效

- Card ID: `kc_d1b3c08fed288633d01c`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cornetto` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
生成配置时强制两类语义约束：设备内约束（如BGP邻居不能引用未定义的route-map，接口不能分配到未激活的OSPF区域）和设备间约束（如相连路由器接口IP必须在同一子网，eBGP对等体必须匹配remote-as）。这些约束保证配置逻辑一致。

## Procedure
- 定义intra-device约束; 定义inter-device约束; 生成时递归满足协议依赖

## Conditions
- 在语法有效基础上
- 需要协议依赖建模

## Transfer note
迁移建议：EADR在解析配置时可用这些约束检查配置一致性，辅助定位根因。

## Limitations
- 约束是生成基准用的，实际网络配置可能更复杂
- 未涉及运行时状态

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
