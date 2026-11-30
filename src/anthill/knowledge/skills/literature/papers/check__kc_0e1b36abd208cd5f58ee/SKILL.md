---
skill_id: kb.check.kc_0e1b36abd208cd5f58ee
version: 1.0.0
kind: diagnostic
summary: [check] CONF消息载荷验证
applicability:
  protocols: []
topics:
  - check
  - collaboration
  - guard
  - distributed
  - agent
related_capabilities: []
references: []
---

# [check] CONF消息载荷验证

- Card ID: `kc_0e1b36abd208cd5f58ee`
- Type: `check`
- Usage: `collaboration_guard` - may generate a verification action; interpret results with its outcomes.
- Domain: `distributed agent collaboration`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
在CONF原语回传证据前，系统验证载荷包含具体工件（如特定日志实体或明确的布尔判定）。若多个CONF针对同一请求到达，仅接受时间戳最新的消息，丢弃过期状态。

## Check
- Question: CONF消息是否包含具体工件且为最新状态？
- Procedure: 查询TMT识别请求来源线程; 验证载荷包含具体日志实体或布尔判定; 若多个CONF到达，比较时间戳并接受最新
- Distinguishes: 有效载荷; 无效载荷; 过期状态
- Outcomes: {"supports": "接受并整合证据到本地上下文", "refutes": "拒绝无效载荷或过期状态"}

## Conditions
- 存在跨设备依赖验证
- 可能发生网络竞态导致重复CONF

## Transfer note
迁移建议：EADR在跨设备证据交换时，可要求证据必须包含具体配置对象或判定结果，并采用时间戳去重，但需定义具体工件类型。

## Limitations
- 未涉及配置级证据的具体格式
- 未说明验证失败时的处理细节

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
