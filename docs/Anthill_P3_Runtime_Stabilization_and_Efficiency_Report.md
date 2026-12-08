# Anthill P3 诊断运行时稳定性与效率验收

2026-12-08。S1–S4 已建立独立 Git checkpoint。联合免费回放使用手动 Q1 档案中的 22 对原始 SDK 请求与响应，以及 SQLite 中归档的 8 份只读 HTTP 材料。回放在新 Case 中重新执行 Scoping → GDA → HVA → REPORT → revise → respond，正式提交 `CORE_SW_01;Vlanif120;interface IP error`。真实 Provider 请求 **0 次**，费用 **USD 0**。

## 1. 基线与材料

| 项目 | 核定结果 |
| --- | --- |
| 开工 HEAD | `d3ddbd69027dd76242a3050429938261be3830e1`，分支 `feat/repair` |
| 开工工作树 | 已有 `.gitignore`、三份 P2/P3 实验文档、CA3 脚本及测试、原版 GDA Prompt 修改、Repair 文件删除和未跟踪的 `docs/archive_gda/` |
| 开工运行包 SHA-256 | `279a3b4b45180356fc05161672e69f596f9bdb3c6d02884262e0d8ecbbd4028c` |
| 验收运行包 SHA-256 | `2ca7905833a78187bfc3be84280bf5d7d5c45f1f35a2eca504752cb8c5a147b4`，按生产 `runtime_source_identity()` 计算。整个工作树仍记录 `dirty=true` |
| GDA Prompt SHA-256 | `48012feeaca10fce31228c591c754d3db916ccf10fd45fec652abad9adf941f6` |
| Scoping Prompt SHA-256 | `ae378f8a9c57195bc8988d7d1829f91bf14e295ca17b61a47ad460414366674e` |
| HVA Prompt SHA-256 | `c64e7cbecab37a0acc9243fefd6a40d7ce1930177444815ac5d7dc61276e6007` |
| 手动 Q1 运行 | `20261208-210334-Q1`。Trace 登记运行时 Git 为 `02877e7`、`dirty=true`，包指纹与开工工作树相同 |
| 历史 Q1 JSON SHA-256 | `62c1b56f04e9a4e4895d78638cc4dc86a8b93eb23809954c657446570c88cebb` |
| 历史 Q1 SQLite SHA-256 | `223986a7745193bcd379c9ccb0d454517b5b3d8d1ea801901af4277cc4f0ee0a` |
| 历史公开输入 SHA-256 | `e8dc3957e382be23ca28d6db6a14e173f0f3b4b511ccdfa4f2c3e55171c31c7b` |
| 历史 SDK 档案 SHA-256 | `5a19d44a769f1e8677fcabf70adb3c7726f7c6d8bf718602cf992cca0200585b`，按排序文件名、NUL 分隔符和各文件二进制 SHA-256 累加计算 |
| 历史 SDK System 摘要 | Scoping 0001 `fedd51a60a48ac67c247ace813366e36c49f858366e385f28f3261ebf79252e2`，GDA 0008 `81994cd8bd1b76ff6c3dfef2f835eee5b7562563f470b156d1b8d4c87973df5c`，HVA 0013 `2ff6522f705687bef5897a3797e79b41ed29a78809e4ab9005250d605d1303d9` |

开工依据是 [AGENTS.md](../AGENTS.md)、[P3 实施验收](Anthill_P3_Diagnostic_Response_and_Termination_Implementation_and_Acceptance_Report.md)、[P3 逆向核查](Anthill_P3_Diagnostic_Response_and_Termination_Reverse_Engineering_Report.md)、[03 §4、§8–11](Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md)、[04 §6–10](Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md)、[05 §4–7](Anthill_Diagnostic_Response_and_Termination_Specification.md) 及 [方式 C、D1–D4](Anthill_Post_P0_Harness_Remediation_Checklist.md)。真实档案只读。三份角色 Prompt、已有实验改动和 Repair 删除均保留在工作树原有位置。

## 2. S1 · Trace Consistency

Checkpoint `453591f`，+113 / −28。联合回放补充了 SQLite 对已交付 Span 的解析。

