# Anthill Working Set Management · M2 最终验收

**总评为部分通过。WS-18 的 R01～R18 和当前版本 M2 功能回归通过。** 默认生产路径原 20 组共 337 项通过。扩大检查仍有三个独立旧库回放失败，修改文件的 Ruff、Pyright 也有基线诊断，不能写成全部检查通过。未发现阻塞新建 Case 或同版本恢复的缺口。建议在单独授权后进入 P7，本轮到 M2 为止。

本节相对 `7b47b658`，依据[详细设计 v1.2](docs/Anthill_Working_Set_Management_Detailed_Design.md)、[实施计划 P6、WS-18](docs/Anthill_Working_Set_Management_Implementation_Plan.md)及下方默认启用验收第 5～8 节。下方原报告保留修复前数据。两次结论不一致时以本节为准。

## 一、生产边界与清理

Working Set 仍是所有新 Case、所有 Agent Instance 唯一的正文选择路径。`load_context → project_context → freeze → select` 在同一快照只选择一次。SCP 容量适配、重投影和重试使用冻结选择。实际覆盖由原 Provider 请求、确认链和有效响应决定。K 仍为 3。Host 只读取既有事实，不驱动 WS-D、WS-C，不写交付回执。未修改 Context、存储结构、工具权限、角色、通信、Graph、Ledger 或任何实验数据。

| 测试或夹具 | 原职责 | 移除内容和原因 | 替代覆盖 |
|---|---|---|---|
| [test_evidence_timeline_in_chrome 和 replay_fixture](tests/integration/test_trace_replay_evidence.py) | 展示证据首次注册、确认交付、引用、回退及原始字节 | 移除复制 Q1 v29、删表内片段、改写 user_version、重登记和按旧目录跳过的逻辑。旧实例表没有 i.agent_id，修复前进入时间线前即失败 | 当前 SQLite 新 Case，3 条观测、2 条证据、1 条 GROUNDS，GDA 与 HVA 真实回执。Chrome 离线验证中间无回执状态、引用前后及倒退、命令出错不创建片段、归档与切片 SHA-256 和显示字节 |
| [test_context_third_pass](tests/integration/test_context_third_pass.py) 的 present 夹具 | 验证折叠时保留待确认的保存结果 | 删除没有调用方读取的空 exits 键 | 保留折叠边界、原生批次断言。检查废弃生命周期键不得写入 Checkpoint 的负向测试仍有效 |
| [test_resident_count_is_only_a_fact](tests/integration/test_gda_read_recovery.py) 的 context 夹具 | 编号去重、驻留数量与纠正提示 | 原索引只有 version_ref，无法执行 INDEX_ONLY 投影 | 补全当前索引要求的 observation_id、device、command，原断言不变 |
| [test_first_result_reaches_next_turn_once](tests/integration/test_host_denial_recovery.py) | 首次反馈能被消费一次 | 基线单独复现 matches[0].text 缺失。§7.1 同源正文只出现一次，搜索项可以是定位 | 校验行号、恢复参数、模型输入中的唯一原文、O1 [0,8) 和对应 material_delivered |
| [test_restores_restart_no_progress_interval](tests/integration/test_working_set_m2.py) 及背景对照 | 复现旧恢复后归零 | 改名 test_periodic_restores_exhaust_no_progress_interval，删除依靠 WAIT 结束的旧预期 | 原始恢复计划、宽限、覆盖和采集次数保留，改验自然停滞 |
| [Host 无进展](tests/integration/test_host_no_progress.py)、[重复读](tests/integration/test_host_read_loop.py)、[缓存 CLI](tests/integration/test_context_baseline.py)、[Q1 纠正](tests/integration/test_q1_context_retention.py) | 当前不可见时仍允许恢复和消费 | 移除纯历史恢复自动清零、立即解除后续读保护的期望。Q1 T14 复现 O2 前缀，第二次写入的最后机会由 T21 变为 T20 | 保留原始读取顺序、部分可见、原字节、继续页新字节、拒绝数和认知依据检查。恢复后可见的重复请求仍受原守卫约束 |

未删除整个有效用例或文件。原切换开关已不存在。历史折叠夹具仍由重启召回和来源篡改校验调用，予以保留。没有修改旧库或清理共享归档。

## 二、Host 根因和最终判定

修复前 [loop.py](src/anthill/host/loop.py) 的 `_read_progress` 以当前请求不可见作为新进展，未扣除曾经有效交付的范围。该值同时结束 `_read_guard` 的回溯、清零 `_no_progress_rounds`、解除批次中的保护。`_new_batch_result` 还可能把首次出现的搜索词等当作新结果。WS 自身没有无请求循环 Load。

