---
skill_id: kb.method.kc_5242acd81d5d354ec73b
version: 1.0.0
kind: diagnostic
summary: [method] 即时上下文管理策略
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

# [method] 即时上下文管理策略

- Card ID: `kc_5242acd81d5d354ec73b`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
系统采用即时上下文管理：知识注入（OKB规则仅在相关告警到达时注入，滑动窗口过后驱逐）、状态反馈（NCR监控因果图并注入动态提醒）、工作流指导（监控工具使用并提示执行协议动作）。

## Procedure
- 知识注入：OKB规则仅在相关告警到达时注入，滑动窗口过后驱逐; 状态反馈：NCR监控因果图并注入动态提醒; 工作流指导：监控工具使用并提示执行协议动作

## Conditions
- 多智能体告警分析

## Transfer note
迁移建议：在配置诊断中，可类似地按需注入配置知识，避免上下文过长。

## Limitations
- 未涉及配置回显

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
