# Anthill R8 · Agent 公开身份投影验收

**结论**　指定与扩展离线测试共 214 项通过，0 失败，0 跳过。直接在 `feat/repair` 实施，基线 `83fe1206`，代码及测试提交 `b151946c`。本轮仅处理 Result 冲突中的关系所有者。

## 1. 原因与处理

`host/results.py:160–181` 检出当前假设版本的有效 REFUTES。已交付关系携带内部 owner，未交付关系只给 withheld。`host/dispatch.py:261–295` 经 `case/tools.py` 的 result_reference 与 result_rejection 将冲突写入 detail 和 result.errors。原先两处均直达工具消息。

现在保留内部 owner，在构造已交付冲突时从 edge.producer.role 同时取得 owner_role，不查实例表。公开出口 `context/history.py:_public_action` 对两份冲突调用 `case/tools.py:public_result_issue`，仅在副本中将 owner 替换为 owned_by_you。普通工具历史和交互回忆共用此出口。当前工作区按实例读取本人的动作，比较的是原始 owner 与该动作 actor 的精确句柄。旧记录缺角色时省略 owner_role，仍按句柄比较。不向 withheld 或独立 REPORT 冲突补充身份。

## 2. 实际 SDK 对照

同版本复核场景中，GDA 提交 save_diagnosis 后收到 RCA_CONTESTED_MECHANISM。下列摘录省略两侧相同的动态 source 与 target 版本引用，测试逐字核对二者。

整改前

```json
{"relation_ref":"rel:2","relation":"REFUTES","owner":"A2"}
```

整改后

```json
{"relation_ref":"rel:2","relation":"REFUTES","owner_role":"diagnosis.verifier","owned_by_you":false}
```

收到的建议为 “Review the active REFUTES relations and their sources. Only the creator can retract an incorrect relation. Preserve valid counterevidence and describe unresolved disputes.” 无按角色定位特定创建者的指令。下一轮 SDK 工具消息的 detail 和 result.errors 均已检查。授权路由所需的消息身份不在此次隐藏范围内。

## 3. 权限及验证

|验收|证据与结果|
|---|---|
|T1、T5、T8|test_owner_reassessment_same_version 在实际离线 SDK 请求中核对角色、非本人所有、rel:2、来源及目标，检查整条目标工具消息无创建者句柄。|
|T2、T7|test_conflict_projection_uses_exact_actor_and_preserves_legacy_visibility 用构造的历史记录验证本人为 true、同角色异实例为 false、缺角色不猜测。另在 Case 完成后只读重开 SQLite，核对实际冲突投影及原始 owner。本人标记用投影层测试，未新增 HVA 提交 Result 的权限。|
|T3、T6|test_same_role_does_not_grant_relation_ownership 使用两个独立 HVA。Q2 实例可见 Q1 实例的 rel:1，撤回仍报 RELATION_OWNER_REQUIRED。未知 rel:999 报 RELATION_NOT_FOUND。恢复后原关系仍活跃，无撤回事件。未交付反证仍阻止结案且仅给 withheld。|
|T4、T9|GDA 撤回被拒，原 HVA 独立复核后撤回返回 RETRACTED，再次调用为 UNCHANGED。事件 actor 等于恢复后 producer.instance_handle。错误报告引用仍拒绝，合法复核后才可保存、结案。独立 REFUTED REPORT 保持原冲突字段。|

未改 `reasoning/tools.py` 的撤回实现、Graph 所有权及版本、Result 准入、实例注册及生命周期、请求绑定、Context 权限和容量规则、工具 Schema 或 Prompt。未改写旧事件。未使用付费模型、真实设备或实施 Diagnostic Ledger。

## 4. 离线回归与变更统计

- 指定五模块 test_interaction_correction、test_result_feedback、test_tool_corrections、test_communication_v2、test_runtime_evaluation，基线 51 项通过，更新后 53 项通过。
- 扩展 test_independent_evaluation、test_task_graph_runtime、test_hva_runtime 及 Context v02、second_pass、third_pass、fourth_pass 共 161 项通过。未重跑全仓，不对历史失败作新结论。

|文件|新增|删除|
|---|---:|---:|
|src/anthill/host/results.py|4|2|
|src/anthill/case/tools.py|13|0|
|src/anthill/context/history.py|10|0|
|tests/integration/test_interaction_correction.py|86|3|
|代码和测试合计|113|5|
|docs/Anthill_R8_Public_Identity_Projection_Acceptance.md|52|0|
