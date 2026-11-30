---
skill_id: kb.method.kc_6527e49e042818167e41
version: 1.0.0
kind: diagnostic
summary: [method] 告警签名到异常候选映射
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - network
  - aiops
related_capabilities: []
references: []
---

# [method] 告警签名到异常候选映射

- Card ID: `kc_6527e49e042818167e41`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud network / AIOps`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: incident_records, other

## Statement
同一告警签名可能对应多种异常类型（如持续丢包可能是物理链路退化、队列拥塞或流量策略配置错误），XiHe构建告警到异常候选映射，枚举每个告警签名逻辑上可能的异常类型，约束智能体推理到合理范围，减少诊断歧义。19种异常类型覆盖124个告警签名，每个签名最多4个候选，平均1.25。

## Procedure
- 枚举每个告警签名逻辑上可能的异常类型; 将映射嵌入智能体推理约束

## Conditions
- 生产网络告警存在多因一果歧义
- 需要专家经验构建映射

## Transfer note
迁移建议：EADR可将配置回显中的异常状态（如端口down、BGP flap）映射到候选配置根因，但需结合配置语义而非仅告警签名。

## Limitations
- 论文基于告警签名而非配置回显
- 映射是类型级，不包含实例级配置细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