- **REPLACE / COLLAPSE** 普通 `pack()` 构建不负责全量 REPORT。运行期 HVA 使用 `prior_verification_reports` 接收已授权的适用反证，GDA 通过 HANDOFF 接收独立报告。手动 Q1 中 `REPORT:d2666e53aff70737c5eecbf5` 的保存、送达和采用都有权威记录，最终 CaseRunResult 却沿用了普通 Pack 的空默认。终态现在用 `finalize_diagnosis()` 从已保存报告和事件投影，`context_pack.prior_verification_reports` 列 GDA 实际收件，`diagnosis_stopped.verification_reports` 同时记录已经保存、尚未送达的报告。SQLite 恢复共用审计投影，当前适用性按恢复时的权限、版本和证据重核；终态快照记录停止当时的适用性。
- **REPLACE** 联合回放发现 Q1 REPORT 的六个 `span:` 均来自确认交付事件，其中一些没有独立保留到 `evidence_spans`。在线解析可从交付事件解析该身份，旧恢复只查保留表和 `receipt:` 键。恢复现在也查已确认、实质性 stdout 的 `evidence_ref`，并保留来源权限、Epoch、失效、范围和摘要核验。免费回放的正式报告在恢复后保持适用。
- **RETAIN** `span_id` 继续表示内容身份，内嵌 `span.retained_by/receipt_id` 表示保存或查到的 Span 来源。直接 Span 在 `anchor_bindings`、`basis_bindings` 另存 GDA 的 `citation_receipt_ids`。Claim 闭包保留原评价者引用来源，HVA 的正式 REPORT 保留自身独立证据及交付凭据。恢复旧 RCA 不补造 GDA 的 Receipt。实际消费者为 Case 结果 JSON、审计 Trace、SQLite 恢复与图导出。
- **验收** `test_c3_report_authority.py` 的 27 条用例覆盖已保存未交付、已交付未采用、revise 采用、正式响应采用、历史失效及同 Span 多角色 Receipt。Q1 0022 边界回放移除 GDA 的收据后，直接引用收到 `EVIDENCE_SPAN_NOT_DELIVERED`，归档中原 HVA 收据始终存在。联合回放核对 REPORT 只确认交付一次，审计增加的字段只用于终态和恢复。 [S1 生产提交](../src/anthill/case/orchestration/finalizer.py) · [恢复](../src/anthill/case/epistemic_recovery.py) · [报告准入验收](../tests/integration/test_c3_report_authority.py)

## 3. S2 · Response Friction

Checkpoint `103dcbb`，+226 / −57。

- **REPLACE** 此前 SDK 的 `explained_symptoms` 同时列字符串和带 ID 的对象，Host 虽能自动绑定，模型仍可被冗余分支引向 ID 复填。实际单症状 SDK Schema 只暴露恰好一条因果解释字符串，由 Host 绑定唯一 Task 症状。共同解释同一症状时，说明各所选机制的贡献，Host 将这条解释关联所选机制。多症状 Schema 要求对象形式及明确症状 ID，并保留 Host 对多机制关联的检查。历史对象形式仍可由现有 binder 和 Host 校验读取。
- **REPLACE** `basis`、`selected[].reports` 和 `selected[].hypothesis` 的实际 Schema 分别公布合法引用前缀。Host 继续聚合类型、送达资格、版本、当前性和报告检查。`REPORT:` 放入 `basis` 时指向正确字段，模型显式采用报告。症状身份绑定失败时，依赖它的覆盖项记作 `unchecked`。
- **REPLACE** CTBench Workbench 已给出 `fault_reasons_by_locator`。现在 `ResponseAnchor` 的实际 SDK Schema 提供公开分类枚举和对应定位的填写规则。Host 在验证来源、设备及条目后，仅在所选分类唯一要求端口且锚点唯一绑定接口时派生 `fault_port`。明确冲突在 `selected[i].anchor.fault_port` 拒绝。目的 IP 只在原有任务解析已提供唯一明确目的时派生。分类支持两类 locator 或锚点来源不足时，需要 Agent 选择合法值。公开题面给出类别和 locator，没有提供可机器核验的完整类别到配置对象约束，分类继续由 GDA 决定。通用诊断维持原格式。
- **DELETE / RETAIN** 删除 `DiagnosisDecisionProposal.causal_adequacy` 和 `investigation_value` 的生产字段。历史读取接受对应旧属性，输出当前合同。保留 `DecisionBasis` 的备选解释用途以及 `follow_up` 等实际 Presenter 消费字段。
- **验收** 同一历史 Q1 SDK 0021 实参的独立错误从 4 项降至 2 项。`DIAGNOSIS_BASIS_WRONG_TYPE` 和 `RCA_INVALID_SYMPTOM` 仍反馈，缺端口消失，症状覆盖进入 `unchecked`。将合法的 0022 改写为单条原因果说明，省略显式端口，Host 仍产出相同评分行；端口冲突、双 locator 歧义和缺 GDA Receipt 的负例仍拒绝。最终定向重跑 17 条通过。 [SDK Schema](../src/anthill/diagnosis/general_diagnosis/native_tools.py) · [Host 准入](../src/anthill/case/orchestration/decision_admission.py) · [边界回放](../tests/integration/test_p3_recorded_response.py)

