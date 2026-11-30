---
skill_id: kb.method.kc_86a935305c1ffb934ed2
version: 1.0.0
kind: diagnostic
summary: [method] 日志分析工具：语义聚类与证据过滤
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - cloud
  - rca
  - log
  - analysis
related_capabilities: []
references: []
---

# [method] 日志分析工具：语义聚类与证据过滤

- Card ID: `kc_86a935305c1ffb934ed2`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `cloud RCA / log analysis`
- Source: `rcagent` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: logs

## Statement
RCAgent的日志分析工具将日志按行拆分，以行间余弦相似度乘以距离指数衰减为权重构建加权无向图，用Louvain社区检测聚类，去除重叠后形成日志分块，逐块进行RAG分析。要求专家输出证据时直接复制日志内容，若证据无法与分块模糊匹配则丢弃分析结果，防止幻觉。

## Procedure
- 按分隔符拆分日志为行; 计算行间余弦相似度并乘以距离指数衰减作为权重; 构建加权无向图并用Louvain聚类; 去除重叠后形成日志分块; 逐块进行RAG分析，要求证据直接复制日志内容; 证据无法模糊匹配分块则丢弃分析结果

## Conditions
- 日志数据冗长且非自然语言
- 需要防止LLM幻觉

## Transfer note
迁移建议：对设备配置回显或日志可先做语义聚类分块，再逐块分析并要求证据引用原文，用模糊匹配过滤幻觉。

## Limitations
- 论文针对云日志，未验证网络设备日志
- 需要嵌入模型和聚类计算

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
