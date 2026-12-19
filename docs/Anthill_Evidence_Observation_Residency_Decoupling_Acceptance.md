# Anthill 证据选段与 Observation 原文驻留解耦验收

分支 `codex/evidence-observation-residency`，A 基线 `feat/repair@95a104f8`，B 实现与测试 `23851708`。按最后补充的空数组契约验收。本轮范围限于选段与窗口驻留，未合并。

## 1. 结论与原问题

[上一轮验收第 5 节](Anthill_Agent_Tool_Description_Refinement_Acceptance.md#5-record_evidence-窗口释放专项核查只读)记录了 A 的行为。提交一小段 NAT 配置后，同一 Agent 先前看到的 O1 中 ACL、OSPF、VRRP 全部折叠，空选段和重复选段也会触发。原始归档一直存在，成本发生在再次定位、读取和交付。

**已验证**　B 取消了这个触发条件。充足容量下，四阶段调查少 3 次恢复，累计 SDK 请求减少 131,100 字节，但发送的原文从 5,982 增至 22,752 字节。紧容量下两侧均恢复 3 次，B 的归档底层读取次数反而增加。不能据此推断模型账单一定降低。

|新调用|业务结果|原文驻留|
|---|---|---|
|合法新范围|RECORDED，返回实际 E ID|不触发释放|
|同一范围再次提交|UNCHANGED，复用原 E ID|不触发释放|
|合法 []|UNCHANGED，evidence_refs 为空，未新增证据|不触发释放，不代表消化完毕或证明缺失|
|非法范围|原有拒绝，整批不写入|不触发释放|

所有情形仍受正常容量、时效和访问规则约束。

## 2. 调用链与变更边界

下列路径相对 `src/anthill/`，行号以 B 为准。生产只改 3 个文件。

1. `host/executor.py:134` 注册 RecordEvidence。原有校验与 dispatch 事务继续生效。`evidence/tools.py:145–159,238–281` 更新说明，在授权、当前版本与有效期检查通过后对 [] 收取原有一次 EVIDENCE_ACCESS 并提前返回。非空范围照旧预留、扫描、解析范围、按差集计量并调用 register_span。没有新增错误类型或状态。
2. A 在 `context/history.py:350–363` 按成功事件的 observation_id 删除该 Agent 先前的 window，并在投影标记 SCP。B 的 `project_history:341–369` 只收集已选 E 引用并按原顺序收集原文，保留相同材料替换、权限时效复核、分段和退出集合。`history.py:438–474,649–662` 保留 CONTEXT_LIMIT、REPLACED、restore 与 inspect_evidence 定位，把空回执改为 `No new evidence was created.`。
3. `context/projection.py:177–235,240–271` 继续复用覆盖 E 的窗口，正文重叠只补缺口。`host/history.py:15,183,269` 负责实际交付和凭据。可见、已交付、当前合法引用仍分别判定。未修改这两个文件。
4. `evidence/windows.py:224–252` 的选段记录参与计量去重，保留。`evidence/tools.py:331–551` 恢复仍要核验来源、权限、预算和时效。未修改归档生命周期、EvidenceSpan、跨角色披露、Host 预算与事务、R1–R7、角色 Prompt、其他工具或 Diagnostic Ledger。

### 容量边界的必要适配

只去掉主动释放后，未改动的 `test_fold_repeat_restore_and_finish_multiple_results` 在第 6 次请求之后触发 CONTEXT_BLOCKED。测试要求两份观测正文不能同时驻留。当一份 E 与窗口完全同区间时，单独折叠窗口会由 E 补回相同正文，单独折叠 E 仍有窗口，单项尝试均无法降低测量值。

**实际额外变更**　`context/checkpoint.py:1068–1080` 在原有单项退出和缩短尝试仍无法满足容量时，通过既有 trial 同时尝试退出完全同区间的 stdout 窗口与 E。只考虑已交付、仍可见、原始标识匹配且不属最新轮的两个引用。继续受材料保护、测量改善和检查点验证约束。仅增加这一种容量候选，不调整门槛、计数器、原有尝试顺序或持久化格式。原测试不改即可结案。没有按记录事件触发退出，也未扩展到任意重叠区间。

## 3. 空选段与历史

`line_ranges` 仍必填，仍为原有行号对数组，无 minItems 新约束。[] 不做归档内容读取，仍校验 Observation 及授权，预算不足不能绕过访问额度。无权限、过期和不存在分别实测 EVIDENCE_UNAVAILABLE、EVIDENCE_VERSION_MISMATCH、EVIDENCE_UNAVAILABLE。旧 `[[]]` 仍是非法行号对。

补充对照使用已有 E1 的 13 字节 O1，统计空选段执行本身的增量。两侧均返回空引用列表，仍只有 E1 且原凭据有效。

|组别|状态|EVIDENCE_ACCESS|底层读取|ARCHIVE_SCAN_BYTES|MODEL_RAW_BYTES|
|---|---|---:|---:|---:|---:|
|A|RECORDED|1|1|13|0|
|B|UNCHANGED|1|0|0|0|

**跨版本实测**　A 创建 SQLite Case，读两行，成功空选，确认先前正文折叠，再记录第一行并确认交付。B 用只读连接重开同一库并调用 load_context。第二行在容量允许时重新可见，历史事件、已交付引用集和已用预算与 A 快照一致，E1 仍已交付。没有重发工具或写回历史。新投影不再宣称已释放，持久化的历史成功事实不改。此次覆盖合成旧库只读重开，不代表验证所有历史库格式或所有中断点。

## 4. 离线 A/B 方法与成本

A 为独立 detached worktree，B 为当前分支。相同虚拟环境、GDA、默认运行预算、静态离线 RecordedInventory、EXAMPLE 的 ip addr 命令、单次模拟后端读取、8,192 上下文配置及相同固定输入计数夹具。通过实际 SDK 请求体上限施加字节压力。无付费模型或真实设备。四行依次为以下文本，均以 LF 结尾，第五行为 # 加 5,600 个 z 和 LF，总计 5,688 字节。

```text
nat outbound 2000
acl number 2000
ospf 1 router-id 192.0.2.1
vrrp vrid 1 priority 110
```

在 test_ca_a_structural_discovery.run_captures 中读取 O1，逐轮检查实际 SDK 工具正文。依次摘录第 1、2、3 行，看到第 4 行结束。下一目标不可见才按 `read_observation(observation="O1", lines=[i,i])` 恢复。重复场景上限 120,000，按已知相同坐标连续选第 1 行两次，再检查 ACL。两侧都先 RECORDED 后 UNCHANGED。A 第二次摘录前仍有 NAT 的 E 正文，但原始窗口已经退出。

统计从首次发出读命令的 SDK 请求到最后调查决定 WAIT 的请求，含首尾，不含之后的调度。字节均为实测字节。工具和 messages 分列为紧凑 UTF-8 JSON，后者含系统提示、历史、工具回执和当前上下文。总请求与峰值取 httpx MockTransport 实际序列化请求。原文累计按每轮工具正文与 evidence_bodies 的 UTF-8 内容求和，含跨轮重现。MODEL_RAW_BYTES 是账本增量，原文重复呈现不重复计入该项。

|指标|充足 A|充足 B|受限 A|受限 B|重复 A|重复 B|
|---|---:|---:|---:|---:|---:|---:|
|请求上限|120000|120000|50700|50700|120000|120000|
|SDK 请求数|8|5|8|8|5|4|
|read_cli 模拟物理调用|1|1|1|1|1|1|
|record_evidence|3|3|3|3|2|2|
|read_observation 恢复|3|0|3|3|1|0|
|归档底层读取总次数|138|63|138|170|55|37|
|其中 O1 正文字节长度的读取|137|62|137|169|54|36|
|EVIDENCE_ACCESS|6|3|6|6|3|2|
|ARCHIVE_SCAN_BYTES|39816|22752|39816|39816|22752|17064|
|MODEL_RAW_BYTES|5688|5688|5688|5688|5688|5688|
|SDK 原文累计|5982|22752|5982|5982|5758|17064|
|tools 累计|170112|106200|170112|169920|106320|84960|
|messages 累计|210101|143219|210101|205391|124609|110213|
|完整 SDK 累计|381029|249929|381029|376127|231439|195581|
|单轮峰值|50375|53580|50375|49844|49868|51568|
|选段触发窗口退出|3|0|3|0|1|0|
|容量触发窗口退出|0|0|0|1|0|0|
|历史整轮折叠|0|0|0|0|0|0|

底层读取取 RawOutputStore._read 成功次数，含完整性验证、历史投影和容量试算，包含每组另一次 5,785 字节读取。它不等于物理磁盘 I/O 次数或预算计费次数。窗口退出按首次出现的不同 restore 区间计数，结合检查点 exits 与 folded 核实。受限 B 唯一一次容量退出为 window:O1:0:5688。受限 B 多 32 次底层读取，按实现推测与投影试算和保留更多窗口有关，未将每次读取归因到具体调用栈。

### SDK 逐轮对照

|场景|NAT|ACL|OSPF|VRRP|
|---|---|---|---|---|
|充足 A|可见|恢复后可见|恢复后可见|恢复后可见|
|充足 B|可见|可见|可见|可见|
|受限 A、B|可见|恢复后可见|恢复后可见|恢复后可见|
|重复 A|第二次仅 E 正文|恢复后可见|未调查|未调查|
|重复 B|两次原窗均可见|可见|未调查|未调查|

充足场景第 3 次 SDK 请求即 NAT 摘录后，A 的旧工具结果仅保留位置 `{"restore":{"observation":"O1","byte_range":[0,5688]}}` 等元数据，另有 18 字节 E1。B 的 `window:O1:0:5688` 仍含四行原文，E1 由覆盖窗口交付。受限 B 同轮退回定位，下一轮以全局行 [2,2] 恢复 16 字节 ACL。各次完整请求大小如下。

- 充足及受限 A 均为 43101、49868、45651、46243、47707、48310、49774、50375。
- 充足 B 为 43077、49844、51092、52336、53580。
- 受限 B 为 43077、49844、45472、46064、46898、47501、48335、48936。
- 重复 A 为 43101、49868、45651、46127、46692。重复 B 为 43077、49844、51092、51568。

## 5. SDK 接口兼容性

基线与最终各 62 项离线捕获测试通过，按角色、入站/出站/强制状态、命令和原文能力分为相同 20 组，覆盖 24 个工具。A 与上一轮保存的 [SDK 快照](Anthill_Agent_Tool_Schema_Final.json) 相等。两侧完整 tools 数组递归仅去掉 description 后逐组深比较相等。以键排序、紧凑 JSON 计算的结构 SHA-256 均为 `1be07926234b01b3bdbe984adf2b97a98b10be469070bf4ab147303f49f6a1df`。再仅替换以下两处描述，完整数组也相等。上一轮历史快照未覆盖。

**record_evidence**

```text
Record minimal sufficient excerpts from an authorized observation in the shared
Evidence Pool. Use separate ranges for disjoint excerpts. Invalid ranges reject
the whole batch. Cite returned Evidence IDs only after delivery.
An empty selection records no evidence and does not establish absence.
Recording evidence never releases observation windows. Context limits still apply.
```

**line_ranges**

```text
Inclusive [first, last] pairs using global line numbers starting at 1. Include relevant facts and necessary context. Use [] to select nothing.
```

## 6. 验收矩阵

新增 `tests/integration/test_evidence_residency.py` 四项。以下引用 SDK 表示检查发送的请求或从其工具消息恢复的反馈，存储断言仅用于补充。A/B、空操作计量、跨版本和 Schema 采样用仓库外临时脚本，未引入常驻实验设施。

|编号|实测路径|结果|
|---|---|---|
|T1–T3|test_same_batch_read_and_repeated_selection 与 A/B|SDK 全窗仍含 ACL，两次选段返回同一 E1，RECORDED 后 UNCHANGED，账本不重复计原文|
|T4|test_batch_selection_keeps_prior_windows|越界整批拒绝，无写入，下一次请求原文仍在，纠正后可成功|
|T5|test_empty_ranges_never_read_archive_or_grant_receipts、空操作对照与分页测试|合法 [] 通过，底层读取哨兵未触发，无新 E、无新凭据，原窗口与既有 E1 保留，其他来源仍被拒绝|
|T6|test_three_writers_one_pool_and_reverse_report|三角色使用同一 O1，各自窗口保留，接收方主动恢复前看不到未共享的整窗，反向报告及交付有效|
|T7–T8|test_selection_allows_capacity_exit_and_restore、双结果结案、受限组|正常退出，保留定位，按行恢复，未重复设备读取|
|T9–T10|test_restore_checks_authorization_and_scan_budget、test_scp_keeps_authorized_capture_without_recharging_and_drops_revocation|越权和时效拒绝，扫描额度耗尽拒绝，已扫描 8 字节未超额，E1 凭据保留|
|T11|同批选段和 ip route，空选段和已可见再读|反馈及 O1、O2 顺序一致。已可见返回 ALREADY_VISIBLE|
|T12|A 建库 B 只读重开、test_exact_anchor_reused_across_restart、Q1 回放窗口断言|无历史重执行，确认原 E1 依据与旧空选事实。Q1 后续角色断言仍失败，见下|
|T13|MockTransport 捕获、受限组与新增边界用例|实际发送字节未超 50,700。旧 60,000 用例的窗口大小断言仍属基线失败|
|T14|test_historical_inspection_is_not_a_current_grant、跨角色报告、重复选段|历史材料未重获当前资格，仍要求实际交付、授权及版本有效|

### 因新契约调整的八项原有测试

|文件及原测试名|修改和保留的检查|
|---|---|
|test_context_second_pass.py · test_receipt_survives_scp_and_recall|改名 test_receipt_survives_empty_selection_and_recall。当前前缀仍是 0–1200，回忆保留原 0–2400 与已交付、剩余区间|
|test_context_third_pass.py · test_scp_records_closed_and_unseen_without_reopening|改名 test_empty_selection_preserves_partial_window_and_unseen_range。SCP 关闭改为前缀驻留、剩余区间仍为 CONTEXT_LIMIT，继续检查 checkpoint_ref|
|test_evidence_lifecycle.py · test_batch_selection_replaces_only_prior_windows|改名 test_batch_selection_keeps_prior_windows。保留未选行，验证空选后再读、消息配对、原子拒绝、去重和 Claim 使用|
|同文件 · test_three_writers_one_pool_and_reverse_report|原文保留时 inspect 可指向可见窗口，保留交接、任务隔离、E 数量、反向报告与凭据检查|
|同文件 · test_registered_evidence_role_without_diagnosis_tools|正文由原窗覆盖，仍核对自定义角色、E1、搜索与 inspect 定位|
|同文件 · test_release_first_page_does_not_skip_unread_lines|改名 test_empty_selection_does_not_skip_unread_lines。第一页可见，仍准确续读第二行、保留 PARTIAL 且不重复正文|
|test_evidence_pool.py · test_global_lines_and_explicit_large_selection|原先直接检查独立 E 全文，现检查 covered_by、分段边界与重组全文，继续核对 inspect、非法输入和存储|
|test_q1_context_retention.py · test_q1_sdk_replay_retains_observations_and_allows_correction|提交 `4d2b8a77` 仅将第 22 轮起只剩 O3、O4 改为逐字比较 O1–O4。此用例原本失败，初跑提前停在旧释放断言。更新后通过驻留检查，回到原有认知节点数断言。未改变 GDA 权限或认知预期|

## 7. 回归结果与限制

在相同虚拟环境、相同本地 CTBench 归档副本和独立临时目录运行 `.venv/bin/python -m pytest -q -rsf`。定向组覆盖 Evidence Pool、访问、生命周期、驻留、Context v0.2 至第四轮、默认保留、工具边界与扫描计量、通信、反馈、结果及增量假设，并单列双结果结案和压力恢复。各组有重叠，不相加。

|组别|通过|失败|跳过|
|---|---:|---:|---:|
|全仓 A|1406|22|31|
|全仓 B（含 Q1 驻留断言更新）|1410|22|31|
|B 定向回归|250|0|0|
|SDK 菜单捕获 A、B 各|62|0|0|
|成本场景 A、B 各|3|0|0|

最终 FAILED、SKIPPED 清单逐行相同。去除内存地址和随机 Hypothesis ID 差异后，106 行 pytest 错误正文也相同。原有失败涉及角色 Prompt 8、GDA 写 Claim 的历史预期 3、SQLite 旧库版本 6、旧 span 3、SVG 1、SDK 窗口长度 1。跳过为缺少本地私有轨迹或材料 28、缺 Playwright 3。没有新增失败，全仓仍未全绿。

**根据实现推导**　未来授权和时效允许时，原本因选段退出的材料可能在重新投影时出现。容量管理、历史替换和已确认检查点仍会限制驻留。当前实现不批量恢复旧窗口，不更新以往 SDK 交付记录。

**未验证与未处理**　没有使用真实设备、付费模型或真实 Token 账单。未验证真实诊断成功率、不同模型主动恢复概率、长 Case 的平均延迟及成本。底层读取增加的性能影响、复杂多段重叠的容量行为、历史失败清理及旧设计文档中有关自动释放的表述，留待单独评估。原验收和设计资料保留为历史依据，当前契约以本报告为准。未扩展 Context 或 Evidence Pool 的其他能力。