对实际 SDK `respond` 函数对象使用紧凑 UTF-8 JSON 计量，递归统计各 `properties` 中的字段声明。历史 0021 为 **41 个、5,538 B**，本轮对应请求为 **38 个、6,973 B**。单症状字段自身从 259 B 降至 208 B。总字节增长主要来自公开分类闭集和字段说明。

| 样本 | 故障设备 | 配置对象 | 配置条目 | 分类 | 评分行 |
| --- | --- | --- | --- | --- | --- |
| 历史 P3 Run 01 | CORE_SW_01，匹配 | Vlanif120，匹配 | `ip address 10.1.120.253 255.255.255.0`，定位成功 | 选为 `loopback IP configuration conflict`，与评分不符 | `CORE_SW_01;10.1.120.253;loopback IP configuration conflict`，不匹配 |
| 手动 Q1 与本轮联合回放 | CORE_SW_01，匹配 | Vlanif120，匹配 | 同上，定位成功 | `interface IP error`，匹配 | `CORE_SW_01;Vlanif120;interface IP error`，按 CTBench 大小写与首尾空白口径匹配 |

## 4. S3 · Query Efficiency

Checkpoint `79f979a`，+402 / −39。

- **REPLACE** `EvidenceAccess.execute()` 原本用请求形状标记普通结构查询新颖性。相同参数可能返回更新后的结构，换一个查询选择器也可能只重复同一实体。动作级现在报告动作结果的新颖性，Scoping 轮次级报告这一次 SDK 确认的实际有用材料和本轮提交的拓扑变化。确认后按实体语义记结构新颖性。保留 `RESET`、`FREEZE`、`INCREMENT` 和原有两次停滞阈值。
- **REPLACE** 复用记录附着现有每主体 `EvidenceAccess`。结构查询核对参数、当前范围、权威拓扑、SQLite 材料水位、适用来源及可见确认。范围或权威变化后重新执行。Search 仍按显式 capture 及范围查询，复用前核对归档指纹和可见确认范围。新增 capture 可由同一业务搜索意图定位。相同显式 capture 在首次归档后可重试。分页、部分交付、失败、不可见、旧版本和权限变化走正常路径。复用继续消耗逻辑 `EVIDENCE_ACCESS`，归档扫描按真实执行计量。
- **RETAIN** 历史第 4 轮动作均为 false，但接收了第 3 轮读取的原文，因此轮次重置成立。第 5 轮之前把首次出现的查询形状记成动作进展，轮次没有实质新材料。新审计分别记录 `ACTION_RESULT` 及 `DELIVERED_RAW`、`DELIVERED_TOPOLOGY`、`COMMITTED_TOPOLOGY` 等依据。联合回放 1、3 轮提交了拓扑变化，2 轮确认原文与 Skill，第 4 轮只因原文重置。第 5、6 轮递增，第 7 轮按原阈值进入 return-only。
- **验收** 134 条定向通过。CTBench 结构对照固定动作得到 5 次请求，其中 3 次复用，后端执行由 5 降到 2。插入真实拓扑更新之后，同参请求仍执行并得到新关系。两组都使用 6 次 `EVIDENCE_ACCESS`、868 B 归档扫描、217 B 首次交付，且相同停滞门槛下收尾。单主体测试覆盖 search 复用、部分交付、范围变化、折叠恢复、跨 Assignment、权限及证据失效。 [查询路径](../src/anthill/case/evidence_access.py) · [Scoping 对照](../tests/integration/test_p3_scoping_execution.py)

## 5. S4 · Delivery Visibility

Checkpoint `c094c7b`，+168 / −73。

