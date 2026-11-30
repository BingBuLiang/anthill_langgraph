---
skill_id: kb.check.kc_4c8c5b51571e95a6e669
version: 1.0.0
kind: diagnostic
summary: [check] 目标流量是否始终被隔离？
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

# [check] 目标流量是否始终被隔离？

- Card ID: `kc_4c8c5b51571e95a6e669`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
CPR Table 1 的 PC1 将始终阻断策略对应到 ETG 中 SRC 与 DST 处于分离分量。

## Check
- Question: 目标流量是否始终被隔离？
- Procedure: 构建对应流量类的有向 ETG; 按 ETG 语义检查 SRC 与 DST 是否分离
- Distinguishes: PC1 隔离属性成立; PC1 隔离属性不成立
- Outcomes: {"supports": "满足表中 SRC 与 DST 分离条件时支持 PC1", "refutes": "不满足该条件时不能满足 PC1"}

## Conditions
- 已将目标流量类建成符合 ARC 适用限制的有向 ETG，并给出目标策略；不是直接对物理拓扑套用图算法。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 模型适用范围受路由协议、路由重分发和 ACL 使用方式限制。
- 策略检查不能直接定位唯一错误配置。
- 工具未绑定时不可执行。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
