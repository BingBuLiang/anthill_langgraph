---
skill_id: kb.method.kc_551f5352c673fd84a2c2
version: 1.0.0
kind: diagnostic
summary: [method] 将ETG边修改翻译为具体配置行的定位方法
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

# [method] 将ETG边修改翻译为具体配置行的定位方法

- Card ID: `kc_551f5352c673fd84a2c2`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology

## Statement
确定ETG边修改类型后，根据流量类或目的地以及相关进程和接口，定位具体配置stanza。例如移除ACL中的tc，先定位应用于源接口的ACL，检查是否有仅针对tc的deny语句，有则移除，否则在ACL开头添加permit语句。启用路由则定位设备上的router stanza，添加network或neighbor语句。

## Procedure
- 比较原始HARC与修复后HARC确定边增删; 根据ETG类型和边类型确定配置构造类型（ACL/路由过滤器/静态路由/路由协议）; 根据流量类/目的地和进程/接口定位具体stanza; 修改、删除或插入相应行

## Conditions
- 需要原始HARC和修复后HARC的差异
- 需要知道边关联的流量类/目的地和接口

## Transfer note
迁移建议：EADR在定位配置根因时，可借鉴此方法，根据路径异常涉及的流量类/目的地和接口，反向定位应检查的ACL、路由过滤器或路由协议配置行，但需先建立异常与ETG边差异的对应。

## Limitations
- 论文假设已有修复后的HARC，EADR需自行推断目标状态
- 未覆盖BGP、OSPF之外的路由协议细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