- **DELETE / RETAIN** `detail_requested` 只反映 Host 投影结构化事实时是否放宽摘要条目上限，无运行时交付消费者。删除误导性输出属性，保留 `ContextPackFocus.evidence_detail_ids` 的实际结构化明细行为和相应测试。
- **REPLACE** 授权 Observation 目录与超出常规观测摘要的 raw Evidence 目录直接显示归档元数据、角色 `seen`、合并后的历史确认范围和选中 Wire 的当前呈现范围。`seen` 延续 §6.2 的确认交付语义，`FULL + FOLDED` 表示已全量交付且当前无正文，`UNSEEN + FOLDED` 表示当前无正文且从未交付。第一次呈现可为 `UNSEEN + PRESENT`，确认后才累计覆盖。截断捕获及不完整范围保持 `PARTIAL`。认识采用仍来自实际 Claim、H、修订、REPORT 与正式响应的引用。
- **RETAIN** HVA 目录按自己的 Assignment 核定，显式 cue 优先放入有界观测投影，其余合法归档可发现并按需 restore。真实 Q1 GDA 两个窗口覆盖 4,785 B 的 interface brief，SDK 0021 中显示 `FULL / PRESENT` 和 `[[0,4785]]`。HVA 同一捕获可发现，SDK 0013 和 0016 均是 `UNSEEN / FOLDED`，确认范围和呈现范围都是空。新的独立 SDK 验收验证 HVA 主动恢复非 cue 材料后获得新 Receipt，无需设备读取。方式 C、32 KiB 工作集、首次字节计量和开放式认知职责继续适用。
- **验收** 82 条定向通过。覆盖分片合并、部分交付、角色独立、折叠与从未交付、授权禁止、非 cue 归档恢复及原有 REPORT 收尾。旧摘要测试从标志断言迁移到实际明细投影、摘要裁剪和未知引用拒绝。 [角色投影](../src/anthill/case/evidence_access.py) · [实际 SDK 测试](../tests/integration/test_p2_material_visibility.py)

## 6. 联合免费验收与效率

[回放入口](../scripts/run_p3_stabilization_replay.py) 从原始档案取得真实工具动作和 CTBench HTTP 回显。在新 Case 中按相同字节摘要、原始范围、配置对象和机制绑定重新生成 Case 本地引用。SDK 使用 OpenAI 客户端及 MockTransport。模型产出的机制、评估、理由、限制、定位和分类均沿用录制内容。回放生成的新 SDK 请求来自现行 Host；原始 SDK 请求保留作比较。档案从 Scoping 第 1 次进场开始，没有独立的 Provider 任务解释请求。首个 H 在 GDA 第 2 轮，首次 verify 在第 4 轮，合法委派在第 5 轮。HVA 六轮后正式报告，GDA 第 7 轮成功 revise，第 9 轮正式 complete。

| 指标 | 手动历史 | 本轮控制组，禁用查询复用 | 本轮联合回放 |
| --- | ---: | ---: | ---: |
| Scoping / GDA / HVA SDK 请求 | 7 / 9 / 6 | 7 / 9 / 6 | 7 / 9 / 6 |
| 成功进入 search 或 explore 的逻辑请求 | 11 | 11 | 11 |
| 同主体、同参数的额外请求 | 4 | 4 | 4 |
| 实际复用 / 查询后端执行 | 0 / 11 | 0 / 11 | 1 / 10 |
| search 归档扫描 | 11,326 B | 11,326 B | 8,494 B |
| EVIDENCE_ACCESS | 25 | 25 | 25 |
| ARCHIVE_SCAN_BYTES | 442,114 B | 442,114 B | 436,450 B |
| MODEL_RAW_BYTES 首次交付 | 34,751 B | 34,751 B | 34,751 B |
| SDK 派发原文总字节，含重呈现 | 208,130 B | 208,130 B | 208,130 B |
| Scoping 轮末连续无进展 | 0、0、0、0、1、2 | 0、0、0、0、1、2 | 0、0、0、0、1、2 |
| respond 拒绝次数 / 独立错误项 | 1 / 4 | 1 / 2 | 1 / 2 |

历史第 4 轮重复的邻居请求发生在拓扑更新之后，实际重新执行。第 6 轮与第 4 轮之间隔了一个工具结果交换，原查询结果离开当前呈现，继续执行。HVA 重复搜索命中 2,832 B 的完整、仍可见结果，省去原查询扫描和派发准备复验共 5,664 B。作用域缩放和分页等仍按独立判据处理。表中请求计数来自固定动作的工程对照，真实模型的调用次数、费用和诊断成功率需要独立实验。

[控制组指标](../.anthill/ctbench/p3-stabilization-free/acceptance-control/metrics.json) · [联合回放指标](../.anthill/ctbench/p3-stabilization-free/acceptance-current/metrics.json) · [正式 Trace](../.anthill/ctbench/p3-stabilization-free/acceptance-current/result.json) · [SQLite 恢复](../.anthill/ctbench/p3-stabilization-free/acceptance-current/recovered.json)

```sh
.venv/bin/python scripts/run_p3_stabilization_replay.py \
  .anthill/ctbench/20261208-210334-Q1 --run-dir .anthill/ctbench/p3-free-recheck

OPENAI_API_KEY=anthill-free-regression ANTHILL_STABILIZATION_Q1_REPLAY=1 \
  .venv/bin/python -m pytest -q --tb=short -o junit_family=legacy \
  --junitxml=.anthill/ctbench/p3-stabilization-free/acceptance.xml
```

