# Anthill R1 跨域鲁棒性与确定性拓扑分析

## 工程结论

R1 工程验收通过。Q37 历史阻断经过第 13 次 SDK 请求、确认交付和 SQLite 复核。三组确定性辅助及反向顺序均通过混合拓扑生产链验收，最新 Q1 成功档案保持完整结案。

真实认知验收仍待运行。Q37 第 13 次派发、未知回显的混合建图、及多故障完整和部分结案使用 MockTransport。Q37 真实端到端的调查决策、独立验证和诊断质量需要后续授权实验。

## 基线与最终指纹

从 `feat/repair` 的 `972ebd252c934e91d3de78a149f21181913d0423` 开始，S6 历史检查点为 `4049c72`、`0b3884f`、`cb4e95d`、`9280c1d` 和 `739b6f9`。开工时已有 `.gitignore` 修改、九个 Repair 文件删除及未跟踪的 `docs/archive_gda/`。这些工作均保留。历史 Q37 和 Q1 档案以只读方式使用。

| 检查 | 基线 | 最终 |
| --- | --- | --- |
| 实际运行包 SHA-256 | `d695b42f0d9abd05014e091cfc6753f082670ac44c8a520828f5f7dd80a07bda` | `3fca894d1d8aa19fd21b29b61966b1b951cca90dd4243bf802a2fff8a438305f` |
| Scoping Prompt SHA-256 | `9510790be6d0416ca500f70ebd8e66242ab8dc018e262f363feb2f9ff44f59f8` | `6fa69245bef698ff4a50a1684e0c4b10ff9a39032c7825aafabf430ba3fa4e41` |
| GDA Prompt SHA-256 | `80d5599e53f4a6ff36635e1b9f79e3c52859fd51dea1fd64562ac593a30dce33` | `6929128b9f964ac9bb4d839f93b6c8103cbebe0721bd484f96b68e7dd89b8027` |
| HVA Prompt SHA-256 | `367c208263cb6059970f50ecd7b50d4d69522be99304befedae630dd27697cff` | 同基线 |
| L2 adjacency Skill SHA-256 | `1b7beb356e12198bba442da2e33b6456e0af3ac610b815fdfb58890bbb6c7727` | 同基线 |
| L3 reachability Skill SHA-256 | `168ba9622177ff301197cf384a749faf67b737a27fb3cd7b2a24ddc3ac11b25f` | `ccfc907c911390b3f31eda02cd4f897a8a3d35206cd25aafc4f8a6bf0f514715` |
| 免费全量 | 1326 passed、1 skipped | 1345 passed、1 skipped |

包指纹取自 `runtime_source_identity()` 在保留用户既有改动的实际工作树中的结果。最终 Scoping、GDA 和 HVA 的 TOML SHA-256 分别为 `f63526e83642aeed6d102a0104e952107b912279d11a8be49b38c8cf3498afcf`、`c64c78c51c0cc23f9770e8a3f0eeca1a9d0309603775a237148930744e9a63f5` 和 `43acb25ae065c1bc57ad692d1b3a0d80326d9a109468e45c6f05f0f97c152547`。

Q37 历史模型参数为 `deepseek-flash`、温度 0、关闭 thinking、每调用最多 6000 输出 tokens。Case 预算保持 36 LLM_CALL、24 NETWORK_READ、2 SCOPE_PIVOT、64 EVIDENCE_ACCESS、64 MiB ARCHIVE_SCAN_BYTES、128 KiB MODEL_RAW_BYTES 和 600 秒。初始 Scoping 的执行限额为 18 个模型调用、12 个读取、24 次访问和 180 秒，定向 Scoping 分别为 12、4、12 和 60 秒。GDA 和 HVA 均有 20 轮上限，实际运行还受 Case 和 Assignment 资源约束。

## 五个检查点

