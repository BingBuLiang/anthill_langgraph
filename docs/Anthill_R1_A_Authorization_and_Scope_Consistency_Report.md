# Anthill R1-A 跨域读取和委派授权

## 基线

实施起点为 `feat/repair` 的 `972ebd252c934e91d3de78a149f21181913d0423`。工作树已有 `.gitignore` 修改、九个 Repair 文件删除和未跟踪的 `docs/archive_gda/`。暂存区为空。运行包 SHA-256 为 `d695b42f0d9abd05014e091cfc6753f082670ac44c8a520828f5f7dd80a07bda`，与 S6 历史报告一致。本轮开工回归为 1326 passed、1 skipped，外部 HTTP 尝试 0。

| 基线文件 | SHA-256 |
| --- | --- |
| Scoping Prompt | `9510790be6d0416ca500f70ebd8e66242ab8dc018e262f363feb2f9ff44f59f8` |
| GDA Prompt | `80d5599e53f4a6ff36635e1b9f79e3c52859fd51dea1fd64562ac593a30dce33` |
| HVA Prompt | `367c208263cb6059970f50ecd7b50d4d69522be99304befedae630dd27697cff` |
| L2 adjacency Skill | `1b7beb356e12198bba442da2e33b6456e0af3ac610b815fdfb58890bbb6c7727` |
| L3 reachability Skill | `168ba9622177ff301197cf384a749faf67b737a27fb3cd7b2a24ddc3ac11b25f` |

Q37 Case 上限为 36 次模型调用、24 次网络读取、2 次 Scope Pivot、64 次 Evidence Access、64 MiB Archive Scan 和 128 KiB Model Raw。生产入口时间上限为 600 秒。Scoping 初始执行限制为 18 次调用、12 次读取、24 次证据访问和 180 秒，定向执行为 12 次调用、4 次读取、12 次证据访问和 60 秒。GDA supervisor 和 HVA 执行均有 20 轮上限，并受 Case 或 Assignment 剩余配额约束。

## 根因和接线

- **REPLACE** — `DiagnosisSession.permits_relation_source` 统一根级原文、观察目录、关系来源、正式引用和 Workbench 资格。它复核 Case 与请求身份、当前 Task 规则和 Gateway 操作准入。SQLite 恢复按当前 Task 与适用 HostPolicy 复核。归因排除继续在假设和正式锚点各自核定。
- **DELETE** — 移除 GDA 原文、可查询拓扑、恢复和进度路径对初始 `observation_targets` 的机械拒绝。工作台中的初始设备仍可用于选材排序。根级普通跨跳读写入实际观察链，保留原调查焦点和 Scope revision。
- **REPLACE** — 给 Assignment 签发器提供经过 Task 与可信清单核定的父级权限视图，复用现有精确 scope 签发及租约。HVA 常规读取继续核定 Assignment。定向 Scoping 同时受委派设备、父级权限及父级精确选择器约束。
- **RETAIN** — 保留 Wire 安全守卫、独立 Receipt、归因排除、现有 Scope Pivot 及预算。Task 本身在 SQLite 生命周期内冻结。权限在派发时不一致会触发守卫，历史材料仍可审计。合法新投影仍须经过角色权限与来源检查。

## 验收

| 测试 | 经过的生产入口与证据 |
| --- | --- |
| `test_q37_archive_prefix_delivers_cross_scope_observations_on_request_thirteen` | 使用指定 Q37 的 12 个历史 SDK 响应及历史 SQLite 和原文 HTTP envelope，走 CTBench Gateway、Host、SDK 和新 SQLite。请求 13 实际抵达 MockTransport 并接收受控弃权响应。初始两个端点、47 台设备 Task 授权、Scope revision 0 和 Pivot 用量 0 均有断言。四台中间设备全部出现于真实组成的 SDK 请求和 GDA Receipt 记录，共 9 次物理回放读取。 |
| `test_unseeded_hop_can_be_verified_and_formally_anchored` | 受控 GDA 提出非种子路由器 H，Host 签发 HVA Assignment，HVA 尝试范围外读取后只成功读取授权路由器并产生 REPORT，GDA 正式锚定该路由器。SQLite 恢复返回实际正式结果。 |
| `test_wire_rechecks_revoked_observation_authority` | 授权观察通过 Wire，撤回角色观察权限后同一观察被拒，未产生 Receipt，历史 SQLite 观察仍可核对。 |
| `test_topology_query_cannot_expand_hidden_endpoints_or_cross_epochs`、`test_span_access_is_case_local`、`test_receipt_cannot_be_used_by_another_caller` | 现有投影和引用负例继续通过。范围、Task 策略及 HVA 精确选择器的相关单元测试也在同批运行。 |

定向命令由 `.anthill/ctbench/r1-free/guarded_pytest.py` 启动 pytest。运行 `tests/integration/test_r1_cross_scope_authorization.py tests/integration/test_p3_s5_verification.py tests/unit/test_scope_revision.py tests/unit/test_evidence_access_security.py tests/unit/test_case_runtime.py tests/unit/test_topology_query.py tests/unit/test_p4_a_1_open_goal_and_assessments.py` 得到 74 passed，新增的撤权 Wire 用例单独运行得到 1 passed。两次运行均记录 External HTTP attempts 0、Real Provider requests 0、成本 USD 0。Q37 证据位于 `.anthill/ctbench/r1-free/a/test_q37_archive_prefix_delive0/q37-prefix/`，包括请求 13、回放 SQLite 和恢复输出。

阶段结论限于历史动作回放与受控链路。Q37 原档在第 12 个响应之后停止，第 13 个模型响应为本次受控续演。真实 Q37 的诊断选择与认知表现仍待授权后的实验。
