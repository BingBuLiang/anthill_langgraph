# Anthill Agent Tool Feedback R1–R7 整改验收

## 1. 基线与实施范围

分支 `fix/agent-tool-feedback`，起点 `dc3631ec504e000217352988955e4086bdcc2ecf`，实施前工作树干净。专项审计基于 ca20aad0，[第一轮验收](Anthill_Agent_Tool_Interface_and_Error_Feedback_Acceptance.md) 覆盖 afc86361 至 8e5efd3d，[合并前审查](Anthill_Agent_Tool_Feedback_Pre_Merge_Review.md) 以 dc3631ec 为准。最后一份是本轮直接依据。先用离线探针在该版本复现七项，再按批次修改。无付费模型、真实设备或合并操作。

|批次|提交|内容|
|---|---|---|
|1|2bf5a1a1|R1、R3，缩小业务回滚边界，保留已知消耗|
|2|35ef9b79|R2，公开可回复入站与轮末纠错共用筛选|
|3|e363e939|R4、R5，区分拓扑领域错误与内部异常，保留报告映射路径|
|4|8fb261c8|R6、R7，受限菜单和反馈、PARTIAL 实质依据、来源说明|
|补充验证|af4015fe|R1、R4，在图应用和写入后分别注入 KeyError 与 TypeError，收敛到同一拓扑更新边界|

实施差异 `git diff dc3631ec..af4015fe` 共 18 文件，生产 13 文件 +127/−55，测试 5 文件 +559/−5。本文单独提交。未改注册方式、角色或写权限、任务和池作用域、状态集合、持久化格式、模型参数结构及诊断准入。公开描述、反馈路径、错误分类、拒绝后调度和预算回滚行为有变化。

|目录|文件与职责|
|---|---|
|src/anthill/host|dispatch.py 管理动作边界及映射输入，executor.py 选择菜单和受限提示，history.py 筛选入站，loop.py 处理 WAIT，results.py 关联报告位置，validation.py 安全显示路径|
|src/anthill/communication、context|communication/tools.py 区分无权与可回复请求，context/projection.py 共用已有入站判定，未改变上下文容量算法|
|src/anthill/topology、network|topology/pool.py 识别已知不可用目标，topology/tools.py 处理部分提交、保存点和提示，network/tools.py 处理发布异常|
|src/anthill/case、reasoning|case/tools.py 复用依据提示，reasoning/result_proposals.py 修正两处来源说明|
|tests/integration|新增 test_topology_scan_accounting.py、test_result_feedback.py，扩展 test_tool_corrections.py、test_tool_failure_boundaries.py，test_runtime_evaluation.py 允许离线观测夹具指定不同内容，默认值不变|

## 2. 逐项验收与关键执行轨迹

下列输出来自离线后端、临时 SQLite 和 httpx.MockTransport 捕获的实际 SDK 请求。片段仅列关键字段。失败前后的状态均以数据库、真实调用计数或下一轮消息核验。PASS 仅指本节明确列出的必要场景。

### R1　PASS　归档扫描计量

原路径为 dispatch 动作保存点 → update_topology → bounded_lookup → reserve_tool(settle=True) → read_capture。显式第二来源抛出预算或时效异常时，外层保存点把已完成的第一笔计量一起撤销。

采用允许的逐项方案 B。可见图随逐项编辑而重新过滤，全部扫描集合不只取决于输入 sources。保留原来的授权、摘要和长度去重、预算预留及 SQLite 写事务。仅 record_topology、correct_topology 由 update_topology 在发布图副本时建立保存点。拒绝不发布图，写入中断撤销图增量，已完成的扫描仍在同一个 Case 事务中结算。没有新增第二次扣款。

**原例重放**　两份不同摘要的 stdout 各 19 B，总额度 57 B。记录 E1 和 E2 后已用 38 B。计数只包围实际拓扑调用中的 RawOutputStore.read_capture，排除历史投影读取。

|版本|第一次提交 [E1,E2]|原样再次提交|拓扑副作用|
|---|---|---|---|
|dc3631ec|扫描 1 次，38 → 38 B|又扫描 1 次，38 → 38 B|两次均 BUDGET_EXHAUSTED，未写入|
|af4015fe|扫描 1 次，38 → 57 B|扫描 0 次，57 → 57 B|两次均 BUDGET_EXHAUSTED，未写入，预留清零|

test_scan_cost_survives_rejection 对两种工具分别验证。足额及 E1/O2 混合为 2 次、76 B，共用摘要为 1 次、57 B。第二项无权或过期时仅扫描第一项，分别为 SOURCE_UNAVAILABLE 与 EVIDENCE_VERSION_MISMATCH。写入完成后再抛 RuntimeError 或 TypeError 均为 TOOL_ERROR、76 B，数据库无本次增量。test_ordinary_query_filters_unaffordable_source 验证普通查询仍过滤超额来源，持久节点保留。未模拟底层磁盘写入永久失败。

