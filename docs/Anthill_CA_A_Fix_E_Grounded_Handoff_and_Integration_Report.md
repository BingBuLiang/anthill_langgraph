# CA-A Fix-E · 有依据的交接与联合验收

Scoping v19 将已报属性、候选解释、已建立结构和未决边界融入原交接 Prompt。已报下一跳只建立本端路由认识。邻居缓存、同网段和虚拟 MAC 可用于选取下一步调查，远端所有权、物理邻接和转发各自需要材料。实际只交接轮从 Host 读取停止原因及余额。

## 联合生产链验收

| 验收 | 生产 SDK 行为和持久化结果 |
| --- | --- |
| E-T01 | `test_ca_a_archived_negative_prefix_reaches_production_wire[run-01-3]` 复用历史端点与空查询，Mock 在 47 台设备的合法目录中选择尚未调查的 AGG。新的真实归档路由回显使 `InLoop0` 和相应本地路由线索落库，拓扑仍无跨设备边。 |
| E-T02 | `test_q37_attested_vrp_and_wide_tables_with_exact_sources` 在空拓扑查询 `10.1.110.253`，随后读取真实 CORE 接口表，再用相同查询得到有精确来源的 `Vlanif110` 候选。第二次查询实际执行，参数摘要相同。 |
| E-T03 | `test_scoping_refines_an_address_from_delivered_material_after_empty_query` 根据已交付未知格式原文补接口，随后查询成功。`test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance` 验证 `NEIGHBOR_REPORTED`、来源和共享图消费。 |
| E-T04 | 两份 AGG 宽表各 20,589 B 完整归档。初始各投影 4,096 B。定点恢复表尾 80 B，其余未见区间无 Receipt。 |
| E-T05 | CA-A 三份终末回放的 NO_PROGRESS、余额、端点合法原文及当前查询反馈进入 `handoff` 请求。SQLite 可读取合法 PARTIAL 和独立 Host 触发器。Run 02 的刻意矛盾摘要验证 Host 执行事实优先。 |
| E-T06 | Run 02、03 的受控前缀无需额外物理读取即交接两个端点及未知边界，局部路径仍开放。 |
| E-T07 | 历史前缀与所有受控分支按实际预算调度。最长分支使用八次模型调用并保留交接。 |
| E-T08 | CA-A 定向、R1/R2/R2-Closure 和分阶段验收覆盖来源、授权、事务、恢复与下游 GDA/HVA 安全。 |

实录前缀来自历史 SDK/SQLite/HTTP 归档。后续动作由 Mock 控制。补图和 VPN/地址族的独立正反例使用合成数据，未作为真实 Agent 行为解读。

## 公共消费者兼容

全量首轮发现共享 `EvidenceAccess.select_working_set` 的终末参数也由 HVA 收尾调用，导致其收到原先会折叠的旧正文。Fix-E 恢复原终末参数合同，仅由 Scoping 请求有界交接预览。原角色测试还发现 Prompt 改写遗漏了配置成员关系的显式区分，已恢复该约束。修正后的联合定向批次 81 项通过，新增持久化与终止摘要断言 8 项通过。

## 修改与验证

**REPLACE** Scoping v19 Prompt 和 Scoping 交接选材调用，Host 与共享工作台仍使用同一提交和交付权威。**RETAIN** HVA 终止行为、现有关系目录、权限预算和自由描述字段。**DEFER** 通用候选下一跳关系结构及真实节省幅度。生产代码、角色配置及 Prompt 增加 22 行、删除 14 行，测试增加 39 行、删除 8 行，另同步 `AGENTS.md`。

免费 CLI 预检实际走 `scripts/run_ctbench.py --question 37 --scoping-only --archive-sdk`，以历史回显和两次 Mock SDK 调用保存了带来源的 PARTIAL。HTTPX2 保护通过模拟发送验证初始化、GDA、HVA 和第九个 Scoping 请求均被阻断。受保护的测试批次记录真实网络请求 0 次，费用 USD 0。下一轮三份独立运行配置已准备，真实模型自主调查、交接判断与原文成本仍待授权验收。
