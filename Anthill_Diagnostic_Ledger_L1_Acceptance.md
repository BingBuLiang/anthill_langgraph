# Diagnostic Ledger L1 阶段验收记录

基线为 `feat/repair` 的 `2ad70cc5`，交付分支为 `codex/diagnostic-ledger-l1`。依据 [DD v1.0](./docs/上下文管理/Anthill_Diagnostic_Ledger_L1_DD-v1.0.md) 与 [IP v1.0](./docs/上下文管理/Anthill_Diagnostic_Ledger_L1_IP-v1.0.md) 实施 M1–M6。本记录单独保存，冻结的设计和计划未改动。

**结论**　专项离线验证通过。扩展回归仍有基线失败，M7 未运行，不能宣称 L1 整体验收通过或进入 L2。

## 变更与使用

生产文件相对于 `src/anthill/`，以下跨层改动对应 IP §2、§5 的明确范围。

| 阶段 | 文件 | 行为 |
|---|---|---|
| M1 | `infrastructure/storage/sqlite_schema.py`、`infrastructure/storage/sqlite_store.py` | Schema 36 → 37。任务表保留交接范围，增加高水位。身份表的三类部分唯一索引和进度表复合外键保证隔离。写事务核验序列，保存点回滚清除核验标记。普通读取不修复。 |
| M2–M3 | `case/ledger.py`、`agents/definitions/diagnosis.md` | `LedgerWrite.locator` 按批前映射解析，合成 `LedgerEntry` 后统一复核。所有者可使用内部 `resolve_ledger_item` 获得不可变快照。未增加 Agent 工具。 |
| M4 | `host/loop.py`、`host/coverage.py` | 重启先核验身份及成功调用，再恢复上下文和功能重试。按原始工具参数、调用位置、所有者和有序回执核对登记范围。缺进度恢复为原号待查。补录和正常拒绝一同提交，局部失败回滚补录。 |
| M5–M6 | `context/ledger.py`、`context/projection.py`、`host/coverage.py`、`host/dispatch.py` | GDA 读取 TASK 列表与 DEVICE 分组。HVA 只见原委托设备概要。完整检查读取全部登记目标和应有设备范围，核对说明和全部依据。部分诊断和弃权仅保留原设备提醒条件。 |

原有设备写法仍需显式提供 `feature`，整体为 `null`。下例取自离线混批测试，已登记 B 整体 I1 与 TASK Path I2。D 整体隐式补为 I3。

```json
{"items":[{"item_id":"I2","status":"PENDING"},{"device":"D","feature":"Path","status":"PENDING"},{"device":"B","feature":null,"status":"PENDING"}]}
```

原生工具回执为 `{"status":"UPDATED","entries_changed":2,"item_ids":["I2","I4","I1"]}`。逆序重发返回 `UNCHANGED`、0 和 `["I1","I4","I2"]`。新增业务目标可用 `{"scope":"TASK","feature":"Path","status":"PENDING"}`。按名写入可能重开。省略说明或引用时继承，空串和空列表分别清空。当前 SDK 保留 JSON 中的省略和显式空值，未发现强制补空通道，未把其他显式 null 当缺省。未测试其他供应商自动补空的兼容性。

展示限长是本次实现选择。第一级保留短号、名称和状态，第二级折叠已处理的功能与 TASK，对过长的组保留原顺序前 24 条可见记录，设备整体占一条。分别统计省略项和全部未关闭项。首次提醒最多展示 64 项，后续完整检查最多列 5 个阻塞目标，并说明省略数。重建使用原 SCP 预算和复核流程，覆盖检查不依赖展示行数。

不迁移旧库。未改角色工具授权、HVA 委托、E/C/H 交付和版本资格、WS 与 SCP 核心算法、调度策略、RCA 和结果准入，未执行修复。原有审计稿、运行脚本、运行说明和实验产物未纳入交付。

## 离线复验

在仓库根目录运行。文件库由 pytest 隔离，SDK 通过 MockTransport 提供可控响应。旧 Q37 回放依赖本机历史归档。本轮有归档，未跳过该用例。

```bash
.venv/bin/python -m pytest -q tests/integration/test_ledger_l1.py
.venv/bin/python -m pytest -q tests/integration/test_{diagnostic_ledger,ledger_l1,ledger_c3,ledger_c4,ledger_w2,feature_recovery}.py tests/unit/test_sqlite_domain_store.py --tb=short
.venv/bin/python -m pytest -q tests/integration/test_{ledger_c5,ledger_repairs,ledger_w3,ledger_w4,device_features,provider_recovery,diagnosis_closure}.py tests/diagnosis/test_agent_roles.py --tb=short
```

第一条是第二条的子集，21 项全部通过。第二条 155 项全部通过，第三条 158 项通过、12 项失败。两组去重合计 **313 通过、12 失败**，失败用例名均出现在基线中。未运行仓库全量测试。其余证据见下表，测试文件除指定外位于 `tests/integration/`。

