# Anthill Evidence 完整覆盖与投影去重验收

**B1、R1 专项通过。** Q37 三个请求的离线重建通过投影重验和材料确认检查。扩展离线回归共 383 项，382 项通过，1 项在修改前的生产代码上同样失败。生产代码仅改 [context/projection.py](src/anthill/context/projection.py)，新增 11 行、删除 2 行，净增 9 行。

## 1. 判据与问题位置

依据 [投影策略 v2.1](docs/Anthill_Context_Projection_Strategy.md) §7.2、§9.3、§12.3 第 359–361、427–428、525 行，[上下文算法 v0.2](docs/Anthill_Context_Management_Algorithm-v0.2.md) §4.6、§4.7、§7.4 第 239–256、426–448 行，[Evidence Pool](docs/core_design/1.%20Anthill_Evidence_Pool_Design.md) §3.5 第 139–145 行和 [E–C–H v1.1](docs/core_design/3.%20Anthill_ECH_Graph_Specification_v1.1.md) §5.2 第 185–195 行。保留各 E 的锚点和来源，已完整覆盖的正文只展示一次，真实交付、授权、适用性仍由 Host 核验。工作区对应复核稿为 [Anthill_Evidence_Projection_Design_Audit.md](Anthill_Evidence_Projection_Design_Audit.md)，未找到带 (1) 的同名副本。

