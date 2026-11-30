---
skill_id: kb.check.kc_b94fa664c757fef5ab90
version: 1.0.0
kind: diagnostic
summary: [check] 过滤规则是否误共用不完整的前缀列表？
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

# [check] 过滤规则是否误共用不完整的前缀列表？

- Card ID: `kc_b94fa664c757fef5ab90`
- Type: `check`
- Usage: `verification_template` - may generate a verification action; interpret results with its outcomes.
- Domain: `network`
- Source: `cel` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: intent

## Statement
CEL 案例的人工回查步骤是检查重叠备用路径路由器上的过滤规则，发现不同规则共用的列表只含一个边缘路由器前缀。可将这个案例检查作为候选验证模板。

## Check
- Question: 过滤规则是否误共用不完整的前缀列表？
- Procedure: 根据不可达边缘路由器对找到重叠备用路径及过滤器; 检查不同规则引用的前缀列表及实际包含的前缀; 结合应互通的边缘前缀判断列表是否错误共用
- Distinguishes: 案例中的前缀列表共用错误; 需要继续检查的其他过滤或路径原因
- Outcomes: {"supports": "若符合案例的错误共用关系，则支持该配置错误候选"}

## Conditions
- 适用于论文所述主路径失效、备用路径重叠且目标互通的模板场景。

## Transfer note
迁移建议：可供 EADR 设计参考；需另行验证适用范围和工具，不是已实现功能。

## Limitations
- 这不是通用前缀列表正确性判定器。
- 原文没有给出厂商命令、精确行号或无此错误时的排他性结论。

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
