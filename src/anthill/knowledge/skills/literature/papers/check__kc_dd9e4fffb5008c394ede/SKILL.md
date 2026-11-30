---
skill_id: kb.check.kc_dd9e4fffb5008c394ede
version: 1.0.0
kind: diagnostic
summary: [check] 无链路故障时是否使用指定路径 P？
applicability:
  protocols: []
topics:
  - check
  - verification
  - template
  - network
related_capabilities: []
references: []
---

# [check] 无链路故障时是否使用指定路径 P？

- Card ID: `kc_dd9e4fffb5008c394ede`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
CPR Table 1 的 PC4 将无故障下使用 P 对应到 ETG 的 SRC 到 DST 最短路径为 P。该检查需要能够表达实际选路的 path-equivalent 模型。

## Check
- Question: 无链路故障时是否使用指定路径 P？
- Procedure: 确认模型满足论文 path-equivalence 条件并设置反映选路的权重; 在无故障模型中求 SRC 到 DST 最短路径; 检查是否为策略指定路径 P
- Distinguishes: PC4 指定路径属性成立; PC4 指定路径属性不成立
- Outcomes: {"supports": "最短路径为 P 时支持表中 PC4 条件", "refutes": "路径不是 P 时不满足该条件"}

## Conditions
- 已将目标流量类建成符合 ARC 适用限制的有向 ETG，并给出目标策略；不是直接对物理拓扑套用图算法。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 模型适用范围受路由协议、路由重分发和 ACL 使用方式限制。
- 策略检查不能直接定位唯一错误配置。
- 工具未绑定时不可执行。
- 原表未给出可通用于任意 ECMP 网络的规则。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
