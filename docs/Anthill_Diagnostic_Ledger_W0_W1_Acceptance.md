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

## 二、W1 核心与持久化

W0 提交 `eb4633d5`，W1 代码及测试提交 `d635abe3`。入口为 `src/anthill/case/ledger.py`。每个 DiagnosticTask 的空账本由该任务下零行表示。与 diagnostic_tasks 的复合外键为 (case_id, task_id)，账本不保存写入者身份。SQLite 是唯一当前状态来源。

|层级|条件唯一索引|
|---|---|
|设备|ledger_device 覆盖 (case_id, task_id, device)，仅 feature IS NULL|
|功能|ledger_feature 覆盖 (case_id, task_id, device, feature)，仅 feature IS NOT NULL|

device 去首尾空白并转大写。feature 必须显式传入，null 表示设备，否则只去首尾空白并拒绝空串。NAT、nat 和地址转换分别保留。status 由 Literal 及 SQLite CHECK 约束。

|状态|调查含义|
|---|---|
|PENDING|已识别，尚未充分调查|
|INVESTIGATING|正在分析或安排验证|
|INVESTIGATED|按当前认识已充分分析，可确认异常也可排除异常|
|UNRESOLVED|已调查，关键条件仍无法核实|
|IRRELEVANT|当前判断与原始故障无关|

五个字段之外的输入被拒绝。先校验整批、规范键去重并核实所有新引用，再在现有 dispatch 保存点内补设备并 upsert。新条目默认 refs=[]、note=""。依照 model_fields_set 将省略项绑定为 SQL NULL，仅在更新时保留旧值。显式空值清空，非空值完整替换。输入 null 仅允许用于 feature。重复内容通过 SQL WHERE 跳过。entries_changed 包含补齐的设备行。没有状态顺序限制。

以下是 test_handoff_batch_and_replay 所用离线 OpenAI SDK 经 httpx.MockTransport 捕获的完整工具对象，保留实际字段约束及描述。

```json
{
  "type": "function",
  "function": {
    "name": "update_ledger",
    "description": "Record or update task-relevant device and network-feature investigation progress\nin one batch.\nUse feature=null for device-level progress.\nStatus represents investigation coverage, not a fault verdict.\nReuse existing feature names, include only relevant candidates, and reopen an item when\nnew evidence changes your understanding.",
    "parameters": {
      "$defs": {
        "LedgerEntry": {
          "additionalProperties": false,
          "properties": {
            "device": {
              "description": "Authorized topology device ID.",
              "type": "string"
            },
            "feature": {
              "anyOf": [
                {
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "description": "Nonblank feature name, or null for the device."
            },
            "status": {
              "description": "Current investigation coverage.",
              "enum": [
                "PENDING",
                "INVESTIGATING",
                "INVESTIGATED",
                "UNRESOLVED",
                "IRRELEVANT"
              ],
              "type": "string"
            },
            "refs": {
              "description": "Replace with delivered Evidence IDs or exact current Claim/Hypothesis version_refs. Omit to retain, use [] to clear.",
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            "note": {
              "description": "Replace the note. Omit to retain, use '' to clear.",
              "type": "string"
            }
          },
          "required": [
            "device",
            "feature",
            "status"
          ],
          "type": "object"
        }
      },
      "additionalProperties": false,
      "properties": {
        "items": {
          "description": "Atomic batch. Include each device and feature pair only once.",
          "items": {
            "$ref": "#/$defs/LedgerEntry"
          },
          "minItems": 1,
          "type": "array"
        }
      },
      "required": [
        "items"
      ],
      "type": "object"
    }
  }
}
```

## 三、初始化与权限

- Scoping 的 HANDOFF 只使用 handoff_pins 筛选后进入消息的 references。初始化与 scope、责任转移、消息持久化及入队同事务。目标接收是 Host 准入，模型真正看到知识仍须另有交付回执。拒绝或入队失败不保留账本变化。
- 设备节点以可读 ID 定位，关系取可读设备端点。开放属性图没有标准接口归属协议。本次对单独选中的 interface 节点仅在完整节点版本与获准 pin 匹配时采用唯一明确的 device 属性。若仅提交接口间边，端点 ID 又不是可读设备 ID，不按名称猜所属设备。缺失、歧义、仅有 E 或强制空范围不虚构设备。
- INFORM 预建的 T0 为空，移交前 GDA 无账本工具。初始化使用 ON CONFLICT DO NOTHING。原有契约禁止已卸任的 Scoping 再移交，测试以同一批 pins 重入初始化、已提交动作重放和事务中断重试核查幂等性。
- 写入由实际 turn 的 actor 决定。菜单、dispatch 和工具回调检查任务负责人。T0 只认当前根 GDA，非根任务依实例的 task_id 和唯一未终止 GDA 确定，多个候选拒写。无模型指定任务的入口，不要求搬迁条目。非根任务仅在测试中手动建立。
- 合法新增功能补齐缺失的 PENDING 设备，不碰已有状态。显式设备与功能同批时跳过补齐，与输入顺序无关。新增候选可超出初始移交范围，限于可读且当前授权拓扑可解析的设备。HVA 在 D 未登记时可依法读取 D，读取和 REPORT 不新增 D。
- refs 仅接受本实例实际接收且当前可用的 E ID、当前任务精确的 Claim 或 Hypothesis version_ref。E 复用 evidence_source 的权限、epoch 和归档检查。图引用比较当前对象的完整版本串，不接受通信短名代替精确版本。已有引用失效后省略 refs 会保留原关联，重新提交旧版本被拒绝。没有创建论证边或更改知识权限。
- 日志沿用持久化 turn 与 action。恢复用原提交前缀，重开直接读行。Schema 33 在读写和只读打开时都会被拒绝，测试逐字节核对旧文件未变，另有 WAL 旧版用例。历史实验须使用相应旧版程序。

