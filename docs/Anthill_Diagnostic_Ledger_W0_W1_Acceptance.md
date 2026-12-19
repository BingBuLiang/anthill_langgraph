# Anthill Diagnostic Ledger W0–W1 独立验收

## 一、W0 基线与源码适配

从干净的本地 feat/repair（00919bbdd22594c5a329bf18e60b3013e74b9bbb，领先 origin/feat/repair 27 个提交）新建 codex/diagnostic-ledger-w0-w1。未回退、推送或合并。三个本地设计文件均可读，分别为 Ledger v1.0（447 行）、Workflow v1.0（619 行）、Architecture v1.1（1477 行）。docs/.gitignore 忽略这些设计原文，本次仅纳入验收报告。

历史包含 P1–P3 验收 0fcbf474、R1–R7 验收 2b2e7d41、工具说明合并 95a104f8、Evidence 驻留解耦合并 83fe1206、R8 公开身份投影 b151946c 及其报告。Evidence 选择与原观测驻留分离，Context v0.2 仍按实例记录真实交付、历史与恢复，公开角色不替代实例所有权。

|生产消费者|核查结果与最小改动|
|---|---|
|任务与负责人|没有独立 DiagnosticTask 类。DomainTransaction.tasks 读取 diagnostic_tasks 的 (case_id, task_id, scope)，instances.task_id 绑定实例。dispatch.start 直接启动 GDA 时创建 T0，Scoping 可通过 INFORM 提前创建空 T0。根任务以 execution 的实际 owner 加实例角色、任务为准，不能把用于回放的 root_task_actor 当授权。非根任务沿用通信寻址的任务内唯一 GDA 约束，歧义拒绝。|
|移交|dispatch → communication.tools.send → policy.handoff_pins 选取有权交付的版本引用，经 receive、accept_handoff、invoke 后 set_task_scope、transfer_owner、消息入队。scope 是 pins，源码没有统一设备集合解析器。仅从成功移交选中的节点和边端点确定设备，接口仅采用可核实的显式归属，未知留空。整个过程共享 action 的事务与保存点。|
|授权范围|scope 不是 CLI 白名单。沿用 context.cognition 的拓扑节点 ID 与 TaskContract.readable_devices 大写匹配规则。登记使用 source_lookup 过滤后的当前拓扑，不修改读取权限、故障归属或 scope。|
|工具|AgentRoleRegistry 从 definitions/*.toml 生成带指纹的 Blueprint。仅 diagnosis.toml 增加 update_ledger。host.executor.runtime_hooks → host.tools.register_tool 生成 Schema 与 TypeAdapter。loop._turn 按 tag 和 policy.menu 过滤，dispatch 按持久化 turn 再查 policy.dispatch 并在保存点中调用。Scoping 保留拓扑写，HVA 保留 record_claims，GDA 保留假设、关系撤回与结果写，无 record_claims。|
|知识|host.history.material_delivered 校验本实例回执，E 还需 raw_spans 和 evidence.sources.material 当前可用。reasoning.graph.load_task_graph 限定本任务，核对当前精确版本。policy.resolve 允许部分待收消息且 statement_at 可读历史，单用它不够。REQUEST.references 为 E，HVA REPORT.references 为合规 Claim，coverage 仍为 FULL_MECHANISM 或 PARTIAL。|
|持久化|新增轻量 case/ledger.py 和 DomainTransaction 方法，沿用 SQLite、action journal、dispatch 已提交前缀及恢复。sqlite_schema 33 → 34，两个条件唯一索引。_schema_version 对非当前版本拒开，旧库按 D07 用原版本归档查看或续跑，不迁移、不回填。|
|后续消费者|context.projection.project_context、context.cognition、checkpoint 和 history 仍负责投影与交付。case.tools.submit_result、host.results.propose_result 和 dispatch._finish 保持原准入。W1 不改投影、提示词、通信知识授权或结案。|

未发现需要突破现有事务、权限或恢复契约的冲突。

基线执行 `.venv/bin/python -m pytest -q -rsf`，1412 通过、22 失败、31 跳过。回归按用例名与跳过原因对照。