| 阶段 | 生产变更 | Git 检查点与专项报告 |
| --- | --- | --- |
| A | 移除种子白名单误用。归档、投影、Wire、引用和恢复复核 Task 与角色权限。根级范围、归因及子级委派分别核定。 | `4abfb76`、`56a24f3` [R1-A](Anthill_R1_A_Authorization_and_Scope_Consistency_Report.md) |
| B | 替换全文子串匹配，加入稳定词项排序和零结果复用。跨角色共享适用 Skill 切片，保留独立正文确认。 | `f270103` [R1-B](Anthill_R1_B_Skill_Discovery_and_Knowledge_Sharing_Report.md) |
| C | 新增五类有限 CLI 提取，沿用归档和 Topology Pool，限定地址、映射、前缀与下一跳线索。保留已有五类 VRP 解释和独立结构化读取。 | `29bd01f` [R1-C](Anthill_R1_C_Topology_Oriented_Minimal_Extraction_Report.md) |
| D | 保留 Scoping 原有结构提交。修订外部报送身份边界，加入 `explore FIND_ADDRESS`。现有路径保留部分结构与未知边界。 | `f7a66e8` [R1-D](Anthill_R1_D_Hybrid_Topology_Construction_Report.md) |
| E | 修复空路径进展与真正采集的进展信号。保留合法查询复用、原文和资源保护。增加最新 Q1 实录及双故障受控验收。 | `3debc77` [R1-E](Anthill_R1_E_Investigation_Convergence_and_Integration_Report.md) |

## Q37 历史前缀与受控续演

源档案 `.anthill/ctbench/20261209-082017-Q37/` 包含 12 组 SDK 请求和响应、SQLite、原文和公开任务。初始端点为 `EMPLOYEE_WIFI_CLIENT02` 与 `GOOGLEWEBSERVER01`。Task 授权 47 台设备。旧运行读取 `CORE_SW_01`、`CORE_SW_02`、`BJHQ_CSR1000V_GW_01` 和 `AGG_SW_01` 并归档后，报 `MODEL_WIRE_OBSERVATION_UNAUTHORIZED`，第 13 次请求未发出。

R1 重用 12 个真实响应动作和 9 份原文，经过实际 CTBench Gateway、Host 与 SQLite 路径。四台中间设备在 Scope revision 0 上进入实际组成的 SDK 请求 13，经 MockTransport 确认后获得 GDA Receipt。第 13 个响应为受控弃权。后续归因由独立的合成单故障和双故障生产链验收。

Q37 恢复了 6 个设备和 31 个接口对象，仍为 9 条 Observation 和 9 条 Evidence。Linux 端点保留地址与网关，客户端保留报送的 IP/MAC 映射。Huawei 保留分域、出接口与下一跳线索，Cisco 有只提供下一跳且出接口未知的默认路由。共 30 个分域路由线索属性，无推断的邻接边。九份材料支持局部结构，两个端点之间的路径与实际转发仍未知。

| 指标 | Q37 原执行 | 前缀回放与受控续演 |
| --- | ---: | ---: |
| SDK 模型请求 | 12 | 13 |
| CTBench 读取 | 9 | 9 |
| SCOPE_PIVOT | 0 | 0 |
| EVIDENCE_ACCESS | 18 | 18 |
| ARCHIVE_SCAN_BYTES | 34,310 | 69,058 |
| MODEL_RAW_BYTES | 3,626 | 21,000 |
| 拓扑后端查询 / 复用 | 4 / 8 | 4 / 8 |
| ALREADY_IN_CONTEXT | 1 | 1 |
| L3 搜索命中 / 复用 | 0 / 无复用审计 | 4 / 2 |

固定回放保留历史查询动作。原文字节增加包含旧运行未派发的中间设备材料。该对照核定执行和实际交付。

## 混合拓扑与共享消费

| 专项 | SDK 和 SQLite 中的实际生产链 |
| --- | --- |
| 完整辅助 | 已归档地址和网关进入同一 Pool，Scoping 用实际交付的未知格式回显补一条报送邻居。 |
| 部分辅助 | 关闭本地地址提取。Scoping 补齐地址，复用已有接口和网关并补邻居。 |
| 无确定性辅助 | 测试范围内关闭提取。Scoping 从实际交付原文创建本地设备、接口、地址、网关和候选邻居。 |
| Scoping 先写入 | 先提交带原文 Receipt 的接口和报送邻居，再由确定性读取添加地址及网关，接口 ID 保持一致。 |