| 场景 | 可复核的实际结果 | 证据位置 |
|---|---|---|
| M1-A–E，01/03/04 | 非空 33、36 库读写打开均拒绝且字节不变。并发同键复用，异键分别为 I3、I6。50 台设备、500 个功能共 550 项，重复补录零变更，一次序列核验。撤销分配后下一项为 I551。 | `tests/unit/test_sqlite_domain_store.py` 的 ledger 用例、`test_diagnostic_ledger.py` 的 schema 和交接用例 |
| M2-A–F，02/03/05/06/12/14 | 两个任务的 I1 独立，非所有者拒绝。按 ID 更新设备仍需可读拓扑。跨状态继承，空白说明、重复定位、猜号、非法引用整批拒绝。 | `test_ledger_l1.py` 的 task_local、eligibility，`test_ledger_c3.py`、`test_ledger_w2.py` |
| M3-A–F，01/03/12/14 | 出站 Schema 只统一要求 status，三种定位在 Ledger 逐行校验。混批回执与持久化顺序一致，零变更不计进展。分配 I3 后、写进度前中断，重开仅剩 I1，父项及原判断修改一同撤销。 | `test_ledger_l1.py` 的 wire_ids、allocation_interruption，`test_diagnostic_ledger.py` 的 handoff_batch、transaction_fault |
| M4-A–G，04/09/10 | 重试 OSPF 前核验。正常副本新增 I20，I19 丢失、高水位同步回退、孤立进度、回执错位均阻止重试。补录后新连接可读 I2 并按号更新。局部异常或外层提交前中断均只保留 I1、高水位 1，无补录提醒。 | `test_ledger_l1.py` 的 recovery_before、finish_supplement、task_blocks，`test_feature_recovery.py`、`test_ledger_repairs.py` 的 orphan，`test_ledger_c4.py` 的 restore_missing |
| M5-A–F，07/11/13 | 100 TASK、100 DEVICE 的模型输入实际触发两级压缩。两个未关闭项及六个缺依据项经两轮反馈逐一修正。另测已修订 Claim 的原号、原状态、失效标志、拒绝继承和清空重开。仅索引 E1 拒绝，交付后正文移出仍可引用并复核。 | `test_ledger_l1.py` 的 two_hundred、stale_claim、body_eviction，`test_ledger_c5.py` 的 compact_review，`test_provider_recovery.py`、`test_ledger_w3.py`、`test_ledger_w4.py` 的容量和发送复核 |
| M6-A–F，07/10/13 | 三种未关闭 TASK 和缺进度 TASK 阻塞完整结案，纠正后完成。设备实例独立阻塞。仅 TASK 待查时部分诊断和弃权可完成。其他结果条件仍独立检查。 | `test_ledger_l1.py` 的 task_blocks、other_results，`test_ledger_c4.py`、`test_ledger_w2.py`、`test_diagnosis_closure.py` |

**容量回归的变化**　原有预算样本全部保留。增加 ID 后，W3 的 41,000 字节样本需要二级压缩，新增 42,000 样本逐行验证一级压缩。W4 的 41,000、43,000 样本现可投递完整 60 项提醒，压缩视图另列 37 项省略，40,000 样本仍验证超限不发送且提醒待投递。未改运行预算。

## 未解决事项和真实验收

基线的原 Ledger、设备发现组为 153 通过、12 失败。另用相同 HEAD 的独立源码副本和本地题面复核角色、结案、供应商恢复、功能恢复组，61 通过、3 失败。以下保留失败断言，未修改无关组件。

| 测试文件 | 基线与本轮均失败的场景 |
|---|---|
| `test_ledger_repairs.py` | `test_finish_between_read_and_input` 的 verifier 两种并发度、`test_suspended_reader_resumes_delivery` 的 wait 两种并发度均未取得预期发现事件。另有 `test_folded_review_then_expired_basis` 未完成结案。 |
| `test_ledger_w3.py` | `test_indirect_claim_index_then_inspect_and_supplement` 收到拒绝，`test_ledger_does_not_renew_expired_evidence` 未观察到第二次动作，`test_folded_ledger_update_does_not_recreate_closed_state` 缺 history_index。 |
| `test_device_features.py` | `test_cli_without_confirmed_config[unconfirmed]` 报未确认的驻留覆盖。 |
| `test_diagnosis_closure.py`、`tests/diagnosis/test_agent_roles.py` | multi 结案、GDA 方法说明、位置依据三处原有提示词逐字断言不匹配。 |

这些失败限制对旧场景的全量验收。表中记录的是失败现象，未据此推断应修改 WS、工具授权或提示词其他章节。大账本的缺依据、单项 Claim 版本修订分别验证，未在同一压力场景复现多条 Claim 同时修订。四个新增身份入口共用恢复前核验，损坏重启以实际待重试功能发现为首入口，未逐入口穷举所有损坏组合。

M7-A–E 未运行。只读核对 `public_revision/public/index.json` 中 RCA 公开号 39 对应原题 51，场景 `53e5d5fb-6577-4d2c-b097-7c97480a66dd`。题面为 HQ_PROC_PC01 到 SH_FAC_PC01，回显 `devices_outputs/RCA/39/AGG_SW_04/display_interface_brief.txt` 第 269–270 行有候选直连与 AP 上联。未修改题库或运行入口，未启动服务、调用真实模型或生成真实 Case。按 IP M7.2，真实验收仍需单独授权题集与题号映射、模型、费用上限、轮次、超时和运行环境。GDA 自主登记与判断均未观察，L2 待评估。