## 四、实际离线执行

可复跑 `.venv/bin/python -m pytest -q tests/integration/test_diagnostic_ledger.py`。以下为独立临时库的 SDK 请求、动作回执和数据库读回，省去内部实例和 turn 标识。

**scope.db** 的可读设备为 A–E，另放入不可读节点 X 和一个接口。HANDOFF(A, B, C) 后，首轮 GDA 调用前只有以下三行。另一组输入为 e1、port、unknown，e1 连接 A 和 B，port 明确归属 C，unknown 被排除，得到相同范围。

```json
[
  {"device":"A","feature":null,"status":"PENDING","refs":[],"note":""},
  {"device":"B","feature":null,"status":"PENDING","refs":[],"note":""},
  {"device":"C","feature":null,"status":"PENDING","refs":[],"note":""}
]
```

GDA 在一个调用中登记三个候选。

```json
{"items":[
  {"device":"B","feature":"NAT","status":"PENDING"},
  {"device":"B","feature":"Routing","status":"PENDING"},
  {"device":"B","feature":"PBR","status":"PENDING"}
]}
```

实际返回为 `{"entries_changed":3,"status":"UPDATED"}`，原样再次提交返回 `{"entries_changed":0,"status":"UNCHANGED"}`。GDA 再显式将 B 设备级改为 INVESTIGATED 并填写 done。重复初始化和重放首个动作后，重新打开数据库查得下表。设备状态与功能状态互不推导。

|device|feature|status|refs|note|
|---|---|---|---|---|
|A|null|PENDING|[]|""|
|B|null|INVESTIGATED|[]|done|
|B|NAT|PENDING|[]|""|
|B|PBR|PENDING|[]|""|
|B|Routing|PENDING|[]|""|
|C|null|PENDING|[]|""|

**edits.db** 初始只有 B。先提交 D/NAT 和 d/" NAT "，收到 REJECTED、LEDGER_DUPLICATE、items[1].feature。合法首项搭配 X 返回 DEVICE_OUTSIDE_SCOPE、items[1].device。非法证据返回 REFERENCE_NOT_CURRENT_OR_DELIVERED、items[1].refs[0]。十批拒绝后仍只有 B，未补 D。后续显式将 D/NAT 从 INVESTIGATED 重开为 PENDING，D 设备级仍为 IRRELEVANT。

**restart.db** 首个动作已提交后中断，重新打开并 recover。第二动作尝试修改 B 和新增 D/NAT，已补设备并完成一行写入后注入异常。日志为 EXECUTED、FAILED，数据库仅留 `{"device":"B","feature":null,"status":"UNRESOLVED","refs":[],"note":"open"}`。独立的 transfer.db 在 HANDOFF 入队后中断，回滚后 T0 和账本均为空，恢复仅有一次成功移交。

## 五、测试与回归

全部使用本地离线环境、MockTransport、模拟 CLI 回显和临时 SQLite，未调用付费模型或真实设备。各分组有重叠，不累加。

|范围|通过|失败|跳过|
|---|---:|---:|---:|
|00919bbd 全仓|1412|22|31|
|W1 专项 test_diagnostic_ledger.py|10|0|0|
|W1 专项加 test_sqlite_domain_store、test_tool_corrections、test_evidence_residency|106|0|0|
|test_task_graph_runtime、test_hva_runtime、test_communication_v2、test_topology_proposal_tools、test_context_v02 及第二至第四轮、test_result_feedback、test_independent_evaluation|173|0|0|
|d635abe3 全仓|1425|22|31|

两次全仓均执行 `.venv/bin/python -m pytest -q -rsf`。FAILED、SKIPPED 逐行相同。忽略内存地址、随机图对象 ID 和预期 Schema 版本从 33 到 34 的变化后，106 行 pytest 错误正文一致。新增模块和专项测试通过 Ruff、Pyright。

