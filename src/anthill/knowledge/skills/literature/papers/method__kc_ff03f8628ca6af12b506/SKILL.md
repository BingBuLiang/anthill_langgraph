---
skill_id: kb.method.kc_ff03f8628ca6af12b506
version: 1.0.0
kind: diagnostic
summary: [method] 基于树搜索的LLM诊断流程
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - database
related_capabilities: []
references: []
---

# [method] 基于树搜索的LLM诊断流程

- Card ID: `kc_ff03f8628ca6af12b506`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `database`
- Source: `dbot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: metrics, tool_output

## Statement
D-Bot用树搜索让LLM在诊断中可回溯。节点评分综合即时收益（模拟部署方案后的成本降低）、长期收益（知识增强LLM投票）和选择频率，用UCT公式计算。生成新节点时解析“Thought/Action/Action Input”三段，非法则重生成。对路径节点反射，无用节点剪枝，无新根因达迭代上限则终止。

## Procedure
- 初始化根节点含目标与工具; 对叶节点按即时收益、长期收益、选择频率评分; 扩展最高分节点，解析并验证动作; 对路径节点反射并剪枝无用节点; 无新根因达迭代上限则终止

## Conditions
- 有可执行工具和知识库
- LLM可生成结构化动作

## Transfer note
迁移建议：可将网络配置诊断建模为树搜索，用配置回显和验证命令作为工具，但需定义收益函数。

## Limitations
- 原文针对数据库，网络配置验证工具不同
- 需要模拟或执行环境

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
