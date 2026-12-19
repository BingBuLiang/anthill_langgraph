# Anthill Diagnostic Ledger W2 独立验收

## 一、基线和 W2-A 核查

开始于干净的 codex/diagnostic-ledger-w0-w1，HEAD 为 60242c73，含 eb4633d5、d635abe3 及已跟踪的 W1 报告。git branch --contains d635abe3 当时仅列出该分支，故从它新建 codex/diagnostic-ledger-w2。核对根 AGENTS.md、Ledger v1.0、Workflow v1.0、Architecture v1.1 和 W1 验收报告。

|消费者|结论|生产路径与适配|
|---|---|---|
|角色与工具|需最小修改|agents/registry.AgentRoleRegistry 加载 definitions/diagnosis.toml，agents/models.AgentBlueprint.configuration_fingerprint 对包含 tag 的有效配置取摘要。host/executor.runtime_hooks 已注册 record_claims，host/tools.register_tool 同源生成参数与解析器。loop._turn 按 tag、policy.authorize 和 select_tools 生成菜单。仅 GDA 加 tag 并裁掉未授权操作。|
|提交与归属|部分需修改|dispatch.dispatch 从持久化 turn 取 actor，检查状态、权限并在 savepoint 调用。reasoning/tools.write_cognition → commit_cognition 按实例构造 Producer，load_task_graph 按 task_id 读图。policy 原先未单独限制这个 tag。增加角色检查，回调另核对操作。|
|Claim 与关系|需最小修改|reasoning/proposals.RecordClaims 允许 claims[].revise、name、sources、supports/refutes 和顶层 relations，来源可空。compile_cognition 将 sources 编译为 GROUNDS。reasoning/cognition.stage_cognition 已允许两个角色，直接开放会额外允许 GDA 写显式与方向关系。GDA 仅走有源 claims，自有修订沿用原机制。保留 record_hypotheses、revise_hypothesis 的来源边及 retract_relation 的实例所有权。HVA 独立 Claim 原本就合法。|
|来源与作者|已满足基础要求|host/history.material_delivered、delivery_receipt 与 evidence/sources.material 检查回执、归档和当前性。bind_delivered_version、stage_cognition 和 EpistemicState.record_cognition 复核精确版本及原作者。tools.recover_cognition 复核 turn、生产者与来源。W09 须额外阻止无来源和仅局部循环的输入。|
|通信|已有机制满足，补描述|communication/messages 和 tools.send、_request、_report，host/policy.message_pins 负责请求、路由与引用。REQUEST.references 限 E，targets 为拓扑，验证委托一个精确 H，Scoping 可按拓扑问题受托。INFORM 允许说明或可披露 E、拓扑、C/H，活动 HVA 发给原请求者。REPORT 按 request_id 回复；Scoping 使用拓扑或说明。入队不产生模型回执。|
|独立验证|已满足|history.formal_request 核对双方角色、任务、稳定绑定和已接受动作。report_authority.validate_report 核对活动请求、实际交付、精确 H、当前 C 和来源闭包，history.formal_reports 核查正式闭合。认证不读取 record_claims tag。允许共享已交付的 Claim，原生产者的来源回执由 case/provenance.response_sources 核查。|
|结果与结案|已满足|case/tools.submit_result → host/results.propose_result、_result_binder → current_reports、require_selected_reports、active_refutations、bind_location。完整 RCA 要求当前精确版本、已交付且有来源的 FULL_MECHANISM / SUPPORTED 正式报告，另查反证、位置及设备。dispatch._finish → admit_finish、_revalidate 再绑定。无账本门槛。|

无需改动通信字段、Graph 存储、独立准入或跨作者权限，无需提交架构冲突决策。

修改前执行 `.venv/bin/python -m pytest -q -rsf`，1425 通过、22 失败、31 跳过，与 W1 失败与跳过清单逐行一致。
