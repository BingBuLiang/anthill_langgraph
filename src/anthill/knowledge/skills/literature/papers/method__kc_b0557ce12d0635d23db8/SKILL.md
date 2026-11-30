---
skill_id: kb.method.kc_b0557ce12d0635d23db8
version: 1.0.0
kind: diagnostic
summary: [method] 跨智能体证据共享原语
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

# [method] 跨智能体证据共享原语

- Card ID: `kc_b0557ce12d0635d23db8`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs

## Statement
NAM定义REQ、CONF、BCST三种轻量原语，让智能体按需查询特定异常证据、确认信息或广播高置信根因，避免广播全部状态，使信息流沿物理链路传播。

## Procedure
- REQ：向邻居或签名绑定智能体查询特定异常证据; CONF：目标智能体回复请求信息，如异常标识和描述; BCST：高置信根因或全局相关证据广播给相关邻居

## Conditions
- 多智能体部分可观测
- 需要跨作用域诊断

## Transfer note
迁移建议：EADR可借鉴按需证据交换模式，在配置诊断中仅交换与假设相关的配置片段，避免全量传输。

## Limitations
- 未涉及配置内容
- 原语针对告警证据，配置证据需另行设计

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
