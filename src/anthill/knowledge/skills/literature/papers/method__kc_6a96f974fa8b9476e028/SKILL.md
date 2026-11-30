---
skill_id: kb.method.kc_6a96f974fa8b9476e028
version: 1.0.0
kind: diagnostic
summary: [method] OBSK观察快照键压缩上下文
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - rca
  - llm
  - agent
related_capabilities: []
references: []
---

# [method] OBSK观察快照键压缩上下文

- Card ID: `kc_6a96f974fa8b9476e028`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud RCA / LLM agent`
- Source: `rcagent` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs

## Statement
RCAgent提出OBSK方法，只向控制器展示观察内容头部，用哈希ID（快照键）代替完整观察，通过键值存储映射到真实观察。当解析动作中出现快照键时，查询键值存储返回对应观察，从而在受控长度内提供决策支持信息，避免截断和摘要造成的信息丢失。

## Procedure
- 只显示观察头部，留下哈希ID作为快照键; 建立键值存储映射快照键到真实观察; 解析动作中发现快照键时查询键值存储返回对应观察

## Conditions
- 上下文长度受限的LLM agent环境
- 观察内容包含大量日志、表项等长文本

## Transfer note
迁移建议：可将设备配置回显的长文本用类似快照键方式压缩，按需检索完整配置片段，减少LLM上下文占用。

## Limitations
- 论文针对云日志和表项，未涉及网络配置回显
- 需要键值存储支持

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
