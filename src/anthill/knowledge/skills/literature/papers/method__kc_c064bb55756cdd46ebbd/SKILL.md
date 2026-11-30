---
skill_id: kb.method.kc_c064bb55756cdd46ebbd
version: 1.0.0
kind: diagnostic
summary: [method] SOP流程将专家经验编码为可执行代码引导RCA
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - microservices
  - rca
related_capabilities: []
references: []
---

# [method] SOP流程将专家经验编码为可执行代码引导RCA

- Card ID: `kc_c064bb55756cdd46ebbd`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `microservices RCA`
- Source: `flow` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, other

## Statement
Flow-of-Action将SRE诊断步骤总结为SOP，通过match_sop按嵌入相似度匹配相关SOP，无匹配时用generate_sop生成新SOP，再用generate_sop_code将SOP转为代码，run_sop执行代码获得观察。SOP以名称和步骤为属性，匹配时计算当前查询与SOP名称嵌入的相似度并取top k。

## Procedure
- match_sop：计算故障信息与SOP名称嵌入相似度，取top k并设阈值过滤; generate_sop：对无匹配SOP的查询用LLM生成新SOP，以现有SOP为few-shot; generate_sop_code：将SOP转换为代码; run_sop：执行SOP代码获得观察

## Conditions
- SOP由工程师编写或自动提取
- 故障类型与SOP名称嵌入相似度匹配
- 无匹配SOP时自动生成新SOP

## Transfer note
迁移建议：可将网络配置检查步骤（如接口状态、路由表、ACL规则）编码为SOP，用类似流程自动匹配和生成配置诊断步骤，但需适配配置回显格式。

## Limitations
- 论文针对微服务RCA，未涉及网络配置回显
- SOP匹配依赖嵌入相似度，配置场景需重新构建SOP库

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