三组共享 Task、Inventory、授权、原文、工具及预算，各组的 SDK 工具 Schema 和请求保存在本地审计目录。SQLite 保留 `AGENT_PROPOSED` 的 `NEIGHBOR_REPORTED`、原始 Scoping Receipt 和独立的确定性来源。GDA 从 handoff 收到同一关系，地址查找返回两个候选，路径查询返回 `PARTIAL` 和 `IDENTITY_GAP`。HVA 查询 Assignment 外目标被拒，在自身范围内查询到同一边。SQLite 恢复已证实这条边在 GDA 认识图中作为中性 `GROUNDS` 存在。

## R1-T01 至 R1-T34

「联合」「S5/S6」和「全量」对应下列命令。每行的消费链通过相关测试的成功退出验证，具体 SDK、SQLite 和 Trace 位于对应 `final-*` 目录。

| ID | 实际测试函数 | 生产消费者和实证 | 命令 |
| --- | --- | --- | --- |
| T01 | `test_q37_archive_prefix_delivers_cross_scope_observations_on_request_thirteen` | Gateway 实际读取、零 Pivot | 联合 |
| T02 | 同 T01 | 会话来源资格和 Wire 安全核定 | 联合 |
| T03 | 同 T01 | SDK 请求 13 与四份跨跳 Receipt | 联合 |
| T04 | `test_permission_failures_do_not_dispatch`、`test_business_permissions_do_not_imply_read_cli_and_denials_never_dispatch` | Gateway 权限和操作拒绝，未物理分派 | 全量 |
| T05 | `test_wire_rechecks_revoked_observation_authority`、`test_q37_archived_outputs_write_minimal_topology_and_filter_revoked_sources` | Wire 撤权复核、派生结构过滤及历史归档 | 全量、联合 |
| T06 | `test_unseeded_hop_can_be_verified_and_formally_anchored`、`test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance` | HVA Assignment 约束实际读取和查询 | 联合 |
| T07 | `test_two_unseeded_mechanisms_are_independently_investigated_and_recoverable` | `discover_for_verification` 父级权限拒绝 | 联合 |
| T08 | `test_unseeded_hop_can_be_verified_and_formally_anchored` | H、Goal、REPORT、锚点与正式恢复 | 联合 |
| T09 | T07 用例、`test_excluded_fault_target_keeps_read_access_but_loses_attribution` | 正式锚点排除与对照读取分离 | 联合、全量 |
| T10 | `test_q37_catalog_search_ranks_relevant_skill_and_reuses_zero_match` | Catalog 实际查询词和稳定排序 | 联合 |
| T11 | `test_applicable_slices_cross_roles_once_and_empty_search_is_not_progress` | 三角色实际 SDK 正文和独立接收确认 | 联合 |
| T12 | 同 T11 | 零结果复用和 HVA 进展 Trace | 联合 |
| T13 | `test_linux_addresses_preserve_scope_and_duplicate_identities_with_partial_output`、`test_linux_gateway_table_and_reported_neighbor_mappings_are_local_clues` | Linux 地址、接口及网关拓扑提示 | 联合 |
| T14 | `test_vendor_route_hints_preserve_context_and_all_observed_next_hops` | Huawei/Cisco 上下文和多下一跳 | 联合 |
| T15 | `test_linux_gateway_table_and_reported_neighbor_mappings_are_local_clues` | 邻居范围、有效性过滤和接口归属 | 联合 |
| T16 | T05 的 Q37 用例、T14 用例 | SQLite 属性来源、Observation、原文范围和路由上下文 | 联合 |
| T17 | T13 的地址用例、T18 用例 | 部分及未知格式的原文回退 | 联合 |
| T18 | `test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance` | 未知回显从 Receipt 到原生结构提交 | 联合 |
| T19 | 同 T18 | 两条生产路径共用接口 ID | 联合 |
| T20 | 同 T18 的 `agent-first` | 先写后提取，SQLite 身份收敛 | 联合 |
| T21 | `test_address_context_and_ambiguous_attribute_preserve_independent_sources` | 属性冲突来源、分域及重复地址候选 | 联合 |
| T22 | T18、T21 用例 | 地址匹配和报送邻居保留候选，未生成物理边 | 联合 |
| T23 | 同 T18 | `GET_NEIGHBORS`、`FIND_PATH` 及地址查询 | 联合 |
| T24 | 同 T18 | `reconstruct_path` 的部分路径及身份 Gap | 联合 |
| T25 | `test_empty_query_reuse_then_fresh_observation_and_structure_reset_progress` | 后端缓存及最终复核，同参从空结果到新结构 | 联合 |
| T26 | 同 T25 | 空图和未知路径反馈、重复查询复用 | 联合 |
| T27 | T25、T11 用例 | 结构、合法原文与适用 Skill 的实际进展 | 联合 |
| T28 | 同 T18 | Scoping handoff、GDA/HVA 查询和持久化恢复 | 联合 |
| T29 | 同 T18 的 full、partial、none | 同 Task、权限及预算的三组受控建图 | 联合 |
| T30 | 同 T18 | 无专用 Parser 的未知格式生产链 | 联合 |
| T31 | 同 T07 | 两份 Assignment、Claim、REPORT、完整与部分结果及恢复 | 联合 |
| T32 | `test_latest_successful_q1_archived_cognition_replays_through_production`、`test_latest_q1_controlled_graph_report_and_formal_projection`、`test_s5_gda_window_requires_independent_hva_delivery` | Q1 最新成功实录、正式投影和 HVA 独立交付 | 联合、S5/S6 |
| T33 | `test_scoping_read_commit_rolls_back_material_after_journal_failure`、`test_restored_material_is_reauthorized_and_reverified`、T31 用例 | 事务回滚、恢复、原文资格和预算 | 全量、联合 |
| T34 | 上述函数和全量均经 `run_r1_guarded_regression.py` | 同步、异步外部 HTTP 守卫和 MockTransport | 全部 |

