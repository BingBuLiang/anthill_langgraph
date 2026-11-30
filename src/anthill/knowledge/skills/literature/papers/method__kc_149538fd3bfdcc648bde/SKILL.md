---
skill_id: kb.method.kc_149538fd3bfdcc648bde
version: 1.0.0
kind: diagnostic
summary: [method] ToT：将问题求解建模为树搜索
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - general
  - search
  - llm
  - reasoning
related_capabilities: []
references: []
---

# [method] ToT：将问题求解建模为树搜索

- Card ID: `kc_149538fd3bfdcc648bde`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `general search / LLM reasoning`
- Source: `tot` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
ToT将问题求解视为对思维树的搜索，每个节点是部分解状态s=[x,z1...i]，通过四个组件实例化：思维分解、思维生成、状态评估、搜索算法。生成策略有i.i.d.采样和propose prompt；搜索可用BFS或DFS，DFS在状态评估低于阈值时剪枝回溯。

## Procedure
- 将问题分解为思维步骤; 从每个状态生成k个候选思维（i.i.d.采样或propose prompt）; 用状态评估器评估候选; 用BFS或DFS搜索

## Conditions
- 问题可分解为中间思维步骤
- 思维大小需适中以便生成和评估

## Transfer note
迁移建议：可将网络配置根因假设作为思维节点，用LM评估假设可能性，用BFS/DFS搜索假设空间，但需结合配置回显验证。

## Limitations
- 原文未涉及网络配置，无拓扑/配置输入，需自行适配

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