### R2　PASS　错误请求 ID 的纠错机会

原 send 将尾随空格或未知 ID 归入 REQUEST_CLOSED，correctable_report 不处理此码。两个角色在 WAIT 后都可能仅获一次调用，真实 Q1 被全局静止清理。现在 history.replyable_requests 复用开放关系、当前主体及 HVA 活动绑定。菜单含本次待投递入站，拒绝反馈与轮末复核只看已交付请求。保留兼容错误码，未知与其他主体的 ID 对外一致。已交付但已关闭的 ID 不单独唤醒。解析出的 ID 只参与比较，不修剪或代选。

**轨迹**　GDA 发送 Q1 → Scoping 或 HVA 收到 Q1 → 成功 INFORM 及 REPORT("Q1 ") + WAIT（也测试反序）→ 已提交两项后中断、重开 SQLite → 报告者下一次 SDK 请求包含如下回执。

```json
{"name":"report","outcome":"REJECTED","reason_code":"REQUEST_CLOSED","detail":[{"field_path":"request_id","open_requests":["Q1"],"next_step":"No request was closed. Explicitly select the matching open inbound request_id."}]}
```

此时原实例 RUNNING，Q1 仍开放。脚本显式选择 Q1，REPORT + WAIT 后仅一次 REPORTED，INFORM 也仅一次。Q99、同批已关闭、另有开放请求的历史重复、双入站、其他实例 ID、无预算和普通 WAIT 均有覆盖。test_tool_corrections 的 9 个新组合修前失败，另加 2 个终态保护用例。test_communication_v2 覆盖 HVA 同一实例多请求与未交付项。未扩大权限，未代填 verdict。未穷举任意多次进程中断。

### R3　PASS　已知外部用量与发布失败

原 prepare_read.commit 在结算后发布观测，只捕获部分异常，register_observation 抛 TypeError 时逸出 diagnose。修前后端 1 次、已用 0、挂起预留 1、无动作回执。现仅在有效返回、计量已确定后的发布保存点处理普通 Exception。DatabaseError 优先进入 STORAGE_ERROR，取消及进程级异常不在捕获范围内。

**轨迹**　后端返回一次 → 登记观测后注入 TypeError → 撤销观测发布，保留 NETWORK_READ=1，挂起预留 0 → FAILED / TOOL_ERROR → 下一次交付前中断并重启 → 仍只有一次派发、一次计量和一次失败动作。Root 可收到失败反馈，非 Root 局部失败并向请求方交付系统失败，未伪造正式报告。没有 Observation、Evidence 或私有异常文本进入成功回执。

test_tool_failure_boundaries 同时覆盖发送前 0 次、派发后超时保留可追踪预留、ValueError、TypeError、KeyError、登记时 SQLite 异常、迟到返回、未确认读取重启、已保存 R1 交付前重启。登记异常用例已改名，未验证真实 SQLite COMMIT 失败、持续磁盘故障或任意崩溃下的严格一次性保证。

### R4　PASS　拓扑逐项失败与内部异常

原 apply_topology 将所有 ValueError 转为 TARGET_UNAVAILABLE，TypeError 会逸出。TopologyPool.apply 中已知不可用目标现用一个 ValueError 子类 TargetUnavailable 保留原调用方兼容性。仅该类转换为逐项不可用。原有端点缺失、冲突、活动边等返回值不变。未知程序异常在 update_topology 边界保留异常链，交 dispatch 记录日志和 TOOL_ERROR。领域与数据库异常继续走原路径。

**轨迹**　test_topology_proposal_tools 中合法节点加缺失端点边 → PARTIAL，nodes[0] 成功、relations[0].target 为 MISSING_ENDPOINT，补齐后关系 UPDATED。test_unknown_apply_error_discards_only_current_delta 在第二个操作抛 ValueError、TypeError 或 KeyError → FAILED / TOOL_ERROR，未出现 PARTIAL、TARGET_UNAVAILABLE 或参数重试建议。两种工具均保留早先独立调用写入的 port 和原值，扫描计量保留。本次未重构图模型或测试任意自定义存储实现。

### R5　PASS　PARTIAL 报告映射定位

原 validation_detail 用全局词汇抹掉动态键，两个下标相同的错误被合并。业务层将报告展平也丢失目标。现在仅对 PARTIAL.reports 的实际映射使用 report_paths，识别长度和字符受限的版本引用，其他键按输入顺序编号。业务层继续按原顺序验证报告，使用每组内部下标。普通列表及去重上限不变。