## 实际验收

| 检查 | 结果 | 审计文件 |
| --- | --- | --- |
| 开工基线 | 1326 passed、1 skipped | `baseline-http.json`、`baseline.log` |
| R1 联合 | 18 passed | `final-r1-integration-http.json`、`final-r1-integration/` |
| S5/S6 定向 | 13 passed | `final-s5-s6-http.json`、`final-s5-s6/` |
| 全量 | 1345 passed、1 skipped | `final-regression-http.json`、`final-regression.xml` |

上述审计位于 `.anthill/ctbench/r1-free/`。最终三批的退出码为 0，External HTTP attempts 0，Real Provider requests 0，成本 USD 0。全量唯一跳过的是默认关闭的真实 Containerlab 测试。

~~~bash
export ANTHILL_R1_Q37_ARCHIVE=.anthill/ctbench/20261209-082017-Q37
export ANTHILL_R1_Q1_ARCHIVE=.anthill/ctbench/20261209-005213-Q1
export ANTHILL_STABILIZATION_Q1_REPLAY=1
export OPENAI_API_KEY=anthill-free-regression
anthill_r1_audit=.anthill/ctbench/r1-free

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r1_audit/final-r1-integration-http.json" -q --tb=short \
  tests/integration/test_r1_cross_scope_authorization.py \
  tests/integration/test_r1_skill_discovery.py \
  tests/integration/test_r1_topology_extraction.py \
  tests/integration/test_r1_hybrid_topology_construction.py \
  tests/integration/test_r1_multihop_integration.py \
  --basetemp="$anthill_r1_audit/final-r1-integration"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r1_audit/final-s5-s6-http.json" -q --tb=short \
  tests/integration/test_p3_s5_verification.py tests/integration/test_p3_s6_cognitive_integrity.py \
  --basetemp="$anthill_r1_audit/final-s5-s6"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r1_audit/final-regression-http.json" -q --tb=short \
  -o junit_family=legacy --junitxml="$anthill_r1_audit/final-regression.xml" \
  --basetemp="$anthill_r1_audit/final-regression"
~~~

