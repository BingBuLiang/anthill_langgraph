---
skill_id: kb.method.kc_7016cb468f14d4acc159
version: 1.0.0
kind: diagnostic
summary: [method] Rela编译：将规范转为前后关系等式
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - network
  - verification
related_capabilities: []
references: []
---

# [method] Rela编译：将规范转为前后关系等式

- Card ID: `kc_7016cb468f14d4acc159`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `network verification`
- Source: `rela` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: formal_model, intent, two_snapshots

## Statement
Rela将每个规范编译为RIR表达式：PreState ⊲ Rpre = PostState ⊲ Rpost，即分别用关系变换前后网络，再检查结果是否相等。例如路径保留用恒等关系I(D)，路径添加用I(D|P)与D×P的并。

## Procedure
- 从每个规范生成一个关系变换前网络和另一个变换后网络; 产生等式检查变换结果是否相等; 对路径保留、添加、删除等修饰符分别构造关系

## Conditions
- 规范可表达为路径集合上的关系操作
- 前后网络以路径集合表示

## Transfer note
迁移建议：EADR可借鉴将变更意图形式化为前后状态关系等式，但需将配置回显转化为路径快照，并定义配置级关系操作。

## Limitations
- 原文针对转发路径而非配置对象
- 需要形式模型支持

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