最终全量 **1312 passed、1 skipped**，240.91 秒。从原基线增加 7 条测试实例，含 2 条显式启用的真实 Q1 结案边界回放。唯一跳过项为已有真实 Containerlab 发现测试。C07、T-X10 和 T-X11，以及 complete、partial、abstain、Claim 闭包、错误 REPORT 采用、事务回滚、未知提交、取消和 SQLite 恢复均通过。变更文件的 Ruff `F,B020`、Python 编译和 `git diff --check` 通过。没有移除安全用例。

第一次回归发现 Scoping 已计入的拓扑提交在下一轮 Workbench 呈现时又被计成进展，导致一条原有 Host-assisted handoff 变成自主 handoff。联合验收修正该重复计数，保留原断言，定向复核 5 条通过。一次未完成的并行验证中，Containerlab 模拟在设备发现阶段触发超时。最终全量顺序执行，该原用例通过。 [最终回归日志](../.anthill/ctbench/p3-stabilization-free/acceptance.log) · [逐项结果](../.anthill/ctbench/p3-stabilization-free/acceptance.xml)

### 仍待实验验证

手动成功样本与联合回放支持重复实地址与双 Master 的观察，HVA 自身保留了 VRRP 通告未到达和到达后未获接受之间的判别缺口。评分行匹配和正式结案均已核对，真实因果覆盖仍需要额外证据。结构查询复用采用保守的 Case 级权威范围，无关材料变化也可能触发重新执行。部分、分页和跨角色的结果优先走原执行路径。

## 7. 下一轮真实稳定性实验准备

先固定当前验收运行包指纹，三次 Case 使用同一个新冻结包、相同公开 Q1、配置和权限。生产入口使用原来的本地 CTBench 静态材料和实际三角色模型。历史使用 `deepseek-flash`、温度 0、thinking 关闭、非思考输出上限 6,000 token、600 秒 Case 时限。历史生产账本限额为 36 次 LLM、24 次设备读、64 次 Evidence Access、64 MiB 归档扫描、128 KiB 首次原文字节和 2 次 scope pivot。每次开始前核对包指纹、题面哈希、回放服务材料和真实 Provider 模型标识。记录环境如 `ANTHILL_MODEL_CONTEXT_TOKENS` 与 `TRACE_ACTION_TAGS`，三次取同一值。密钥由现有 `.env` 或环境注入。

```sh
.venv/bin/python -c 'from anthill.case.diagnosis_trace import runtime_source_identity; print(runtime_source_identity())'

export ANTHILL_DIAGNOSE=true
export ANTHILL_DEEPSEEK_THINKING=false
export OPENAI_BASE_URL=https://api.deepseek.com
anthill_expected_package=2ca7905833a78187bfc3be84280bf5d7d5c45f1f35a2eca504752cb8c5a147b4
for case_number in 01 02 03; do
  anthill_current_package=$(.venv/bin/python -c 'from anthill.case.diagnosis_trace import runtime_source_identity; print(runtime_source_identity()["package_sha256"])')
  test "$anthill_current_package" = "$anthill_expected_package" || break
  .venv/bin/python scripts/run_ctbench.py --question 1 \
    --server http://127.0.0.1:8030 --model deepseek-flash --archive-sdk \
    --run-dir ".anthill/ctbench/p3-stabilization-live/run-${case_number}" || break
done
```

历史 22 次调用共 525,285 输入 token，其中 202,752 缓存命中，输出 9,619 token。按当前 Flash 价目和相同用量估算，单 Case 约 USD 0.055–0.110，三次约 USD 0.164–0.329。若相同输入量全部按峰时未命中估算，三次约 USD 0.507。使用每 Case 36 次调用、每次历史最高 35,459 输入 token、6,000 输出 token 以及峰时无缓存的压力估算，三次约 USD 1.93。输入长度仍取历史假设，生产入口没有按美元强制截断。真实登记以 SDK 用量和账单为准。 [DeepSeek 官方价目](https://api-docs.deepseek.com/quick_start/pricing/)

逐 Case 记录各角色请求次数、重复查询和停滞轮次、首个 H 和 Goal、实际 HVA 启动和 REPORT 保存/送达、GDA 反馈采用、正式响应或执行停止、机械纠偏、设备/对象/条目/分类/评分行五项、因果依据与未决条件，以及输入/输出 token、缓存、耗时和账单估算。上述真实实验留待授权。
