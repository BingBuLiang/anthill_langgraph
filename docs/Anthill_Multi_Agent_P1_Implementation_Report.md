# Anthill 多 Agent 对象运行时与 Workspace 隔离 · P1 实施报告

## 交付范围

本阶段以 P0 对应的 `feat/repair` 提交 `f576e89bd552a9bf1acad9fd9f93564ef238e76e` 为起点。分支创建前工作区干净。基线标签为 `multi-agent-runtime-p0-baseline`，工作分支为 `feat/multi-agent-runtime`。本地验收标签 `multi-agent-runtime-p1-accepted` 标记本次离线对照结果，保留以下基线例外，阶段推进仍需用户确认。

P1 仅启用根任务和原有单验证者路由。SQLite 能记录同角色多个实例。生产策略尚未按假设分配多个 HVA，也未启用单 HVA 活动请求队列。未开展多 GDA 分解、图合并、真实诊断、远端推送或分支合并。

## 实施与复核

下表路径相对 `src/anthill/`。完整文件清单可用 `git diff --name-status multi-agent-runtime-p0-baseline multi-agent-runtime-p1-accepted` 复核。

| 批次 | 文件 | 实施结果 |
| --- | --- | --- |
| P1.1-A/B | `infrastructure/storage/sqlite_schema.py`、`sqlite_store.py`，`host/instances.py` | v30 升至 v31。Case 内分配 A1、A2 等实例 ID。owner、消息双方、请求关系、模型轮次和收件箱引用实例主键。diagnostic_tasks 持久化任务与范围。带委托的 HVA 按 Case、Task、假设 ID 条件唯一，拒绝带版本的绑定键。 |
| P1.2-A | `host/dispatch.py`、`loop.py`、`policy.py`、`executor.py`、`history.py`、`report_authority.py`、`results.py`，`communication/tools.py` | 通过实例的 capability 定位 Blueprint、权限和指纹。Root 转移及结案校验使用实例 ID。角色寻址遇到多个匹配者拒绝猜测，REPORT 和取消沿原请求双方路由。保留完整意图去重、精确版本与实例 FIFO。 |
| P1.2-B | `host/loop.py`、`dispatch.py` | 非 Root 检查点无效、输入容量不足、模型终止性失败、工具内部错误终止该实例。被委托请求失败闭合，主动发出的请求取消。工具失败动作与闭合在同一事务。普通参数拒绝仍可纠正。Case 预算耗尽、越计费、全局截止和取消由 owner 终止全局。 |
| P1.3-A | `context/history.py`、`projection.py`、`recall.py`、`cognition.py`，`host/instances.py` | 从 SQLite 重建轻量 Agent 和 Workspace。历史、收件、材料回执、已计费字节、驻留和折叠记录按实例读取。沿原网关传递 initiator。保留 Context v0.2 和 Case 预算账本。 |
| P1.3-B | `reasoning/graph.py`、`tools.py`、`investigation.py`，`infrastructure/diagnosis_graph_export.py`、`agent_trajectory.py`，`trace_replay/runtime.py` | 认知提交与关系撤回在事件中记录 task_id。生产读取统一经 load_task_graph，含历史前缀、结果准入、恢复与导出。重放要求显式任务，拒绝无归属事件。轨迹区分实例、角色和任务。 |

### 对运行行为有影响的选择

- 直接启动 GDA 时建立 T0。Scoping 无推理任务。为保留交接前向 GDA 发送 INFORM 的能力，该路径可提前创建空范围 T0。HANDOFF 原子写入选定引用并转移 owner。Scoping 可按收件记录回查明确披露的精确 Claim 和证据索引，不投影整个任务图，也不继承原文交付。
- 首个有效验证 REQUEST 可创建本阶段的单一 HVA，该实例尚不按假设绑定。INFORM 不创建 HVA。已终止实例保留，后续请求返回 TARGET_UNAVAILABLE。跨实例 Claim 和关系修改仍受原作者限制。
- 角色定义、Prompt、工具入参保持原样。模型无需补填 agent_id 或 task_id。原先按角色索引实例的外部消费者需使用实例 ID，并从记录获取角色。
- 旧库用原版本归档读取。v31 拒绝直接续跑旧库，不转换旧数据。新 Case 应使用新数据库路径。

