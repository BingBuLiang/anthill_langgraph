# P3 任务级推理图与多实例验收

以 P2 提交 `e3244129` 为起点，阶段标签为 `multi-agent-runtime-p3-accepted`。保留原生产入口。第二个 GDA 及 T1 只在离线测试中通过同一工厂预置，任务分解策略未启用。

## 源码调整

| 模块 | 变化 |
| --- | --- |
| infrastructure/storage | SQLite v33 为认知提交及关系撤回建立任务分区索引，按 Case、Task、事件序号读取。保存的 Result 增加任务归属，按任务与作者限定内容去重，引用编号仍在 Case 内唯一。拒绝空任务 ID 及 Scoping 绑定任务。 |
| reasoning/graph.py、tools.py | EpistemicState 构造要求 task_id，load_task_graph 由实例定位任务，核对生产者角色、实例归属及历史前缀。恢复遍历全部有实例的任务，逐图核对工具调用、生产者和原始交付依据。跨任务错放事件触发拒绝。 |
| context、host | 统一按任务定位引用和反馈。Scoping 仅可回查明确披露的精确内容。验收报告和结果重验检查接收实例、任务及版本。普通 GDA 无法行使 Root 权限。支持具备保存权限的声明式测试角色建立根任务。 |
| infrastructure/diagnosis_graph_export.py、trace_replay | 终态导出只取根任务图及相应验证报告。回放在实例视角筛选请求，事件按任务标记认知变化，处理撤回，当前任务与请求前快照分别按任务过滤，事实池保持全 Case 视角。 |

## 双任务轨迹

`tests/integration/test_task_graph_runtime.py` 通过生产 run_case、AgentRoleRegistry、create_agent、SDK 传输模拟、真实工具和 SQLite 验证以下执行。人为注入的只有第二任务初始化、输入压力及中断时点。

| Task | GDA | 消息与 HVA | 认知提交 | 模型轮次 |
| --- | --- | --- | ---: | --- |
| T0 | A1，Root | Q1 → A3，Q2 → A4 | 3 | 5 + 3 + 3 |
| T1 | A2 | Q3 → A5，Q4 → A6 | 3 | 4 + 3 + 3 |

两个任务分别建立 H1、H2、C1、C2。六个实例从同一个 E1 取得独立回执，共用 Case 账本，计入 21 次调用。Q1 受托实例折叠 E1 后，其他三个验证者的检查点不变。四项请求均开放时重开数据库，校验并恢复两个图，INFORM、REPORT 分别回原 GDA。跨任务验证请求、召回和报告引用被拒绝，修改同任务其他作者的 Claim 与撤回其关系均被拒绝。A2 结案被拒绝，A1 保存 R1 并正式结案。六实例 DONE，无开放请求。SQLite 外键检查无异常，完整性检查返回 ok。

另测两个任务同时使用相同完整假设 ID 的独立绑定与错放事件拒绝，以及交接后验证者向原 Scoping 求证并经原请求返回。未增加模型需要填写的身份字段。

## 验收结果

- 最终定向回归 432 通过、0 失败、5 跳过。缺少 ANTHILL_TRACE_ROOT 及私有 Q37 证据。
- 阶段全量 1328 通过、22 失败、31 跳过，失败与 P0 基线一致。随后增加了 Scoping 回访用例及回放视角修复，已复测专项。最终全仓结果见综合验收报告。
- 回放、CTBench 与入口专项 23 通过、4 项基线失败、9 跳过。3 项旧 v25 数据库、1 项 HTML SVG 断言失败。另用本地无头 Chrome 渲染双任务生成物，六个实例可区分，T0、T1 各展示两个假设、两个 Claim、两条关系及对应任务的请求前快照。
- 原 Prompt、Context v0.2 容量与折叠决策、事实池生命周期、独立验证和生产任务数量保持原约束。版本升级按 D07 使用新库，未迁移用户旧数据。

```bash
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short -rfEs tests/integration/test_{agent_instances,hva_runtime,communication_runtime,communication_v2,agent_tool_interface_consolidation,interaction_history_completion,request_idempotency,runtime_case_entry,runtime_evaluation,interaction_correction,evidence_lifecycle,context_v02}.py tests/unit/test_{sqlite_domain_store,independent_evaluation}.py tests/reasoning/test_graph.py tests/integration/test_{task_graph_runtime,p2_material_visibility,configuration_fault_anchor,scoping_handoff,context_second_pass,context_third_pass,context_fourth_pass,structured_openai_history}.py tests/unit/test_{context_knowledge,cognition_interface_proposals}.py
```

本阶段按无新增回归口径通过，进入综合离线验收。
