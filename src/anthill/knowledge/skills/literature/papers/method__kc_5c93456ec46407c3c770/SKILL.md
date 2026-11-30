---
skill_id: kb.method.kc_5c93456ec46407c3c770
version: 1.0.0
kind: diagnostic
summary: [method] 代码分析工具：递归类分析
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - rca
  - code
  - analysis
related_capabilities: []
references: []
---

# [method] 代码分析工具：递归类分析

- Card ID: `kc_5c93456ec46407c3c770`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud RCA / code analysis`
- Source: `rcagent` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
RCAgent的代码分析工具给定类名后搜索代码仓库对应文件，LLM阅读分析后建议其他有帮助的类，建议存入任务队列。当没有更多推荐文件或剩余推荐均为外部依赖时停止解析，最后用LLM汇总所有代码文件作为观察结果。

## Procedure
- 给定类名搜索代码仓库对应文件; LLM阅读分析并建议其他有帮助的类; 建议存入任务队列; 继续分析队列中的类直到停止条件

## Conditions
- 需要分析代码仓库中的类依赖关系

## Transfer note
迁移建议：对配置相关的代码或脚本可递归分析依赖，但网络配置通常不是代码，需谨慎迁移。

## Limitations
- 针对云服务代码，非网络配置
- 需要代码仓库访问

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
