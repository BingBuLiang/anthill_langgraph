---
skill_id: kb.check.kc_29acd9d98d638b42073a
version: 1.0.0
kind: diagnostic
summary: [check] 目标流量是否经过指定必经节点？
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

# [check] 目标流量是否经过指定必经节点？

- Card ID: `kc_29acd9d98d638b42073a`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent

## Statement
CPR Table 1 的 PC2 要求删除与 waypoint 对应的边后，SRC 与 DST 处于分离分量。

## Check
- Question: 目标流量是否经过指定必经节点？
- Procedure: 取得流量类 ETG 及策略指定的 waypoint; 移除与 waypoint 对应的边; 检查 SRC 与 DST 是否分离
- Distinguishes: 是否满足 PC2 的必经约束
- Outcomes: {"supports": "删除对应边后分离，支持 PC2 必经属性", "refutes": "删除对应边后仍可绕行，不满足 PC2"}

## Conditions
- 已将目标流量类建成符合 ARC 适用限制的有向 ETG，并给出目标策略；不是直接对物理拓扑套用图算法。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 模型适用范围受路由协议、路由重分发和 ACL 使用方式限制。
- 策略检查不能直接定位唯一错误配置。
- 工具未绑定时不可执行。
- 本检查不单独保证业务可达，应另行检查可达性。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