1. [dispatch 和 _visible_repeat](src/anthill/host/dispatch.py#L209) 执行原授权、参数及可见重复检查。只有当前仍完整可见的同源有效缓存命中才受原精确重复拦截。工具执行成功、取得待交付正文和产生调查进展分别判断。
2. [_read_inputs、_material_action 和 _available](src/anthill/host/loop.py#L257) 复用 [read_attempts、read_event](src/anthill/context/working_set_facts.py#L92)。按 Case 和实例取成功输入前缀，以 Observation、归档摘要、stream 和原始半开字节区间分区。历史页按原 Evidence 绑定。V 为发出动作的实际输入，H 为截至该输入的有效交付并集。拒绝、失败尝试和未来回执不写入 H。只读清单、记录及来源绑定，不重读全部原始配置。
3. [_read_progress 和 _batch_progress](src/anthill/host/loop.py#L316) 分离 Q−V 和 Q−H。前者产生消费需求，后者才带来原始范围进展。read_observation、缓存 read_cli、inspect_evidence 和历史页按实际范围判断，search_observations 只用附带原文的窗口。新真实采集沿用 new_observation。零命中、定位、ALREADY_VISIBLE、历史恢复或换别名本身不刷新。原请求已记过的即时交付不重复计入，延后首次到达的缺失字节可推进一次。正式协作、认知写入等沿用 [_recovery_progress](src/anthill/host/loop.py#L219) 的原规则。
4. [_prepare_turn](src/anthill/host/loop.py#L523) 为 [_read_guard](src/anthill/host/loop.py#L332) 和 [_no_progress_rounds](src/anthill/host/loop.py#L396) 共用输入前缀。真实进展和原有执行依据变更、正式事件边界仍能结束旧区间。纯恢复不解除后续轮守卫。[_new_batch_result](src/anthill/host/loop.py#L1015) 保留独立拒绝纠正的首次结果机会，通用计数不再由材料选择器刷新。
5. [_commit_actions](src/anthill/host/loop.py#L1039) 处理全批，分别汇总可用性差集和进展。最后一次纠正获得旧正文时仍给消费输入，剩余纠正为 0。仍有可交付余段时，对照 WS pending 和现有授权、可恢复性保留交付机会。已耗尽时 [dispatch、complete_external、_record_action](src/anthill/host/dispatch.py#L432) 在动作记账前根据实际结果判断，尚无进展时不接受新的纯旧加载，返回原重复读拒绝码，不留新交付义务。继续处理同批其他行动，包括后续有效写入。工具原有计量保留。
6. 没有进展和待消费正文时，按原关系等待或以 EXECUTION_LOOP_STALLED 退出。[_quiescence](src/anthill/host/loop.py#L467) 对正文动作也要求能关联有效输入，防止纯恢复续领全局纠正。原等待、消息、协作和退出控制保留。未新增计数器、状态机或持久化字段。

## 三、修复前后及有限退出依据

| 同一受控输入 | 修复前 | 修复后 |
|---|---|---|
| 首次 T2 展示，T7 背景退出，无恢复 | T10 停滞 | T10 停滞，实际采集一次 |
| 计划 T7、T13、T19 恢复 | T8、T14、T20 展示，4、5、5 分别清零，T21 仍能运行 | T7 为 4，T8 为 5，T10 停滞，未到 T13。T8 重新交付 O1 [0,13) |
| 容量压力下单源和双源交替 | 反例可到 T14，恢复刷新区间 | T3、5、7、9 请求，T4、6、8、10 消费。T10 停滞，采集分别为 1、2 次 |
| 最后纠正恢复，再请求另一旧行 | 修改前新建的 window、search、inspect 三组均超过断言上界 | 窗口、搜索、缓存 CLI 到 T10，需先登记的 Evidence 到 T11。最后请求被拒，未产生额外待交付正文 |

读保护阈值 5，纠正机会 3，通用上限 8，均未调整。R03～R05 的首次采集和首次拓扑结果占两轮，T3～T10 的入口计数为 0～7，最后三轮反馈为 3、2、1。T9 的材料于 T10 消费，故上界为 2 + 8。R11 在首次采集后连续复查，最后一次纠正才恢复，上界为 1 + 8 + 1，先登记 Evidence 则再加一轮。消费轮入口计数为 8，剩余机会为 0。以上各组均断言真实终止原因 EXECUTION_LOOP_STALLED，没有脚本 WAIT、异常或 SDK 限额代替退出。

这些上界适用于无新进展、无合法等待、必要交付已兑现的指定序列。原材料若被容量延期，继续核验实际余段，不能把首次消费轮当作无条件截止轮。未对永久无容量、无限外部消息或持续产生新材料的场景承诺上述上界。

## 四、R01～R18 实测

主要用例见 [WS-18](tests/integration/test_working_set_ws18.py)、[M2](tests/integration/test_working_set_m2.py)、[Host 无进展](tests/integration/test_host_no_progress.py)和[读保护](tests/integration/test_host_read_loop.py)。使用临时 SQLite、新 Case、RecordedInventory、离线 SDK 与实际 Host、Context。成功输入按 turn、attempt、wire_sha256 配对，核对原始范围、material_delivered 和有效响应。下表轮次按实例计算。

| 编号 | 结果 | 实测依据 |
|---|---|---|
| R01 | 通过 | 默认不恢复，T7 后没有自动重载，T10 停滞 |
| R02 | 通过 | 默认整理后 T7 主动请求，T8 原文完整出现一次且有效消费 |
| R03 | 通过 | 原周期计划 T10 退出，首次恢复未清零，仍只采集一次 |
| R04 | 通过 | 双源交替，首次补回 O1 [9,11)，之后依次恢复 O2、O1、O2 的 [0,11)，T10 停滞 |
| R05 | 通过 | 交替读取和搜索 [0,10)、[10,20)，两个关键词，共四次恢复，一次采集，T10 停滞 |
| R06 | 通过 | 剩余 0 次纠正的消费轮成功登记新假设，下一轮计数归零并继续调查 |
| R07 | 通过 | O2 [8190,8196) 跨越旧前缀，新尾段生效。另验 [10,22) 中仅 [20,22) 为新字节 |
| R08 | 通过 | 搜索恢复旧行得到有效回执，REUSED_QUERY 与换关键词不能刷新预算 |
| R09 | 通过 | 新命中及混合命中的尾段有原始正文和对应回执，后续能登记证据。零命中和仅定位对照停滞 |
| R10 | 通过 | 仍可见的精确重复读受原保护。部分可见可恢复，补全后继续拦截重复 |
| R11 | 通过 | 末轮恢复 O2 第一行 [0,8)，下一输入只有第一行，第二行未进入，消费后停滞 |
| R12 | 通过 | 恢复前后两种批次顺序都成功登记假设。混合无意义复查的批次仍有限退出 |
| R13 | 通过 | 503 重试反馈和预算一致，同一轮一次确认。原 M2 容量重试另验改变输入后成功尝试的范围和保护 |
| R14 | 通过 | 末次纠正已提交动作前缀、最终消费已保存响应两处中断，重开 SQLite 后逐轮范围、计数、动作数和停滞原因与连续执行一致。原 M2 独立子进程恢复也通过 |
| R15 | 通过 | 所有者已见 O1 [0,34)，接收者首次得到 [0,8) 后从 1 归零，共一次物理采集 |
| R16 | 通过 | 两次独立采集具有相同正文摘要，不同 Observation 和采集时间，第二次继续产生进展 |
| R17 | 通过 | 所有者等待期间验证者继续执行并提交有效报告。合法协作没有误触停滞 |
| R18 | 通过 | 新尾段实际补齐仅计一次。旧范围末轮分段或整段延期，T11、T12 剩余均为 0，T12 完成消费后停滞 |

## 五、回归、静态检查和遗留项

| 范围 | 结果 |
|---|---|
| 默认生产路径原 20 组，含 host_no_progress、host_read_loop、Context、SCP、Provider | 337 通过 |
| 全部 Working Set 单元和集成 | 76 通过，含 16 项 WS-18 专项参数化场景 |
| 额外 Evidence、denial recovery、search、provider、history、协作与相关回归 | 379 通过，显式排除 3 个历史 Q37 回放参数 |
| 当前适用 Trace Replay | 9 通过，含离线 Chrome、并行 SDK 归档与无归档、实例过滤、请求核对 |
| 扩大到旧归档的独立探测 | 9 通过、3 失败、6 个原有条件跳过、1 个 Q37 用例排除。旧 Q1 v25 的 test_current_complete 和 test_sdk_request_and_provider_usage_match_original_records、v30 的 test_topology_layers_in_chrome 被 v35 存储版本检查拒绝。另 6 项依赖缺失的 12 月 8 日归档。均未计入通过 |
| 修改的 Python 文件 | Ruff 49 → 46，Pyright 264 → 262。按文件与诊断消息多重集对比无新增，全量仍未清零。F401、F821 和两份 Working Set 专项文件 Ruff、Pyright 通过。git diff --check 通过 |

各组有交集，不累计。扩大探测中三个旧库用例不属于本轮 v29 Evidence Timeline 夹具，保留用例及归档，未新增跳过、伪造版本或迁移。历史不可恢复范围、容量中间试算仍受原审计限制。未运行正式 Q37、付费模型或真实设备实验。

相对本轮基线，生产代码仅 Host 两文件，**新增 177 行、删除 66 行**。测试 **新增 455 行、删除 130 行**，含新增专项文件 297 行。按 git diff --numstat 与新文件对 /dev/null 计数，排除报告和既有无关修改。未暂存或提交。

复现命令在仓库根目录执行。

```bash
export PYTHONPATH=.
uv run pytest -q tests/integration/test_{context_baseline,context_second_pass,context_third_pass,context_fourth_pass,context_v02,provider_capacity,provider_recovery,evidence_lifecycle,evidence_residency,host_concurrent_scheduling,host_no_progress,hva_runtime,working_set_m2,working_set_projection,working_set_reconstruction,runtime_evaluation,host_read_loop,recall_context,scp_default_retain,q1_context_retention}.py --tb=short
uv run pytest -q tests/integration/test_working_set*.py tests/unit/test_working_set*.py --tb=short
uv run pytest -q tests/unit/test_{*evidence*,context_knowledge}.py tests/integration/test_{evidence_batch1,agent_instances,realignment_p3_search_locators,repeated_history_folding,interaction_history_completion,ledger_repairs,task_graph_runtime,host_denial_recovery,host_rejected_loop,runtime_provider,gda_read_recovery}.py -k 'not test_q37_sdk_history' --tb=short
uv run --with playwright pytest -q tests/integration/test_trace_replay_{evidence,instances,concurrent}.py tests/integration/test_trace_replay.py::RequestArchiveTest::test_missing_or_mismatched_request_is_never_projected tests/integration/test_trace_replay.py::RequestArchiveTest::test_recorded_body_is_not_claimed_as_original_wire --tb=short
# 含三个旧库失败的扩大探测
uv run --with playwright pytest -q tests/integration/test_trace_replay*.py -k "not test_current_stopped_with_saved_candidate" --tb=short
files=(src/anthill/host/loop.py tests/integration/test_{host_no_progress,host_read_loop,working_set_m2,trace_replay_evidence,q1_context_retention}.py src/anthill/host/dispatch.py tests/integration/test_{context_third_pass,host_denial_recovery,working_set_ws18}.py tests/integration/test_context_baseline.py tests/integration/test_gda_read_recovery.py)
uv run ruff check "${files[@]}"
uv run pyright "${files[@]}"
uv run ruff check --select F401,F821 "${files[@]}"
uv run ruff check tests/integration/test_working_set_{ws18,m2}.py
uv run pyright tests/integration/test_working_set_{ws18,m2}.py
git diff --check
```

---

# 历史记录 · M2 默认启用验收（WS-18 修复前）

**Working Set 已成为所有新 Case 和所有实例的唯一生产正文选择路径。** 相对 `4b2a154a`，生产默认路径通过原 20 组集成测试，原 27 项失败全部复测通过。**WS-18 仍未通过**。本轮按明确授权启用，保留 Host 进展判定风险，未进入 P7。旧 Q1 回放工具的独立兼容性失败见第 7 节。

依据 [详细设计 v1.2](docs/Anthill_Working_Set_Management_Detailed_Design.md)、[实施计划 §6～8](docs/Anthill_Working_Set_Management_Implementation_Plan.md)、[M1 验收](Anthill_Working_Set_Management_M1_Acceptance.md) 和本报告在 `4b2a154a` 的版本。使用临时 SQLite Case、真实归档、RecordedInventory 和离线模拟 SDK。未调用付费模型或真实设备，未改动其他工作区内已有的角色文档和调度审计文件。

## 1. 接入前验证与实施边界

| 问题 | 实测结论 |
|---|---|
| 一致性快照 | Host 在 Case 事务内选定本实例的消息批次。Context 读取当前权限、采集摘要与 epoch、恢复路径、有效响应、关注、动作对应图前缀、正式委托与披露的报告。发出前重新核对事实、权限、批次和授权投影。文件归档独立于 SQLite，展示时还要核验实际字节 |
| 下一轮与同版本重启 | 成功尝试的展示和实际回执可确定驻留、首次进入及恢复起点。仅凭旧清单无法确定连续在场部分的上轮保护。第 2 节的获批字段解决了该问题 |
| 重试改变实际输入 | 按 Case、实例、turn、attempt 和 wire_sha256 关联请求与响应，再核对真实材料确认和持久化回复。首次 invoked.basis 可以核对同一选择的保护上界，不能代替成功尝试的 resident |
| 一次性事件 | 已执行读取、证据登记、假设创建与修订、新委托按动作身份和实际反馈纳入。正式消息按序号及接收方确认纳入。无有效响应不核销，部分正文仍按精确差集待交付。已确认消息不会自动解除冲突。没有明确处理关联、正式阶段切换或权威停滞事件时不推断，不声明这些分支均已实测 |

每个 `(case_id, agent_instance_id)` 独立执行同一套 WS-D 和 WS-C。Context 的单一默认值 **K=3** 同时控制宽限、关注和背景周期。实例任务变化时重评需求，任务 ID 不参与重置。通信只建立接收方需求。此前其他实例登记过同一 Evidence 也要检查本实例是否见过原文。

### 唯一生产调用链

1. [runtime_hooks](src/anthill/host/executor.py) 在装配 project 时绑定现有 authorize，移除 [run_diagnosis](src/anthill/host/runtime.py) 的重复绑定。两处只调整授权函数的传递位置，保证应用入口和直接使用 hooks 的入口一致，授权规则和工具菜单不变。
2. [load_context → project_context](src/anthill/context/projection.py) 读取当轮事件。[freeze](src/anthill/context/working_set_projection.py) 调用 request_facts、request_access 和 [select](src/anthill/context/working_set.py)。只有首次构建调用 select。重新校验时比较事实、授权和消息批次，变化即拒绝旧候选。
3. project_history、_project_evidence 和 present 受原始选择减去已验证容量差集约束。validate_candidate 独立核对实际字节、来源、历史调用配对、覆盖及全部差集。RequestRevision 持有同一份冻结选择与本次试算。校验后的候选摘要只留在内存，用于拦截投影返回后被改写的清单、定位和正文。
4. [prepare → fit_selected](src/anthill/context/checkpoint.py) 依序执行压缩与容量适配。validate_projection 发送前再次按原选择重建比对，Provider 尝试与 [confirm_delivery](src/anthill/host/history.py) 负责确认。试算或仅写入折叠 Checkpoint 均不推进驻留。
5. 下一输入按本实例的有效尝试和确认重建。删除生产开关、旧候选分支以及测试和恢复子进程的启用补丁。角色差异仅用于原有授权和业务展示，WS-D、WS-C 算法未改动。

## 2. 已批准的持久化及 P6 确认

保留前轮已批准的 `source_revision.presentation` 字段 `ws_protected_before`，每段记为 `[observation_id, blob_digest, stream, start, end]`。按已有 Provider 清单逐次记录，低压力、未发生 Checkpoint 压缩的请求也有该值。没有新表、独立存储、过期计数器或模型可见字段。

[按尝试读取](src/anthill/context/working_set_facts.py)校验规范化、来源、摘要、stream、坐标、上一有效输入的本实例确认范围以及同一 turn 的保护一致性。实测拒绝改写来源、摘要、流、负起点、越界终点和重试时改空保护。空集是有效事实，生产重建缺字段或缺配对时拒绝猜测。旧记录缺失的事实标为不可判定，不支持跨版本接续。

- 只有配对有效回复才替换 PreviousActualResident。令 N 为本次实际范围减上次成功驻留，PreviousProtected 为 N 与本次实际范围中命中 ws_protected_before 部分的并集。连续覆盖不刷新起点，后补片段单独起算。
- [普通和容量重试](tests/integration/test_working_set_m2.py)实测 503 后保留 5,000 字节，明确 HTTP 400 容量拒绝后由 5,000 改为 2,500 字节。有效响应关联第二次尝试，回执仅有实际前缀，后段仍待交付。观察 select 调用次数和选择对象身份，确认压缩、重试和复核没有重选。
- 截断留下已确认输入，轮号、基线和事件消费不提前推进。正式 REQUEST 首次 503 后同批次重试。委托、REFUTED 两处在回复保存后中断，同进程重开数据库恢复，核对双方独立活动、事件、驻留和 Checkpoint。
- 独立 Python 进程测试在已保存回复、尚未执行首个工具时复制 SQLite 与归档，经应用 recover_diagnosis 实际运行后续调度。对比恢复后的首份完整 SDK 请求、后续请求数、每次实际交付、保护、完成标志、最终轮号、宽限、待交付、剩余事件和 Checkpoint。三个分支均一致。未把同进程的委托和反证测试计为独立进程验证。

| 中断点 | 连续和独立进程恢复的共同结果 |
|---|---|
| T2 分段交付后 | T3 仍有正文，补交此前未见范围，实际范围随交付更新 |
| T6 精确恢复正常 | 已有历史折叠 Checkpoint。T6 正文在场，整理前保护为空，T7 背景整理退出 |
| T6 仅 archive_stamp 暂时不可用，原文仍可独立核验 | 同样有折叠 Checkpoint。T6 在场部分受保护，T7 恢复入口已正常，仍保留正文 |

## 3. P4 入口和 P5 容量

[历史投影](src/anthill/context/history.py)、[选择及候选校验](src/anthill/context/working_set_projection.py)和 [SCP](src/anthill/context/checkpoint.py)共享请求内冻结选择，每次候选重新计算覆盖。Ledger 展示压缩只复制清单并保留请求内引用。冻结选择和试算计量不进入序列化结果。对原文按同源、同版本、同 stream 的字节范围求交和去重，不能从全文引用推导完整交付。

| 范围 | 生产链路实测 | 隔离验证及限制 |
|---|---|---|
| CLI、read_observation、inspect_evidence、feedback | 实际 wire 中同一重叠正文只出现一次。不同工具调用及 Assistant 的 NAT 限定语保留 | 原生和折叠候选分别检查空集、中段、完整、重复以及中间空洞。以归档读取哨兵核验空交集 |
| 搜索、history_index、resident_material、recall_context | 搜索命中、历史展开和正文复用走同一上界。摘要按实际区间给出 visible_ranges | 搜索和折叠重建做组合验证。没有穷举每个多来源搜索与嵌套分页组合 |
| 历史页 | 切换 epoch 后旧页保持 HISTORICAL_ONLY，不产生当前 E1 回执 | 空集不读归档，局部只显示选中片段。旧页坐标与当前 resident 分列 |
| 自动共享、历史消息和当前 HANDOFF、REQUEST、REPORT | 接收方按授权引用独立加载。正式反证核对保留直接依据。HANDOFF 接收方预算不足时不发正文、不生成材料回执，仍有待交付需求 | 局部共享不确认完整 E1，空集不读正文。伪造预算不足说明无法通过校验 |
| SCP 1～5 | 真实 70% 和 85% 软压力均保留近期保护，85% 触发结构化折叠。第 5 步只处理可恢复的无保护正文 | 固定选择试算第 5 步。没有实际阻塞不得为达到 55% 进入第 6、7 步 |
| SCP 6～7 | 第 6 步仅让出允许降级的保护范围。第 7 步分段或延期可恢复的必交付部分，X、P 不按普通需求降级。真实字节硬限制且 Token 充足时，UTF-8 前缀发出后余量不足一个汉字，下一轮补齐。超限无法构造合法请求则阻塞 | 固定输入下分别验证 ASCII、中文最小裁剪，额外保留一个字符即超限。校验拒绝无压力裁剪、必需范围降级、无依据遗漏、撤权、越界、同长篡改和错误调用 ID。没有把单段验证外推成所有多来源共同核对场景均通过 |

## 4. 仅影响历史审计的已知限制

**最小反例已在 T3 同一事务复现。** T2 首次交付 A。T3 宽限 G 生效，在精确恢复可用和暂时不可用两种条件下分别投影。原文核验均成功，两份序列化投影连同 ws_protected_before 完全相同。第一份只有 G，第 6 步可让出 A。第二份同时有 G 和不可恢复保护 P，第 6 步不得让出 A。无压力时两者实际交付也相同。该对照只提交正常分支，未伪造另一次回执。

- **归属及限制**　Context 的保护并集不含当时哪一段恢复路径不可用。后来的文件状态无法反推当时的状态。现有记录足以延续保护并重新选择，但不足以历史审计所有重叠理由。该差异不影响第 2 节已验证的下一轮基线。
- **最小建议，尚未实施**　若要求完整重放该理由，仅在既有 Context 尝试清单中记录当时授权驻留中不可可靠恢复的规范化差集。继续复用尝试关联。只暂停依赖这项事实的历史理由复核，未扩展 Host、通信、图或 Diagnostic Ledger。
- **容量差集**　在线以 Selected 减 Actual，逐段核对计量、可降级范围、预算和恢复入口。已有 resident、historical、outstanding 可核对最终范围与标注的缺口。被舍弃的中间试算没有 Provider 请求，不能把最终计量当成每一步的历史计量。例如两个不同超限值经同一分段得到相同的合规请求，在无压缩 Checkpoint 时最终清单无法区分两次试算。若要求持久化逐步审计，最小范围为 Context 按尝试记录已采纳步骤、受影响区间与前后计量。本轮不追加字段。
- **兼容性**　上述建议都不要求迁移旧 Case 或改变工具、消息、权限和确认接口。缺证据保持不可判定。未添加消费回执或自行构造活动解除事实。

## 5. SCP 职责收敛与改动规模

| 位置 | 删除或移交的实际职责 | 保留的检查 |
|---|---|---|
| checkpoint 的内部函数 reopen、prepare 的旧分支 | 删除按既往交付、历史出现顺序、最新动作、窗口与 Evidence 配对决定退出、重开、二分和整批延期的流程。移除 exits、segments、deferred 的创建、重放与候选修改 | 旧键只能导致边界无效。保留 pending 作为未完成交付定位、历史折叠来源和 Checkpoint 摘要验证 |
| checkpoint 的 _origins、_preserves_material | 删除专用于旧退出候选的来源反推、旧整条正文状态比较 | _preserves、_valid_bodies、_record 和 validate_candidate 核对压缩前后材料、技能、调用、来源、清单及归档。保留 _protected 的信息保持检查 |
| history 的 search_without_text、historical_views、project_history | 去掉按旧退出表剥离搜索、历史页和工具正文的路径。重叠页优先将实际片段与最近一次对应调用配对 | 保留匹配位置、显式恢复、历史页隔离、配对和可核验剩余范围。重复交互折叠的来源校验仍有独立用途 |
| projection 的 _share_bodies、_project_evidence、project_context | 移除旧 segments、excluded、deferred 和无选择回退分支。预算核算只覆盖候选实际片段 | 保留预算、当前版本、权限、可恢复性和消息引用资格。未完整覆盖的 Evidence 不取得完整交付回执 |

T0～T4 的保护语义由冻结选择、保护理由和 capacity_ranges 约束。保留原始请求 Token 及字节计量、明确的 Provider 容量拒绝、70% / 85% 触发和 55% 目标、索引压缩、原生历史折叠、Ledger 非必要展示压缩、分段、延期、阻塞及真实确认。软压力不进入保护降级。没有修改 Host 停滞控制、角色 Prompt、工具权限、通信协议、E-C-H Graph、Diagnostic Ledger 或存储结构。

**行数**按 `git diff --numstat 4b2a154a -- src/anthill/context src/anthill/host tests` 统计。生产代码 6 个文件 **+222 / −722**，其中 checkpoint.py **+77 / −501**。测试和夹具 23 个文件 **+549 / −198**。合计 **+771 / −920**，净减少 149 行。验收文档及其他工作区修改另计。

## 6. 原 27 项逐项复核

先仅将原开关默认值改为开启，去除测试启用补丁，在同一组 20 个文件复现 **302 通过、27 失败**。旧的直接 hooks 调用原本缺少绑定，统一入口后再修复其暴露的问题。下表按最初失败断言分类，保留原参数标识以便追溯。B 代表原断言或其“仍在场”前提被新版契约替代。额外暴露的 A 类实现缺陷和 C 类风险独立列出。每行测试文件省略 tests/integration/test_ 和 .py。

| 序号 | 文件及原用例 | 分类及结果 | 新契约与验证 |
|---|---|---|---|
| 1 | context_baseline · `test_stalled_cli_restores_shortened_or_evicted_window[False-False]` | B，已通过 | §7.4 只让出阻塞后缀，保留 [0,4021)，重复 CLI 恢复完整原文 |
| 2 | context_baseline · `test_stalled_cli_restores_shortened_or_evicted_window[False-True]` | B，已通过 | §7.4 同一最小前缀，显式 restore 和 continuation 分别返回首窗和后页 |
| 3 | context_baseline · `test_fold_repeat_restore_and_finish_multiple_results` | B，已通过 | §7.1～7.3 同源仅展示一次，已退出窗口登记只得到索引，显式查看后再确认，保留多结果完成断言 |
| 4 | context_baseline · `test_native_windows_and_evidence_stay_independent` | B，已通过 | §7.1 两个来源分别完整，逐行检查副本数与调用 ID 配对 |
| 5 | evidence_lifecycle · `test_batch_selection_keeps_prior_windows` | B，已通过 | §7.1 选中部分复用已有正文，未选部分按原驻留展示一次 |
| 6 | evidence_lifecycle · `test_three_writers_one_pool_and_reverse_report` | B，已通过 | §7.1～7.3 完整覆盖 E3，验证独立补片、单份正文和反向报告 |
| 7 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[4195-33700-False-False]` | B，已通过 | §7.3～7.4 T3 窗口 [0,3398) 完整覆盖 E1 |
| 8 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[5600-35105-False-False]` | B，已通过 | §7.3～7.4 T3 窗口 [0,4803) 完整覆盖 E1 |
| 9 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[5600-33700-True-True]` | B，已通过 | §7.3～7.4 T2 至 4550，T3 首段至 2090，另补尾段 |
| 10 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[4195-33100-True-True]` | B，已通过 | §7.3～7.4 T2 至 3950，T3 首段至 2295，另补尾段 |
| 11 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[4195-32403-True-False]` | B，已通过 | §7.3～7.4 T2 至 3253，T3 首段至 906，另补尾段并显式读第二行 |
| 12 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[5600-33808-True-True]` | B，已通过 | §7.3～7.4 T2 至 4658，T3 首段至 2306，另补尾段 |
| 13 | evidence_residency · `test_selection_allows_capacity_exit_and_restore[5600-32403-True-False]` | B，已通过 | §7.3～7.4 T3 首段仅 17 字节，缺换行，E1 只有索引，后段从 3253 开始 |
| 14 | host_no_progress · `test_read_limits_coincide_without_progress[last1]` | B，已通过 | §6、§8 扩大首窗关注使同批 B 保持可见，保留原八轮、守卫与阻塞断言。另测原 A、B 序列 |
| 15 | host_no_progress · `test_first_receipt_does_not_renew_read_corrections[corrections0]` | B，已通过 | §6、§8 最后一轮同批复读已在场子窗，剩余修正为 3、2、1 |
| 16 | host_no_progress · `test_first_receipt_does_not_renew_read_corrections[corrections1]` | B，已通过 | §6、§8 末轮只读已在场子窗，首次回执不能续期 |
| 17 | host_no_progress · `test_first_receipt_does_not_renew_read_corrections[corrections2]` | B，已通过 | §6、§8 中途切换已在场子窗，不重置修正次数 |
| 18 | host_no_progress · `test_visible_reads_alternate_with_existing_evidence` | B，已通过 | §6、§8 依次读取仍受关注的后缀，保留交替无进展及停滞退出断言 |
| 19 | host_no_progress · `test_changing_windows_does_not_restart_read_recovery` | B，已通过 | §6、§8 使最后一个子窗仍在关注范围内，保留单窗守卫和整体停滞断言 |
| 20 | host_no_progress · `test_search_restores_evicted_line_then_visible_cache_hit_counts_as_review` | B，已通过 | §6、§8 T6 仍在场，T7 已退出，T10 搜索恢复，随后缓存命中仍为复查 |
| 21 | host_read_loop · `test_evicted_range_can_be_restored_despite_guard[review0-5]` | B，已通过 | §6、§8 先关注 O2 并验证仍在场，隔离 O1 的容量退出与行范围恢复，保留守卫断言 |
| 22 | host_read_loop · `test_evicted_range_can_be_restored_despite_guard[review1-5]` | B，已通过 | §6、§8 先关注 O2 并验证仍在场，隔离 O1 的容量退出与默认整窗恢复，保留守卫断言 |
| 23 | scp_default_retain · `test_scp_keeps_authorized_capture_without_recharging_and_drops_revocation` | B，已通过 | §7.1 原文一份，确认最新工具结果、授权撤销及不重复计费 |
| 24 | q1_context_retention · `test_q1_sdk_replay_retains_observations_and_allows_correction[original]` | B，已通过 | §6、§7.1 校验原字节和定位，原脚本第 12 轮停滞退出 |
| 25 | q1_context_retention · `test_q1_sdk_replay_retains_observations_and_allows_correction[corrected]` | B，已通过 | §6、§8 T13 的 O2 为 [43,2588)，T14 恢复前缀，末次修正写入移至 T21，保留原读序和依据检查 |
| 26 | q1_context_retention · `test_sdk_body_limit_folds_only_before_transport[6-7800]` | B，已通过 | §7.4 第二来源完整，第一来源保留合规前缀，核对实际请求上限 |
| 27 | q1_context_retention · `test_sdk_body_limit_folds_only_before_transport[2-3900]` | B，已通过 | §7.4 按转义成本裁剪，核对两次前缀、剩余范围、归档字节及请求上限 |

七组 Evidence 的数字为本次离线实测的半开区间端点。断言以不同预算下的原文字节、分段连续性、空洞、完整覆盖资格及实际 HTTP 请求上限为准。原 27 项中 9 项 Host 用例依赖持续可见的前提，保留了守卫、修正次数和结果断言。补充用例保留了触发真实恢复的原始序列，不能将这 9 项通过解释为 WS-18 已解决。

### 扩大回归后发现的 A 类缺陷

| 反例 | 生产修复及验证 |
|---|---|
| 直接使用 runtime_hooks 的入口没有绑定授权，能绕过初始冻结 | 在共享装配处绑定。真实 SDK、工具夹具、独立进程恢复均不再设置开关 |
| 重投影返回后改写正文、恢复位置或清单可能绕开投影内校验 | 重建时同时核对冻结对象身份和候选完整性，保留原篡改拒绝断言。显式测试成功尝试缺材料回执时拒绝重建 |
| 只比较两种计量是否同时下降，可能在 Token 已合规且字节未超限时多裁。仅 O2 触发限制时还可能把 O1 整体移除 | 按硬限制停止。无收益的保护范围暂缓，必要时才重新尝试。双来源用例保留 O1 全部 6 字节，O2 保留 5 字节。合并裁剪仍不满足限制时阻塞 |
| 显式读取 24,000 字节，受 CLI 的 8 KiB 限制而多裁 | 沿用原采集窗口上限。在 16,001 的模拟硬上限下保留 15,999 字节中文前缀，确认后后续需求仅余 [15999,24000) |
| 初始软阈值已触发，历史折叠后降到 60% 就停止，未继续第 5 步 | 请求内保留触发计量，折叠后 55% 停止，60% 继续优化无保护正文。计量不写库。软压力下近期保护不变 |
| 局部历史页与重叠页混合时续读起点不准确，重复搜索命中易被误标为容量延期 | 将历史恢复坐标指向第一个未展示区间。仅被容量裁剪的搜索片段标明限制，其他入口已展示的同源内容只留定位 |

### 其他旧用例的契约调整

- **§3、§7.3、§8**　archive_fixture 为提交的投影配对请求、响应、反馈和确认，未提交的候选没有交付效果。working_set_m2、working_set_projection、working_set_reconstruction 移除启用补丁，显式构造缺失配对和缺失回执的反例。测试用 capacity_candidate 仅在隔离场景对真实选择施加指定差集，不参与生产请求。
- **§7.1～7.4**　context_second_pass、context_third_pass、context_fourth_pass、context_v02 覆盖折叠后原文字节、UTF-8 续读、未消费需求补交、共享预算、历史页和损坏边界。repeated_history_folding 保留重复调用记录，核对 restore、text_segments 和 covered_by。
- **§4、§7、§8**　evidence_batch1、realignment_p3_search_locators、单元测试 evidence_access 和 evidence_pool 验证索引、窗口、搜索行及 Evidence 的同源覆盖、预算和真实确认，检查无压力时补交延期材料。agent_instances、task_graph_runtime 分别核对独立候选和四个实例的实际交付范围。
- **§3、§8**　ledger_repairs 中的三项旧夹具在成功发送后人为删除当前实例的材料回执，与可恢复的有效输入前提矛盾。改为在发送前对 O2 施加容量限制，保留同伴回执、任务隔离、feature 来源及诊断结果断言。另有 test_successful_wire_requires_its_material_receipt 专门验证缺回执时的拒绝行为。没有修改 Ledger 实现。

## 7. C 类独立风险与阻塞范围

**WS-18 未通过，归属 Host 进展判定。** [默认路径对照](tests/integration/test_working_set_m2.py)只采集一次，默认计量，无人为容量压力。T2 开始展示，T7 首次退出。两组按相同计划执行重复拓扑查询，仅改变退出后是否主动读取。

| 输入动作 | 实测 |
|---|---|
| 不恢复 | T7 后没有自动 Load，T10 以 EXECUTION_LOOP_STALLED 退出 |
| 于 T7、T13、T19 显式读取刚退出的同一行 | T8、T14、T20 恢复。恢复前 no_progress_rounds 依次为 4、5、5，随后均归零。可运行至至少 T21，最后由脚本 WAIT 收尾 |
| 持续关注首行，末轮扩大到前两行 | [原始 A、B 序列](tests/integration/test_host_no_progress.py)在 T2～T6 显示 [0,34)，T7～T9 显示 [0,8)，T10 才扩至 [0,16)，恢复后停滞计数归零 |
| 周期硬压力下单源或双源交替恢复 | 原反例仍可达第 14 次请求，实际采集分别只有 1、2 次。恢复字节按设计重新获得宽限 |

这些对照未发现 Working Set 在没有新请求时主动循环加载。合法恢复可多次延长执行，尚未证明有限退出，也未证明无限循环。未修改 Host 停滞策略、R02、S01～S03，未增加计数器。

**独立旧库兼容性失败**　在临时 Playwright 环境运行 test_evidence_timeline_in_chrome，旧 Q1 v29 夹具只在副本重登记 Evidence 和更新 user_version。Trace Replay 的 normalize 调用 SQLiteDomainStore.instances 时查询 i.agent_id，旧表没有此列，抛出 sqlite3.OperationalError。错误发生在展示之前，未调用 Working Set。未迁移历史库、修改回放工具或跳过该失败。它影响旧 Q1 时间线验证。当前版本新建 Case 及同版本恢复没有发现新增的持久化阻塞。

## 8. 运行结果与复现

| 范围 | 结果 |
|---|---|
| 默认路径原 20 组集成文件 | **337 通过，0 失败，0 跳过**。含原 329 项及 8 项新增边界和对照 |
| 全部 Working Set 单元与集成文件单独复跑 | **60 通过**。与另两组有重叠，不重复累加 |
| 额外单元与集成文件 | **284 通过、5 项原有条件跳过**。默认环境没有 Playwright 的 2 项另行实跑，另 3 项要求 ANTHILL_TRACE_ROOT 的历史 Q37 用例未启用，不进入 P7 |
| 临时 Playwright 环境补测 trace_replay_evidence | **3 通过、1 失败**。含已通过的两项普通单测。浏览器相关两项中，论证图通过，旧 Q1 时间线失败 |
| 静态检查 | Working Set 模块及 m2、projection 两份专项测试 Ruff、Pyright 通过。改动 Python 文件 F401、F821 及 git diff --check 通过。history、projection、checkpoint 的 Pyright 诊断共 26 条，基线 36 条，按诊断消息多重集比较无新增，未全绿 |

```bash
export PYTHONPATH=.
uv run pytest -q tests/integration/test_{context_baseline,context_second_pass,context_third_pass,context_fourth_pass,context_v02,provider_capacity,provider_recovery,evidence_lifecycle,evidence_residency,host_concurrent_scheduling,host_no_progress,hva_runtime,working_set_m2,working_set_projection,working_set_reconstruction,runtime_evaluation,host_read_loop,recall_context,scp_default_retain,q1_context_retention}.py --tb=short
uv run pytest -q tests/integration/test_working_set*.py tests/unit/test_working_set*.py --tb=short
uv run pytest -q tests/unit/test_{working_set*,*evidence*,context_knowledge}.py tests/integration/test_{evidence_batch1,trace_replay_evidence,agent_instances,realignment_p3_search_locators,repeated_history_folding,interaction_history_completion,ledger_repairs,task_graph_runtime}.py --tb=short -rs
uv run --with playwright pytest -q tests/integration/test_trace_replay_evidence.py --tb=short -rs
uv run ruff check src/anthill/context/working_set*.py tests/integration/test_working_set_{m2,projection}.py
uv run pyright src/anthill/context/working_set*.py tests/integration/test_working_set_{m2,projection}.py
uv run pyright src/anthill/context/{history,projection,checkpoint}.py
git diff --check
```
