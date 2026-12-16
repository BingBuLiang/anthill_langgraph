# Anthill 第一阶段离线验收

## Batch 0 核查

基线 7d9efae0。Q1 sdk/0082-request.json 的工具消息确实把图反证报在 reports，未给边。以下路径均相对 src/anthill。

- host/executor.py 与 agents/definitions/*.toml 注册领域工具，host/loop.py、dispatch.py 提供通信终态 finish_diagnosis。case/tools.py → host/results.py 保存候选并在结束时重验，两个入口共享 bind。
- reasoning/provenance.py 的 contested 只返回布尔值。host/report_authority.py 按消息和目标精确绑定，正式反驳与图反驳共用错误码。contracts/references.py 已有 ReferenceIssue，但经过 case/tools.py 时丢失详情。
- reasoning/proposals.py、cognition.py 允许独立 Claim，来源生成 GROUNDS。graph.py 按创建顺序给不可变边编号并保留 producer，无纠错工具。reasoning/tools.py 根据提交差异返回 UNCHANGED。
- context/projection.py 从角色交付记录和图索引组装材料，host/history.py 维护交付事实。context/feedback.py 已统计重复，ALREADY_VISIBLE 有独立路径。仅调整模型表示。
