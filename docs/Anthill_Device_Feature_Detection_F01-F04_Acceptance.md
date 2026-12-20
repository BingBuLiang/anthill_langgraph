# F01–F04 离线复验

仓库内对应设计为 [Design-add.md §10.3](Anthill_Device_Feature_Detection_Design-add.md#103-补充验收子场景归入原-c01c37)。开始时 HEAD 已为 `b30d9e0d`，包含七个生产文件和 36 项补充测试。本轮只扩充 [test_ledger_repairs.py](../tests/integration/test_ledger_repairs.py) 并新增本报告。未修改生产代码、公共契约、调度、预算或 Context。未连接真实设备或付费模型。

## 根因与现有修复

| 项目 | 原缺陷和当前实现 | 验收观察 |
|---|---|---|
| F01 · C20、C31、C37 | 原先按活动 turn 判断，遗漏两轮之间的正文。Host `coverage._pending_config` 在正式范围内回查相关 RUNNING 读者最近一批反馈，按读取者、turn、ordinal、观测及字节窗口比对 origins 和 raw_spans。`dispatch._finish` 在结案事务内返回 INVESTIGATION_PENDING。 | HVA、Scoping 在并发度 1、2 下均拒绝过早结案并保留 R1。分页、缓存、无命中、索引、失败、已可见、未请求尾页和范围外对照通过。`history.confirm_delivery` 在同一事务内登记检测失败或暂存、补项和回执。 |
| F04 · C27、C37 | 原先 length 路径跳过动作后的恢复。`host/loop.py` 的 `_commit_model` 仅在决定继续截断纠错时执行 `retry_features(..., turn=turn)`，正常路径仍在 `_commit_actions` 恢复。 | 正常及可继续截断各检测两次，终止和超时仅一次。持续失败保留原窗口。SQLite 重开及新增的应用入口测试验证显式恢复，原设备配置只读一次。 |
| F03 · C12、C17 | 缺失父行曾导致只读投影 KeyError。`loop._prepare_turn` 在可写事务调用 `coverage.restore_ledger_devices`，只对孤行核实交接及成功登记，再用 `ensure_ledger_devices` 补 PENDING。`executor.validate_runtime_input` 只读复核。 | 功能行、说明和引用保持不变。重启幂等，指纹变化拒绝，DONE 不补。未知归属以 LEDGER_SCOPE_UNVERIFIED 阻止投影，未伪造范围。 |
| F02 · C25、C27、C28、C32 | 首来源去重曾丢失其他命中任务。`topology/feature_enrichment.py` 的 `confirmed_features` 和 `merge_features` 保留首来源及每个命中的 task_id、actor、origin。SQLite `pending_feature_snapshot` 读取同一事件。`coverage._sync_gap` 同时核查实际发现和正式范围内可见功能的同步缺口。 | 两种命中顺序、仅同伴命中、同观测不同窗口、不同观测和旧记录通过。拓扑写入、`host/features.publish_features` 补项及通知、清除暂存共享 savepoint。逐步注入合并、补项、入队失败后重开恢复，拓扑仅一份，旧判断保留。新增双任务均缺行用例确认各补一行，仅首来源收到通知。 |

**结构与路由边界。** `b30d9e0d` 已在 pending_features 事件上增加可选 sources，并对已关闭且可见的同名行定向通知，未自动重开或转发其他任务的观测 ID。旧事件无 sources 时读取空映射，无法还原历史中未记录的第二命中者，不重扫、不推断。本轮未新增或修改这些结构及路由，未核实历史审批记录。

## 复验结果

- 对照 `4fd3319a` 的独立 src 快照，选跑修复提交中的 23 项，4 通过、19 失败。其中 4 项因旧版缺少 pending_feature_snapshot，另 15 项涉及结案、截断恢复、孤行投影和同步缺口。
- 按 [C5 §4](Anthill_Device_Feature_Detection_C5_Acceptance.md#4-复跑) 模块清单追加 test_ledger_repairs.py。原 C01–C37 对应 10 个模块 164 项通过，补充模块最终 38 项通过，合计 **202 项通过**。含 C34 折叠与依据失效、Q37 历史动作重放。Q37 保留 R1，先返回 COVERAGE_REVIEW，后返回 COVERAGE_INCOMPLETE，41 条检测功能仍待查。
- 首跑全清单含原 36 项补充用例，615 通过、1 失败、4 跳过。按 C5 环境变量另跑其中 3 项归档和 Scoping 对照，再以最终 38 项替换原 36 项计数。去重后 **617 通过、4 失败、1 跳过**。失败均与 C5 记录一致。Scoping 提示词原句断言见 `test_scoping_topology_discovery_feedback.py:42`，3 个历史归档转换失败见 `test_q1_result_contract.py:115,118`。缺少 20261210-123608-Q37 私有 SDK，跳过 `test_configuration_fault_anchor.py:414`。未调整这些断言或归档。
- Ruff 与 git diff --check 通过。Pyright 在补充测试文件修改前后均为 11 项相同诊断，涉及原有参数推断、可空值和 JSON 类型，未改动。

**恢复限制。** 新增测试实测 `VerificationCaseApplication.recover_diagnosis` 在同一离线部署快照下可达并仅重试一次。`src/anthill/ctbench/session.py:291` 每次连接生成新 UUID，直接重连会在 `src/anthill/network/environment.py:67` 被 RECOVERY_DEPLOYMENT_CHANGED 拒绝。测试同时验证拒绝与复用原快照两条路径。若需跨连接恢复，建议独立审查静态回放部署标识的稳定性，保留部署一致性校验。
