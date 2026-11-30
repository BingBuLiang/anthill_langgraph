---
skill_id: kb.case.kc_fdbc6dc40aa7cce2c867
version: 1.0.0
kind: diagnostic
summary: [case] 修复选择影响流量类范围：禁用邻接 vs 添加ACL
applicability:
  protocols: []
topics:
  - case
  - analogy
  - only
  - network
related_capabilities: []
references: []
---

# [case] 修复选择影响流量类范围：禁用邻接 vs 添加ACL

- Card ID: `kc_fdbc6dc40aa7cce2c867`
- Type: `case`
- Usage: `analogy_only` - may suggest candidates; never treat it as the current conclusion.
- Domain: `network`
- Source: `cpr` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
作者举例：未修复网络满足“S1→D总是被阻塞”但违反“S2→D总是被阻塞”。操作员可能禁用Y和Z之间的路由邻接，影响两个流量类；CPR则选择在Z上添加ACL阻止来自S2的入站流量，只影响S2→D流量类。两者改变相同行数配置，但操作员修复影响两倍流量类。此为作者构造的示例。

## Case
- Observations: 网络满足S1→D阻塞但违反S2→D阻塞

## Conditions
- 存在策略违规
- 修复需满足策略合规

## Transfer note
迁移建议：在配置根因定位后设计修复时，应评估不同修复方案影响的流量类范围，优先选择影响面更小的配置变更。

## Limitations
- 示例为作者构造，非真实事故
- 未提供具体配置命令细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