**轨迹**　test_partial_report_positions 的两个错误原来只得到 reports[0]，现在为 `reports["hyp:a@1"][0]` 与 `reports["hyp:b@1"][0]`。非法字符与超长键得到 `reports[entry 1][0]`、`reports[entry 2][0]`。12 项错误最多公开 8 项。合法形状的不可用报告有目标路径，已有一个有效报告后第二个无效显示该目标的 [1]。CONCLUDE 保留 reports[0]。原 mechanism、null、fault_targets[1] 和隐藏分支测试通过。未将映射策略推广到无关 Schema。

### R6　PASS　菜单与来源恢复建议

原 select_tools 只改写 record_topology 的参数说明，apply_topology 仍提示调用不可见的 record_evidence。现在两工具使用同一份已过滤的 available 菜单。当没有 record_evidence 时，复用 LIMITED_SOURCES 同时约束参数说明和 SOURCE_UNAVAILABLE 反馈，不改变底层校验。替换操作仍要求来源。预算和时效错误继续单独处理。

**轨迹**　test_source_guidance_matches_menu 的 Scoping 禁用原文样本实际菜单为 `inform, handoff, wait, recall_context, query_topology, record_topology, correct_topology, load_skill`。提交 E999 后，下一轮工具消息为 EXECUTED / FAILED，sources[0] 的 SOURCE_UNAVAILABLE 说明如下。

> Use an authorized current delivered source if available. Without one, supported changes cannot be made. Only for unresolved structure use task:question with basis unresolved and explain the gap in note.

脚本自行选择 task:question、unresolved 并解释缺口后才能完成本例写入。启用原文时保留记录 Evidence 的建议。禁用原文不会让原本被禁止的 E 引用重新合法。两个工具均测菜单与下一轮消息，未验证运行中热切换能力配置。

### R7　PASS　实质依据和 Result 来源契约

原 PARTIAL 缺项和业务拒绝使用不同说明，补齐 summary、unresolved 后只剩泛化的改参提示。case/tools.py 将同一条依据指引同时用于 diagnosis_validation 和 reject_result，未改业务接受条件。原两个来源描述包含 spans 或 stdout spans，修正模型可见文本，未变更 DirectBasisRef、DiagnosisRef 或其引用绑定。

**轨迹**　仅填 kind 时列出 summary、unresolved 和依据。补齐前两项仍缺依据，返回 PARTIAL_SUBSTANTIVE_BASIS_REQUIRED，SDK 工具消息含以下指引。

> Provide current delivered Evidence IDs or exact grounded Claim versions in sources, or map exact current hypothesis versions to delivered verification reports with substantive evidence in reports. No Result was saved.

实测 save_diagnosis Schema 在前后采样中递归去掉 description 后相等。两条新说明如下。

|位置|SDK description|
|---|---|
|sources|Current delivered Evidence IDs or exact grounded Claim versions for CONCLUDE or PARTIAL.|
|locations[].sources|Current delivered Evidence IDs or exact grounded Claim versions supporting this location.|

test_result_feedback 验证两处旧 span 被拒、直接 Evidence 合法、有实质依据的报告和已交付 grounded Claim 可分别保存、无支撑报告被拒、过期 Evidence 被拒、撤去 Claim 交付权限后被拒、修订 Hypothesis 后旧报告被拒。ABSTAIN 只需其本身要求的字段。test_runtime_evaluation、test_r2_incremental_hypothesis 复核独立验证与部分结案。未开展历史数据迁移。

## 3. 测试、失败与跳过

基线使用 dc3631ec 的独立 detached 工作树、同一解释器和复制的 .anthill/ctbench 归档。两侧全仓命令如下。

```sh
env -u OPENAI_API_KEY -u DEEPSEEK_API_KEY .venv/bin/python -m pytest -q -rsf --basetemp="$(mktemp -d)/t"
```

|范围|通过|失败|跳过|
|---|---:|---:|---:|
|dc3631ec 实测全仓|1360|22|31|
|最终四个直接相关模块，含 SDK 旁路抓取|73|0|0|
|最终专项回归，含上行|271|0|3|
|af4015fe 全仓，含专项|1406|22|31|

全仓增加 46 项通过。先复现后修改的记录如下。