- **B1**。当前实例的授权目录为内部 evidence_index。原 _project_evidence 仅对 partial、分段选中项及 withheld 补查范围。普通定位项可能没有进入 material_refs，导致 presentation 和最终确认都没有对该 E 检查完整覆盖。
- **R1**。[原文附加逻辑](src/anthill/context/projection.py#L230) 的 covered 只免新增采集费，后续仍会追加正文。本轮在其调用前排除已由独立原文充分证明的自动副本，保留原函数处理未覆盖材料。
- **材料关联**。[project_history 与 record_coverage](src/anthill/context/history.py#L349) 第 58、428–445 行记录当前可见范围。[host/history.py](src/anthill/host/history.py#L55) 的 projected_results、raw_spans 第 55–73、102–152 行取本请求实际呈现的字节。covered_spans 第 155–175 行按 Observation 和流核对连续区间及 E 的 SHA-256。来源权限、版本和归档一致性仍经 [verified_restore、evidence_source、material](src/anthill/evidence/sources.py#L22) 校验。

## 2. 两处修改

**先修 B1**。[project_context.presentation](src/anthill/context/projection.py#L346) 原先使用 `resident = set(covered_spans(tx, case_id, slices, pins))`。现在先从 present 后的本次视图提取实际字节，再扩大待验证 ID 集合。只有通过验证的新增 ID 进入材料清单。没有扫描共享池或构造虚假正文。

```python
indexed = {row["version_ref"] for row in view["evidence_index"]}
resident = set(covered_spans(tx, case_id, slices, pins | indexed))
view["material_refs"] = sorted(pins | resident)
```

**再修 R1**。[给 _share_bodies 选择输入](src/anthill/context/projection.py#L275) 时，原先直接使用 `pins = (shared | chosen) - excluded - partial`。现在同步维护本轮已获准索引，自动附加前只用当时已经存在的工具正文验覆盖。没有使用待追加的副本互相证明。部分覆盖仍走原完整提取、预算或延后路径。

```python
# 在新增合法索引行时执行 indexed.add(pin)
pins = ((shared | chosen) & indexed) - excluded - partial
if pins and output["_coverage"]:
    slices = raw_spans(tx, case_id, projected_results(output), refs)
    pins.difference_update(covered_spans(tx, case_id, slices, pins))
```

每次候选均重新计算。material_refs 随模型视图映射，最终返回列表经 [host/loop.py _infer](src/anthill/host/loop.py#L534) 与实际展示列表比对，再映回内部标识。[confirm_delivery → _confirmed_material](src/anthill/host/history.py#L186) 用确认清单和最终投影重验，E 同时出现在 refs 与 raw_spans 才被 material_delivered 认作本人交付。试算不写回执。

## 3. Q37 离线对照

读取 `.anthill/ctbench/20261221-002117-Q37-提示词4_run1/` 的 SDK 请求和 SQLite、原文归档。仅在临时副本中分别截取 sequence 390、401、46 之前的事件与已完成交互，0049 恢复待收的 388，按归档 list_commands 结果提供静态目录。用 runtime_hooks、load_context、model_input 和 validate_projection 重建及重验，再按本次清单调用 confirm_delivery。每次使用单独离线 turn，检查回执与引用后回滚副本事务。未改原始归档，未向历史轮次补写。核对范围是材料与确认链，未复刻全部历史数据库表或重新请求真实服务。

E2 为 EMPLOYEE_WIFI_CLIENT02 的 `ip route`，O2 stdout [33,133)。0006 和 0050 的原始 O2 工具窗口与新投影逐项相等。取 [0,133) 窗口中的 100 字节，SHA-256 与 E2 的 slice_digest 一致，为 `33d236cd1124cba319dd0c537e41471e6c5a06acc9c5f338bd4bfe916e0f445b`。

| SDK 与实例 | O2 当前范围 | 原状态 → 新状态 | referenceable | E2 自动副本 | 新投影确认结果 |
|---|---|---|---|---|---|
| 0049 A2 | 无 | INDEX_ONLY → INDEX_ONLY | false → false | 0 → 0 | 无 E2 回执，索引共 35 条 |
| 0050 A2 | [0,133) | INDEX_ONLY → RESIDENT | false → true | 0 → 0 | raw_spans 为 E2、window:O2:0:133、window:O9:0:667，索引共 35 条 |
| 0006 A1 | [0,133) | RESIDENT → RESIDENT | true → true | 1 → 0 | 4 条索引仍在，全部自动正文从 4 份降到 0，E1–E4 与原有 6 个窗口均获确认 |

原 0050 事件 404 只登记两个窗口。单独完成 B1 时，0050 已通过 A2 的 response_sources.bind_basis 直接引用检查，0006 仍有 E2 副本。完成 R1 后再次验证 A2 的 citation_actors 和 citation_receipt_ids 与本次回执匹配。0006 的 A1 通过原有 authorize(disclose) 对 E2 的交接引用检查。三次重建均先验证无本人 E2 回执，提交清单外 ID 被拒后仍无新回执。

## 4. 相关离线回归

| 场景 | 证据与结果 |
|---|---|
| A–D、I | [test_evidence_batch1.py](tests/integration/test_evidence_batch1.py#L274) 新增离线 SDK 交接用例。A1 有回执时 A2 仍须自己获取。单窗和同轮双窗均能直接建立假设。部分窗口及一字节空洞均收到 COGNITION_MATERIAL_NOT_DELIVERED |
| E、J–L | 同文件第 319 行。O2 同文不能填补 O1，未列索引的 E2 不进入清单。先完整试算，再缩窗确认，无 E1 回执。完整恢复确认后再次缩窗或退出为 PREVIOUSLY_DELIVERED。无效确认被拒 |
| F–H | 同文件第 367 行验证不同流及等长改字节不能生成 E 回执。test_evidence_access_security.py 的 scope、epoch、digest、归档篡改与撤权检查均通过 |
| M、恢复及容量 | test_context_baseline.py、test_context_v02.py、test_evidence_batch1.py、test_evidence_lifecycle.py、test_evidence_residency.py 将依赖自动复制的断言改为核对原窗、锚点、资格及回执。主动重复读取、inspect 回执、前缀兼容、无覆盖时的完整独立正文和容量上限均保留。原 E2 压力测试及 24,000 字节分窗恢复测试通过 |

复跑命令适用于仓库根目录的 zsh。

```sh
.venv/bin/python -m pytest -q --tb=short \
  tests/integration/test_context*.py tests/integration/test_evidence*.py \
  tests/integration/test_{p2_material_visibility,scp_default_retain,provider_capacity,q1_context_retention,gda_read_recovery}.py \
  tests/unit/test_evidence*.py tests/unit/test_{context_knowledge,p2_provenance}.py \
  tests/integration/test_{q1_interaction_contract,host_read_loop,runtime_provider,ca_a_return_only_projection}.py
```

**唯一失败**为 `test_gda_read_recovery.py::test_resident_count_is_only_a_fact`。该夹具只提供 version_ref，切换到 INDEX_ONLY 时在 _model_projection 第 80 行缺 observation_id。临时源码副本换回 HEAD 的 projection.py 并确认 traceback 指向副本，单项复现同一 KeyError。保留原失败，未改该测试、六字段规则、预算、计数器或跳过条件。

## 5. 变更边界

已核对本轮差异并通过 git diff --check。除上述一个生产文件、五个集成测试文件和本报告外，未修改其他文件。V1 标记派生、V2 旧检查点读取、U1 跨轮语义、SCP 计量和顺序、确认协议及存储、授权和溯源、领域模型、目录精简、Ledger、拓扑、通信、Prompt、原生历史与工具契约均未改动。保留工作区原有无关变更。未调用真实模型或设备，未暂存或提交。
