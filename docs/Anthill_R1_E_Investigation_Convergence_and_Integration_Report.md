# Anthill R1-E 调查收敛与联合验收

`EvidenceAccess.topology_progress` 原先会把只有未知边界且没有路径的结果当成新结构。`LIST_DEVICES` 的空结果缺少明确的 Gap。Scoping 已提交的真实新观测在进入下一次请求前没有进展信用，上一轮恰有空查询时可能提前切到终止交互，未给新材料正常交付和消费的机会。

- **REPLACE** — 空视图明确反馈当前知识中尚未建立所求结构。没有任何路径的结构查询保留 `UNKNOWN`，无新增结构。重复结果说明查询对象的知识状态存在复用条件。新观察、拓扑、权限或适用状态变化时继续复核原缓存。
- **RETAIN** — 既有后端复用、折叠恢复、预算和 Scoping 的 `RESET / FREEZE / INCREMENT` 阈值。已确认可见的原文仍走 `ALREADY_IN_CONTEXT`。新观察提交、结构更新和首次正文确认分别记录，签发 Receipt 仍以可信响应确认实际请求为准。
- **SYNC** — L3 reachability Skill 更新到 1.2.0。增加端点、可查询拓扑、候选归属、未知回显和未解析下一跳的实际操作语义。保留作用域、路由覆盖、端到端转发和独立实证的边界。
- **ADD** — 合成多跳完整与部分结案各走真实 Host、独立 HVA Assignment、Claim、REPORT 和终态 SQLite。跨父级范围的 Scoping 派发及用户排除设备的锚点由生产准入拒绝。

## 可复查的执行

- `test_empty_query_reuse_then_fresh_observation_and_structure_reset_progress` 中，空路径与空设备列表均未产生结构进展。相同参数的空设备列表在执行时复用。随后同轮新观察使投影校验拒绝旧结果，下一轮仍允许模型消费新原文并提交结构。再次查询执行实际后端并找到新增设备。Trace 记录纯空查询 `INCREMENT`，新观察及实际交付和提交分别 `RESET`。
- `test_two_unseeded_mechanisms_are_independently_investigated_and_recoverable` 保存两条真实 Assignment、两份独立 REPORT 及 GDA 自身的锚点 Receipt。完整结果采用两个 REPORT。部分结果采用一份并保留另一通道的未决影响。
- `test_latest_successful_q1_archived_cognition_replays_through_production` 读取 `20261209-005213-Q1` 的 SDK、SQLite 和原文档案。相同语句、生产者角色及版本唯一对应时重绑 Claim 引用。回放走 29 次 SDK Mock 请求及 10 次原文读取，保留历史完整 RCA、REPORT 交付、采用和终态恢复。回放不改写历史档案。

测试入口为 `scripts/run_r1_guarded_regression.py`。最终 R1 联合为 18 passed，S5/S6 定向为 13 passed，全量为 1345 passed、1 skipped。三批退出码均为 0，External HTTP attempts 0，真实 Provider 请求 0，成本 USD 0。精确命令和日志路径见综合报告。回放的固定动作不能用于估算真实调查调用次数的变化。

首次全量复核发现三个兼容断点。提交观察的进展信用现要求实际观察身份，结构授权测试更新了模型库存与可信库存的边界断言，GDA Prompt 对合法跨跳读的措辞也完成了归档审计复核。最终全量结果已覆盖修订。
