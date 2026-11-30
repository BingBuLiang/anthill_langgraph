---
skill_id: kb.method.kc_ac815143a47bd805b8ce
version: 1.0.0
kind: diagnostic
summary: [method] 因果图后处理三步骤
applicability:
  protocols: []
topics:
  - method
  - strategy
  - reference
  - general
  - causal
  - graph
related_capabilities: []
references: []
---

# [method] 因果图后处理三步骤

- Card ID: `kc_ac815143a47bd805b8ce`
- Type: `method`
- Usage: `strategy_reference` - guides search, pruning and ordering. It is not a network fact.
- Domain: `general causal graph`
- Source: `xihe` (paper)
- Executable as written: `False`
- Inputs available: configuration, topology
- Inputs missing: other

## Statement
NCR在推理结束后进行三步后处理：1) 孤儿节点剪枝，移除无告警且无因果边的孤立节点；2) 传递归约，删除冗余传递边（如A→B→C时删除A→C）；3) 光纤增强，当超过3个根异常为电路中断或抖动时，附加为光纤故障异常的下游效应。

## Procedure
- 扫描并移除无告警且无因果边的孤立异常节点; 对路径A→B→C，删除冗余直接边A→C; 若识别超过3个根异常为电路中断或抖动，则创建光纤故障异常并附加为下游效应

## Conditions
- 因果图已由Xilets构建
- 存在孤立节点或冗余传递边
- 光纤故障告警缺失时

## Transfer note
迁移建议：EADR在构建配置根因因果图时，可借鉴孤儿节点剪枝和传递归约来保持图简洁，但光纤增强规则依赖特定领域知识，需根据网络场景调整。

## Limitations
- 未提供具体配置错误示例
- 光纤增强规则仅适用于光纤场景

## Assessment note
配置是按需读取能力，不代表相关设备、VRF、策略引用等内容已齐全；全库仍为参考层。
