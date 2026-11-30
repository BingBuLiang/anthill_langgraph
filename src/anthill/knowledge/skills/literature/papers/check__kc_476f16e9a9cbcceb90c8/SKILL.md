---
skill_id: kb.check.kc_476f16e9a9cbcceb90c8
version: 1.0.0
kind: diagnostic
summary: [check] 少于 k 条链路失效时是否仍可达？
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

# [check] 少于 k 条链路失效时是否仍可达？

- Card ID: `kc_476f16e9a9cbcceb90c8`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
CPR Table 1 的 PC3 使用单位权重 ETG 中 SRC 到 DST 的最大流至少为 k，检查少于 k 条链路失效下的可达性。

## Check
- Question: 少于 k 条链路失效时是否仍可达？
- Procedure: 建立流量类 ETG 并明确允许失效数少于 k; 在论文规定的单位权重 ETG 上计算 SRC 到 DST 最大流; 将最大流与 k 比较
- Distinguishes: 是否满足论文 PC3 失效可达性条件
- Outcomes: {"supports": "最大流至少 k 时支持 PC3", "refutes": "最大流小于 k 时不满足 PC3"}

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