Ruff F/B020 和字节码编译覆盖实际新增或修改的 Python 文件。提交前后检查 `git diff --check`、`git diff --cached --check` 及 `git status --short`。AGENTS.md 和相关架构规格已同步授权、引用、最小拓扑提取、Skill 交付及结案合同。

## 后续真实实验准备

现有入口为 `scripts/run_ctbench.py`。命令目录来自 `CTBench_question/37`，原始材料由固定本地 CTBench 服务提供。已核对 `127.0.0.1:8030` 有进程监听。本轮仅检查监听状态和入口参数。每次运行使用新目录并以 `--archive-sdk` 保留 SDK 审计。真实调用必须另行核定 Provider、预算和费用上限。以下命令仅为准备。

### 三次独立 Q37

使用同一冻结包、固定本地素材和批准的私有 Provider 配置。最终比较 Scoping 拓扑、实际跨跳读、Wire 失败、Skill 复用、候选和验证反馈、正式决定、定位与遗漏，以及真实模型调用、Token、耗时和成本。每次执行保留历史同等 Case 预算。

~~~bash
anthill_r1_expected=3fca894d1d8aa19fd21b29b61966b1b951cca90dd4243bf802a2fff8a438305f
test "$(.venv/bin/python -c 'from anthill.case.diagnosis_trace import runtime_source_identity; print(runtime_source_identity()["package_sha256"])')" = "$anthill_r1_expected" || exit 1
: "${ANTHILL_R1_LIVE_ENV:?Set the separately approved provider configuration path}"
for anthill_r1_run in 1 2 3; do
  env -u OPENAI_API_KEY -u OPENAI_BASE_URL ANTHILL_DIAGNOSE=true ANTHILL_DEEPSEEK_THINKING=false \
    .venv/bin/python scripts/run_ctbench.py --question 37 \
      --server http://127.0.0.1:8030 --model deepseek-flash --archive-sdk \
      --dotenv "$ANTHILL_R1_LIVE_ENV" \
      --run-dir ".anthill/ctbench/r1-live-q37/$anthill_r1_run"
done
~~~

### 三种确定性辅助覆盖

保持同一冻结素材服务、Task、Inventory、预算、模型配置、Prompt 和工具。试验范围为 R1 新增的五类命令。A 保留全部范围内辅助，B 关闭端点地址提取，C 关闭范围内全部新增辅助。既有范围外的生产能力一致。三组均可从固定服务取得相同原文，保持自主命令选择。以下实验注入复用受控工程验收中使用的覆盖切换点。调用前执行同一包指纹检查。

~~~bash
: "${ANTHILL_R1_LIVE_ENV:?Set the separately approved provider configuration path}"
for anthill_r1_arm in A B C; do
  env -u OPENAI_API_KEY -u OPENAI_BASE_URL ANTHILL_DIAGNOSE=true ANTHILL_DEEPSEEK_THINKING=false \
    ANTHILL_R1_ASSISTANCE="$anthill_r1_arm" \
    .venv/bin/python - --question 37 --server http://127.0.0.1:8030 \
      --model deepseek-flash --archive-sdk --dotenv "$ANTHILL_R1_LIVE_ENV" \
      --run-dir ".anthill/ctbench/r1-live-hybrid/$anthill_r1_arm" <<'PY'
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path("scripts").resolve()))
from run_ctbench import main
from anthill.case.orchestration import read_coordinator

full_extractor = read_coordinator.extract_cli_topology
selected = {
    "ip addr", "ip route", "ip neigh show dev eth0",
    "display ip routing-table", "show ip route",
}
disabled = {"A": set(), "B": {"ip addr"}, "C": selected}[os.environ["ANTHILL_R1_ASSISTANCE"]]


def extract_for_arm(observation, archive):
    if observation.request is not None and observation.request.args.get("command") in disabled:
        return ()
    return full_extractor(observation, archive)


read_coordinator.extract_cli_topology = extract_for_arm
raise SystemExit(main())
PY
done
~~~

若能取得独立参考拓扑，按可观察范围评价对象和关系的 Precision/Recall、部分路径、无依据关系、重复对象、来源完整性、Scoping 有效补充、模型调用、原文消耗、费用与 RCA 影响。参考数据独立于被测 Agent 输出。