- 第一批最初 10 失败、25 通过，修改后扩大验证至 50 通过。
- 第二批最初 9 失败、10 通过，修复后相关套件 104 通过、1 跳过。补两项终态保护后 test_tool_corrections 全部 21 项通过。
- 第三批最初 5 失败、14 通过，修复后扩大至 96 通过。另用离线 SDK 检查缺失节点的属性修订和撤回，分别返回 TARGET_UNAVAILABLE，路径为 replace_properties[0].property、retract_nodes[0]，无持久节点。
- 第四批初跑 4 失败、21 通过。其中一项是新测试把后续普通 WAIT 也当成旧报告拒绝，已精确定位第六轮并断言 RCA_REPORT_TARGET_MISMATCH。补充过期、授权和查询后两模块 27 通过。随后加测 4 个拓扑异常组合，四项修前均失败，修后包含于最终专项。
- 最终专项 3 项跳过来自 test_request_idempotency 和 test_repetition_feedback 的可选 Q37 归档。全仓 31 项跳过含 28 项可选归档或环境条件不满足、3 项缺 Playwright。未增加跳过或放宽权限。
- 两份全仓 pytest 输出的 FAILED、SKIPPED 行完全一致。另比较每份 193 行错误正文、出错语句和测试栈位置，归一化内存地址、随机 Hypothesis ID 和 test_runtime_evaluation.py 夹具移动一行产生的两个栈位置后无差异。22 项原有失败仍为 Prompt 断言 8、旧 GDA 写 Claim 假设 3、SQLite 25/33 不兼容 6、旧 span 引用 3、HTML SVG 断言 1、SDK 窗口大小 1。没有新增失败。全仓仍未全绿。
- `git diff --check dc3631ec..af4015fe` 和变更 Python 文件的 Ruff F 类检查通过。

专项复跑命令如下，需在支持花括号展开的 shell 运行。

```sh
env -u OPENAI_API_KEY -u DEEPSEEK_API_KEY .venv/bin/python -m pytest -q -rsf tests/integration/test_{tool_corrections,tool_failure_boundaries,topology_scan_accounting,result_feedback,runtime_evaluation,communication_v2,communication_runtime,hva_runtime,p30_nested_resource_budget,request_idempotency,configuration_anchor_authority,structural_assertions_k4,r2_incremental_hypothesis,actionable_feedback,agent_tool_interface_consolidation,topology_proposal_tools,q37_cli_feedback,repetition_feedback,runtime_domain_tools,interaction_correction,evidence_lifecycle}.py tests/unit/test_topology*.py
```

## 4. 工程复杂度与权限复核

1. 没有新增管理器、账本、持久表、运行状态、Agent 或工具。一个 ValueError 子类用于区分现有拓扑目标不可用分支，沿用原先直接调用者的异常契约。
2. 未建立平行授权路径。请求菜单和纠错共用 replyable_requests，来源建议直接依据已选菜单，执行仍走原有授权。动态键只对 PARTIAL 的 reports 映射特殊处理。
3. 归档沿用 bounded_lookup 和 reserve_tool，网络沿用原预留及 settle_tool。保存点只改变失败时回滚哪些写入，没有额外收费路径。
4. Host 未推断网络故障、选择证据、填充报告或修改 verdict。受限提示不会把 observed 自动改为 unresolved。
5. Agent 仍显式选择目标和依据。保留原有预算与终止优先级，纠错不会自动重发操作。
6. 未改变 Evidence、Topology、任务级 E–C–H 的存储、版本和所有权契约，也未变更两阶段结案、HVA 独立验证与准入。

## 5. Deferred Findings

- R8 保持暂缓。host/results.py 的冲突投影仍包含 owner 实例句柄，相关测试仍消费该字段。后续单独确认投影兼容性。
- reasoning/proposals.py 的 _BASIS 仍包含 spans 字样，case/result.py 的内部 FaultLocation.references 也有历史描述。后续需按各自消费者核对。本轮仅修改 SDK 的两个 Result 来源说明，未推广到认知图工具或恢复旧引用。
- 保留 REQUEST_CLOSED 兼容码。未知 ID 与真正关闭的请求在公开码上仍同名，调度按本人已交付历史与仍可回复的入站区分。若后续要拆分公开码，需一起核对历史回放及 SDK 断言。
- 归档、数据库历史版本及既有 22 项失败未在本轮整改。底层 SQLite COMMIT 故障和持续不可写不在本轮已验证范围内。

## 6. 合并门槛

|检查项|结论|核验依据|
|---|---|---|
|R1|PASS|扫描次数、持久用量、预留、写入与重复提交|
|R2|PASS|下一次 SDK、活跃绑定、恢复、一次关闭|
|R3|PASS|已知用量、错误边界、迟到与重启不重派|
|R4|PASS|明确领域错误、合法部分提交、未知异常回滚|
|R5|PASS|映射与数组路径、数量限制、安全投影|
|R6|PASS|两工具菜单、下一轮提示及合法操作|
|R7|PASS|真实 SDK 参数、业务依据、保存副作用|
|Architecture|PASS|变更审阅与角色、授权、隔离和结案回归|
|Regression|PASS|两侧全仓对照，无新增失败或跳过|

按本轮限定的九项增量门槛，建议提交独立合并审查。全仓 22 项既有失败及 31 项跳过仍须与发布条件分开评估。未执行合并。