## 离线验收

基线使用独立的 Git 归档和对应源码路径，复用同一虚拟环境与本地归档材料。对比 pytest 失败用例 ID 和失败位置，未删除测试、修改 Prompt 或放宽断言。专项与全量有重叠，不能累加。

| 范围 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| 基线 P1 专项 | 237 | 6 | 3 |
| P1 专项含新增实例测试 | 248 | 6 | 3 |
| 基线全量 | 1301 | 22 | 31 |
| P1 全量 | 1313 | 22 | 31 |

全量运行后，单独修正了 CTBench 测试中仍将 role 与 actor 直接比较的断言。现在分别校验实例 ID、注册角色和任务。复跑整个 test_ctbench_runner.py 得到 4 通过、1 失败，唯一失败回到基线的 SVG 断言。全量计数不变，生产代码未再变动。

新增 12 项由实例门槛 8 项、v30 旧库保护 3 项和任务图重放隔离 1 项组成。另在现有测试中加强了交接前后重启、唯一 owner、T0 归属、观测 initiator 和轨迹断言。恢复用例覆盖跨进程重开、未完成轮次、终态清理与预算。新增实例测试覆盖同 Blueprint、绑定唯一、指纹不符拒绝、同角色私有历史和收件箱、回执及重复计费、检查点、非 Root 保存拒绝、局部失败后 Root 弃权结案、全局预算及截止。

### 基线失败与跳过

| 失败位置 | 数量 | 对照结果 |
| --- | ---: | --- |
| `test_diagnosis_closure.py::test_saved_faults_on_wire_and_at_exit[multi]` | 1 | 已指定的 GDA Prompt 文本断言，保持原样。 |
| `test_agent_roles.py` | 5 | 专项既有角色 Prompt 断言。 |
| `test_context_baseline.py::test_shared_graph_beyond_assignment_without_raw_delivery` | 1 | 专项既有失败。GDA 尝试调用其工具集未授予的 record_claims，预期 GROUNDS，实际为空。未扩权。 |
| `test_k5_b_prompt_wire.py`、`test_scoping_topology_discovery_feedback.py` | 2 | Scoping 文本断言。 |
| `test_function_calling_convergence.py` | 6 | 三项旧 v25 SQLite 归档，三项 SaveDiagnosis 历史来源字段校验。 |
| `test_trace_replay.py` | 3 | v25 SQLite 归档被版本检查拒绝。 |
| `test_q1_context_retention.py`、`test_q1_interaction_contract.py` | 3 | 认知节点数、原文窗口长度和工具回执断言。 |
| `test_ctbench_runner.py` | 1 | HTML 导出含 SVG，原测试要求不含 SVG。 |

专项 3 项跳过均缺 ANTHILL_TRACE_ROOT。全量 31 项中，28 项缺本地归档、私有证据或对应环境变量，3 项缺 Playwright。未验证这些材料依赖的场景。旧 Schema 的拒绝错误中目标版本由 30 更新为 31。

### 复核命令

在仓库根目录以 zsh 或 bash 执行。基线复测时去掉新增的 agent_instances 文件，并确保子进程指向基线 src。

```bash
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short -rfEs tests/diagnosis/test_agent_roles.py tests/unit/test_sqlite_domain_store.py tests/integration/test_{agent_instances,communication_runtime,runtime_case_entry,context_v02,context_baseline,context_second_pass,context_third_pass,context_fourth_pass,interaction_history_completion,interaction_c0_native_wire,provider_capacity,evidence_lifecycle}.py
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short -rfEs
```

当前验收口径为离线无新增失败。以上遗留失败和未验证场景仍需独立处理。P1 在此停止。