|验收项|生产路径检查|
|---|---|
|L01、L02、L04、L12|handoff_batch_and_replay 两组、inform_before_transfer_and_denied_scope、forced_empty_transfer、handoff_enqueue_failure_rolls_back_task_and_ledger。直接 SQL 重复插入 null 和 NAT 都触发 UNIQUE。|
|L03、L04、L08、L09|批量登记、重复请求、拒绝路径、跨状态重开、两个输入顺序、自动补设备、不同自然语言名称独立。见 atomic_rejections_and_reopening 及 scope.db。|
|L05、L07、L10|wire_authority_and_knowledge 中 HVA 读 D、登记 E1、记录 Claim、提交 SUPPORTED/PARTIAL，GDA 收到 REPORT 时仍只有 B/PENDING。拒绝同轮尚未交付的 E2 和外任务 Claim。保存 E1、Claim 和 Hypothesis 后验证省略、替换、清空。假设升至 @2，旧 @1 不自动变化，新提交 @1 被拒。|
|L10、L11|task_isolation_and_nonowner 中 T0、T1 的 B/NAT 分别保存各自 note。额外 T0 GDA、Scoping、HVA 绕过菜单提交均被 POLICY_DENIED。|
|L12|transaction_fault_and_committed_prefix、schema_33_not_migrated 和 WAL 历史版本测试。|

**真实菜单与容量影响**　GDA 获得 update_ledger，仍无 record_claims。Scoping 和 HVA 看不到 update_ledger。未修改已有工具公开参数，注册工具与原生动作合计 24 → 25。GDA 配置指纹随工具列表变化。未修改任何角色 Prompt。

首轮全仓出现三个新增失败，分别来自表名集合、工具总数和 Evidence 驻留测试的固定输入容量。前两项更新精确契约。新工具在本次 SDK 紧凑 JSON 中占 1,404 字节，含分隔符增加 1,405 字节。原 50,700 字节上限、5,634 字节样本现在首轮交付 2,817 字节，选取首行后该页仍驻留。保留这一组合测试分页和实际请求上限，另以相同上限的 4,229 字节样本及 52,105 字节上限的原样本验证完整交付、容量退出、按行恢复和单次网络读取。仅调整测试场景，未提高生产上限。相同窗口下 GDA 可用正文空间会减少，可能需要额外恢复调用。

**仍有的基线问题**　22 项包括角色及提示词预期、旧 GDA Claim 权限预期、历史版本 25 库拒开、旧 span 引用格式、SVG 导出和 SDK 窗口长度。31 项跳过含 28 项本地私有轨迹或材料缺失、3 项缺 Playwright。未处理这些历史问题。以下为基线与最终共同失败的完整清单。

```text
tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.scoping]
tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.general]
tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.verifier]
tests/diagnosis/test_agent_roles.py::test_diagnosis_prompt_separates_grounded_locations_from_task_output
tests/diagnosis/test_agent_roles.py::test_scoping_prompt_requires_direct_evidence_without_q1_specific_example
tests/integration/test_context_baseline.py::test_shared_graph_beyond_assignment_without_raw_delivery
tests/integration/test_ctbench_runner.py::test_ctbench_production_runtime_exports_sqlite_events
tests/integration/test_diagnosis_closure.py::test_saved_faults_on_wire_and_at_exit[multi]
tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-77-3524]
tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-79-3494]
tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-80-3494]
tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-77-3524]
tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-79-3494]
tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-80-3494]
tests/integration/test_k5_b_prompt_wire.py::test_exact_scope_prompt_and_independent_action_order
tests/integration/test_q1_context_retention.py::test_q1_sdk_replay_retains_observations_and_allows_correction
tests/integration/test_q1_context_retention.py::test_sdk_body_limit_folds_only_before_transport
tests/integration/test_q1_interaction_contract.py::test_q1_handoff_select_by_command_and_diagnose
tests/integration/test_scoping_topology_discovery_feedback.py::test_topology_advice_on_actual_sdk_once_per_new_batch[diagnosis.scoping-True]
tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_complete
tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_stopped_with_saved_candidate
tests/integration/test_trace_replay.py::RequestArchiveTest::test_sdk_request_and_provider_usage_match_original_records
```

## 六、实施结论

1. 已按 DiagnosticTask 隔离，Case 级 Topology 和 Evidence 共享不变。
2. 设备级 null 和功能级均有数据库唯一性保证。
3. 当前任务负责 GDA 是唯一语义写入者。Host 仅确定性补缺和保存。
4. HVA 仍按任务与稳定假设绑定，REQUEST 保持精确版本。
5. 没有自动完成状态、覆盖率或新结案条件。
6. Ledger 仅存调查字段和引用，不复制 Evidence、Claim、Hypothesis 或 REPORT 正文。
7. 只新增轻量模块、SQLite 表及索引和一个工具，未引入管理器、独立事件系统或并行数据库。
8. W1 离线门槛满足，具备提交 W2 审查的条件。全仓仍有上述既有失败，未评估真实模型诊断效果。工作停在 W1，等待用户审查，未启动 W2–W5、P4、推送或合并。
