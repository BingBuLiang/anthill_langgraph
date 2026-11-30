---
skill_id: kb.method.kc_a4ae8b3a1124829497db
version: 1.0.0
kind: diagnostic
summary: [method] HARC分层抽象跟踪跨流量类共享边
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

# [method] HARC分层抽象跟踪跨流量类共享边

- Card ID: `kc_a4ae8b3a1124829497db`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
HARC扩展ARC，按控制平面构造影响粒度构建三类ETG：tcETG（特定流量类，含ACL）、dETG（特定目的子网，含静态路由和路由过滤器，忽略ACL）、aETG（所有流量类，OSPF/BGP邻接）。边在tcETG存在则必须在dETG存在，dETG边要么在aETG要么关联静态路由，以此约束修复空间并推断构造类型。

## Procedure
- 构建tcETG、dETG、aETG; 利用层级关系约束边存在性; 根据边在哪些ETG出现推断构造类型

## Conditions
- 传统基于目的地的路由
- 无源路由

## Transfer note
迁移建议：EADR可借鉴分层抽象，将配置影响按流量类/目的/全局分层，辅助定位共享配置根因。

## Limitations
- 未覆盖源路由等可编程特性

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
