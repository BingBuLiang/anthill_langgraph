# Anthill R2 · Epistemic Progress & Graceful Termination

## 结论

**R2 工程验收通过。** 两份真实 Q37 的结案前缀均经生产链离线回放，各自走通有实质依据的 PARTIAL 和只陈述认识局限的 ABSTAIN。受控生产链也走通暂定 H、判别观测、HVA 独立评价、报告采用和修订。**R2 真实认知验收待后续实验。** 本轮真实 Provider 请求 0，费用 USD 0。

## 开工与最终基线

开工分支 `feat/repair`，HEAD `fcce636ee1a56a15b88f2ef7d8c48df8f78ae666`，暂存区为空。已有 `.gitignore` 与 `tests/unit/test_skill_registry_and_session.py` 修改、九项 Repair 删除以及未跟踪的 `docs/archive_gda/`。这些改动均保留。Skill 工作树与该 HEAD 一致，对比本轮最终树无变化。历史档案保持只读。

| 指纹 | 开工 | 最终 |
| --- | --- | --- |
| 运行包 SHA-256 | `3b71d4306d77bd86f7586ca79b318fbf4e7b5ac5f70719d32b9c8b9f99bd12ac` | `063bd94939826d7a25bc98b434eb485c898572dedd037210bb9aaa666b0923d1` |
| Scoping Prompt | `6fa69245bef698ff4a50a1684e0c4b10ff9a39032c7825aafabf430ba3fa4e41` | `b8454a4c96da878ddcf58bbd3ad885487a41d190925864cdaf73aa0661b40a4a` |
| GDA Prompt | `6929128b9f964ac9bb4d839f93b6c8103cbebe0721bd484f96b68e7dd89b8027` | `311a18c11fae6d0e37b3ae8b7b5593f6c8c02666b2f753066bd6b8ee92faf615` |
| HVA Prompt | `367c208263cb6059970f50ecd7b50d4d69522be99304befedae630dd27697cff` | 同开工 |
| Scoping TOML | `f63526e83642aeed6d102a0104e952107b912279d11a8be49b38c8cf3498afcf` | `bd9fe699be5b8852d7892cd19459f3dfdcdcd1cc0913043cc88784f1f86cafff` |
| GDA TOML | `c64c78c51c0cc23f9770e8a3f0eeca1a9d0309603775a237148930744e9a63f5` | `e07d4aaf053cec9a404274b610a77810cbff7f45c097ec6819097ad836412e85` |
| HVA TOML | `43acb25ae065c1bc57ad692d1b3a0d80326d9a109468e45c6f05f0f97c152547` | 同开工 |
| Skills 目录聚合 SHA-256 | `f4778416d3fe63dd0fec69141b61144ba589e40744c32084f663aff10444477f`（16 文件） | 同开工 |

目录聚合将排序后的相对路径、NUL 和各文件 SHA-256 二进制摘要依次纳入哈希。Skill Git tree 为 `547883f25f1edf63659a2656e425541cfbc0cea9`，其中 L3 reachability SHA-256 为 `9a87c6a90d80c75ff2401def1031f37606554de8fb0cacd38797d9ed69e0c0ab`。运行包指纹不覆盖 TOML，故单列。

历史 R1 包指纹为 `3fca894d1d8aa19fd21b29b61966b1b951cca90dd4243bf802a2fff8a438305f`。100302 的诊断 Trace 标记 HEAD `0ca0fe941e9db1404cae4afaca1493eea8b7453d`，101038 标记 HEAD `fcce636ee1a56a15b88f2ef7d8c48df8f78ae666`。两者都是 dirty，且包哈希均等于本轮开工哈希。匹配的包覆盖范围见上表，完整环境不可由包指纹单独重建。

开工全量实际为 1343 passed、2 failed、1 skipped。两项失败来自 S6 对用户更新前的 L2 Skill 措辞断言。测试改为核对当前 L2 和 STP 领域知识的实际 SDK 正文，同时保留局部/远端证据区别、REPORT 和权限断言。

## 五个检查点

| 工作包 | 生产者、消费者及替换范围 | Git 检查点和专项证据 |
| --- | --- | --- |
| R2-A 结案 | Supervisor、Turn Admission 和 EvidenceAccess 保留适用已交付原文，投影有限 restore 与可执行纠偏。Decision Admission 沿用 PARTIAL/COMPLETE 实质准入及 SQLite 原子事务。 | `44f07e0` [专项报告](Anthill_R2_A_Graceful_Settlement_Report.md) |
| R2-B 检索 | EvidenceAccess 的缓存接受完整已确认空结果，三个角色用统一 look 字面匹配说明。进展跟踪及资源账本据实计算。 | `f014bb9` [专项报告](Anthill_R2_B_Evidence_Retrieval_Semantics_Report.md) |
| R2-C 增量认识 | Registry 向实际 GDA SDK 呈现版本 42 Prompt。复用既有 hypothesize、开放式调查、Goal、HVA、Revision 和 REPORT gate。 | `b82c1bd` [专项报告](Anthill_R2_C_Incremental_Hypothesis_Driven_Investigation_Report.md) |
| R2-D 初始资源 | Case 启动使用初始角色上限。ScopingRunner 保留合法交接及同一拓扑池。GDA 获取有界大捕获预览与短捕获，原始归档仍供合法恢复。 | `6106abe` [专项报告](Anthill_R2_D_Scoping_Resource_Allocation_Report.md) |
| R2-E 联合验收 | 受控 SDK 负例覆盖无依据准入、开放搜索拒绝、越界恢复拒绝、折叠恢复及预算不足时的合法弃权。联合检查覆盖真实前缀、原子性和恢复。 | 本报告所在 `test(r2-e): validate graceful termination and Q37 robustness` |

## 两次 Q37 结案

| 历史事实 | 100302 | 101038 |
| --- | ---: | ---: |
| 停滞前最后 SDK 请求 / 原文窗口 | 15 / 16 | 20 / 18 |
| 首次 SETTLEMENT 请求 / 真实剩余 LLM_CALL | 16 / 19 | 21 / 14 |
| SETTLEMENT 工具及正文 | respond，0 原文窗口 | respond，0 原文窗口 |
| 选中的 H / Claim / REPORT | 0 / 0 / 0 | 0 / 0 / 0 |
| 拒绝次数 | 5 | 6 |
| 执行结果 | NO_PROGRESS → DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED → STOPPED | 同左 |

拒绝在 `PARTIAL_SUBSTANTIVE_BASIS_REQUIRED` 和 `EVIDENCE_QUOTE_REQUIRED` 之间交替。原 SDK 既无当前正文也无定位后恢复工具，尽管此前 GDA 实际收到原文，纠偏难以选中精确来源。

四组测试从 `.anthill/ctbench/20261209-{100302,101038}-Q37/` 的真实 SDK 请求响应、原文和 SQLite 提取动作和材料，分别按记录顺序重放到请求 15 和 20。仅重绑定新 Case 内同源同范围身份。历史动作使用原 Scoping 局部限额，R2 的新初始限额另有独立生产受控验收。真实历史终态由档案验证，随后发出的合法结案或负例是明确标记的 MockTransport 续演。

100302 的 PARTIAL 和 ABSTAIN 分别消耗 18 和 16 次总模型调用，物理读取均为 14。101038 对应为 23 和 21，物理读取均为 12。PARTIAL 先提交裸 raw-cli ID 并收到原准入错误，再用有限 restore 检查已交付范围，最后引用当时的路由表原文。客户端在采集时的路由表列有经 `eth0` 的默认路由，实际网关转发仍未知。ABSTAIN 在同一前缀上明确无法建立故障机制，并且无需伪造依据。折叠恢复的 SDK 负例证明同主体确认覆盖可恢复，开放搜索、超过确认范围的请求和无实质依据的 PARTIAL 被拒。真实资源耗尽、REPORT 缺失及 C07 反证仍按现有合同裁决。正式结果和拒绝原因保留在 SQLite 和 Trace。

## 检索、增量认识及局部交接

- 100302 的 `114.114` 搜索在 6428、6632、3647 字节窗口得到零文本匹配。另有实际回显包含默认路由。相同动作前缀的 search 后端执行由 13 次降到 6 次，查询扫描字节由 79,022 降到 36,195。101038 对应 11 次降到 8 次，177,685 降到 129,196。新反馈只表达字面匹配、具体范围及是否复用。范围、来源、授权、版本、失败和部分页均有定向用例。上述扫描仅统计查询事件，原文常规校验和 restore 单独计量。
- 增量用例的 SDK 和 SQLite 表明首个 H 在只有种子观测的情况下建立。此时 GDA 尚无 Claim 或 REPORT。候选可指向授权的非种子中间设备。GDA 继续取判别材料，派发一个完整机制 Goal。HVA 以独立 Receipt 建 Claim、写 SUPPORTS、提交 PROVISIONAL REPORT。GDA 采用 REPORT 修订 H 并提交 PARTIAL，另一候选保留未评价。受控脚本表达这些动作。
- 100302 与 101038 的历史初始 Scoping 分别用了 7/6/1902 和 15/12/56140（LLM_CALL / NETWORK_READ / MODEL_RAW_BYTES）。生产初始上限从 18/12/65536 改为 8/8/24576。受控测试以真实第八轮 handoff 保留未知路径和交接，Scoping 的 43,520 字节大捕获完整归档。GDA 第一次显示大捕获的 4 KiB 预览及七份小捕获，再依法恢复精确窗口。两个角色独立确认交付。定向 Scoping、Case 总预算、HVA 保护与混合拓扑链按 R2-D 专项验收。

## R2-T01 至 R2-T36

测试列中分组表示同一生产消费者的若干独立断言。SDK 请求、SQLite 和预算审计位于下列执行命令的 basetemp。

| ID | 实际测试函数 | 实证与批次 |
| --- | --- | --- |
| T01–T05 | `test_q37_stalled_prefix_can_submit_a_grounded_response` | 两份 Q37 的 NO_PROGRESS、无 H 且无保留 Span、真实 PARTIAL/ABSTAIN 与裸 raw-cli 拒绝。R2 联合 |
| T06 | `test_settlement_restore_requires_own_current_exact_coverage` | SQLite 归档、主体独立、失效和撤权，目录/别的角色无引用资格。A、全量 |
| T07–T09 | `test_settlement_uses_receiver_coverage_and_real_remaining_budget` | GDA 终态 Wire 工具、搜索/超范围拒绝、折叠 restore、无新网络读或 HVA、反馈及预算。R2 联合 |
| T10 | `test_execution_end_without_formal_response` | STOPPED / FAILED 无合成结果，预算、无进展和执行故障及 SQLite 恢复。A、全量 |
| T11–T12 | `test_gda_reuses_zero_text_matches_without_advancing_progress` | SDK 字面查询说明、扫描 1 次、复用 3 次。R2 联合 |
| T13 | `test_empty_literal_search_reuse_requires_full_confirmed_scope_and_current_authority` | 范围、来源、版本、授权、未确认、失败和不完整查询。B、全量 |
| T14–T15 | `test_gda_reuses_zero_text_matches_without_advancing_progress` | 0 新 Receipt，原文计量与停滞递增。R2 联合 |
| T16–T21 | `test_tentative_hypothesis_guides_follow_up_and_independent_revision` | SDK 真实菜单与 Prompt、无前置 Claim/REPORT、判别 observe、独立 HVA、REPORT 及 SQLite E–C–H。R2 联合 |
| T22 | `test_l2_skill_preserves_local_facts_and_delivery_uncertainty`、`test_applicable_slices_cross_roles_once_and_empty_search_is_not_progress` | 当前领域正文、HVA 认识边界、Skill 独立交付，Git 目录哈希。S5/S6、R1 |
| T23–T28 | `test_initial_scoping_bounded_handoff_preserves_small_captures_and_folded_large_archive` | CTBench 默认局部限额、合法跨设备读、handoff、归档、有限预览、独立 Receipt、restore。R2 联合 |
| T29 | `test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance` | 未知 CLI 融入同一拓扑与共享查询。R1 |
| T30 | `test_initial_scoping_bounded_handoff_preserves_small_captures_and_folded_large_archive`、`test_child_budget_preserves_parent_terminal_call` | Case 与 Assignment 预算、HVA 保护和父级收尾。R2 联合、全量 |
| T31–T32 | `test_q37_stalled_prefix_can_submit_a_grounded_response` | 历史 100302 与 101038 生产前缀及独立续演。R2 联合 |
| T33 | `test_q37_stalled_prefix_can_submit_a_grounded_response`、`test_execution_end_without_formal_response`、`test_complete_cannot_bypass_authoritative_refutation`、`test_latest_successful_q1_archived_cognition_replays_through_production` | PARTIAL、ABSTAIN、STOPPED、FAILED、COMPLETE、独立报告与反证。R2 联合、全量、R1 |
| T34 | `test_latest_successful_q1_archived_cognition_replays_through_production`、`test_latest_q1_controlled_graph_report_and_formal_projection`、`test_q37_archive_prefix_delivers_cross_scope_observations_on_request_thirteen` | Q1、S5/S6 和 R1 测试批次。S5/S6、R1 |
| T35 | `test_formal_abstain_commit_and_recovery`、`test_scoping_read_commit_rolls_back_material_after_journal_failure`、`test_wire_rechecks_revoked_observation_authority` | SQLite 原子事务、实际交付及撤权。A、D、全量 |
| T36 | 上述各批次通过 `run_r1_guarded_regression.py` | 同步/异步 HTTP 保护，MockTransport，外部尝试与真实 Provider 均 0 |

## R2-E 联合验收

| 批次 | 最终结果 | 审计 |
| --- | --- | --- |
| 开工全量 | 1343 passed、2 failed、1 skipped | `baseline-http.json`、`baseline.xml` |
| R2-A | 67 passed | `r2-a-http.json` |
| R2-B | 42 passed | `r2-b-focus-http.json` |
| R2-C | 9 passed | `r2-c-http.json` |
| R2-D | 38 passed | `r2-d-http.json` |
| R2-E 定向 | 2 passed | `r2-e-focus-http.json` |
| 证据来源与工具 Schema 复测 | 86 passed | `r2-e-source-http.json` |
| R2 联合 | 9 passed | `r2-integration-http.json` |
| R1 | 18 passed | `r1-regression-http.json` |
| S5/S6 | 13 passed | `s5-s6-http.json` |
| 首轮联合全量 | 1354 passed、2 failed、1 skipped | `first-regression-http.json`、`first-regression.xml` |
| 最终全量 | 1356 passed、1 skipped（默认关闭的真实 Containerlab 测试） | `regression-http.json`、`regression.xml` |

下列命令从仓库根执行，测试与审计位于 `.anthill/ctbench/r2-free/`。各阶段单独命令见专项报告。首轮联合全量发现首次空结果的来源变化拒绝码偏差和旧检索文案断言。R2-E 修复原错误码及审计，更新语义断言，并将收尾 SDK 的精确范围类型收紧为必填数组，与 Host 准入一致。Ruff `F,B020`、Python 字节码编译、工作树及暂存区空白检查通过。

```bash
export ANTHILL_R1_Q37_ARCHIVE=.anthill/ctbench/20261209-082017-Q37
export ANTHILL_R1_Q1_ARCHIVE=.anthill/ctbench/20261209-005213-Q1
export ANTHILL_STABILIZATION_Q1_REPLAY=1
export OPENAI_API_KEY=anthill-free-regression
anthill_r2_audit=.anthill/ctbench/r2-free
anthill_r2_tests=tests/integration

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r2_audit/r2-e-focus-http.json" -q --tb=short \
  "$anthill_r2_tests/test_r2_q37_robustness.py" --basetemp="$anthill_r2_audit/r2-e-focus"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r2_audit/r2-e-source-http.json" -q --tb=short \
  tests/unit/test_evidence_access.py tests/unit/test_evidence_access_security.py \
  tests/diagnosis/general_diagnosis/test_native_tools.py --basetemp="$anthill_r2_audit/r2-e-source"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r2_audit/r2-integration-http.json" -q --tb=short \
  "$anthill_r2_tests/test_r2_graceful_settlement.py" "$anthill_r2_tests/test_r2_evidence_retrieval.py" \
  "$anthill_r2_tests/test_r2_incremental_hypothesis.py" "$anthill_r2_tests/test_r2_scoping_resource_allocation.py" \
  "$anthill_r2_tests/test_r2_q37_robustness.py" --basetemp="$anthill_r2_audit/r2-integration"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r2_audit/r1-regression-http.json" -q --tb=short \
  "$anthill_r2_tests/test_r1_cross_scope_authorization.py" "$anthill_r2_tests/test_r1_skill_discovery.py" \
  "$anthill_r2_tests/test_r1_topology_extraction.py" "$anthill_r2_tests/test_r1_hybrid_topology_construction.py" \
  "$anthill_r2_tests/test_r1_multihop_integration.py" --basetemp="$anthill_r2_audit/r1-regression"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r2_audit/s5-s6-http.json" -q --tb=short \
  "$anthill_r2_tests/test_p3_s5_verification.py" "$anthill_r2_tests/test_p3_s6_cognitive_integrity.py" \
  --basetemp="$anthill_r2_audit/s5-s6"

.venv/bin/python scripts/run_r1_guarded_regression.py "$anthill_r2_audit/regression-http.json" -q --tb=short \
  -o junit_family=legacy --junitxml="$anthill_r2_audit/regression.xml" --basetemp="$anthill_r2_audit/regression"
```

```text
External HTTP attempts: 0
Real Provider requests: 0
Real Provider cost: USD 0
```

## 三次独立真实 Q37 实验准备

命令已核对 `run_ctbench.py --help`。本地端口 `127.0.0.1:8030` 有监听进程，本轮仅核查入口和监听。固定 `CTBench_question/37` 目录（910 份文件，以本报告目录聚合算法计算的 SHA-256 为 `0f9464a29783c7cca070b9fae6a478259d62dd440538b09a6e3ade8649725687`）。公开任务源文件 SHA-256 为 `118f285d7899cd29398b86ba804d04a9fc1eab7490a7232aa20ec79d4622cb6d`。批准后使用同一固定回环素材服务和私有 Provider 配置，在三份独立目录启用 SDK 归档。每 Case 期限 600 秒、模型调用上限 36，三次最多 108，Scoping 采用 8/8/24 KiB，模型为 deepseek-flash、温度 0、关闭 thinking，每请求最大输出 6000 tokens。实验需另行授权。

```bash
(
  set -eu
  : "${ANTHILL_R2_LIVE_ENV:?Set the separately approved Provider dotenv path}"
  test -r "$ANTHILL_R2_LIVE_ENV"
  anthill_r2_expected=063bd94939826d7a25bc98b434eb485c898572dedd037210bb9aaa666b0923d1
  test "$(.venv/bin/python -c 'from anthill.case.diagnosis_trace import runtime_source_identity; print(runtime_source_identity()["package_sha256"])')" = "$anthill_r2_expected"
  shasum -a 256 -c <<'SUMS'
bd9fe699be5b8852d7892cd19459f3dfdcdcd1cc0913043cc88784f1f86cafff  src/anthill/diagnosis/agents/definitions/scoping.toml
e07d4aaf053cec9a404274b610a77810cbff7f45c097ec6819097ad836412e85  src/anthill/diagnosis/agents/definitions/diagnosis.toml
43acb25ae065c1bc57ad692d1b3a0d80326d9a109468e45c6f05f0f97c152547  src/anthill/diagnosis/agents/definitions/verifier.toml
118f285d7899cd29398b86ba804d04a9fc1eab7490a7232aa20ec79d4622cb6d  CTBench_question/q37_full_question_information.json
SUMS
  .venv/bin/python - <<'PYTHON'
from hashlib import sha256
from pathlib import Path

root = Path("CTBench_question/37")
paths = sorted(path for path in root.rglob("*") if path.is_file() and path.name != ".DS_Store")
digest = sha256()
for path in paths:
    digest.update(path.relative_to(root).as_posix().encode() + b"\0")
    digest.update(sha256(path.read_bytes()).digest())
if digest.hexdigest() != "0f9464a29783c7cca070b9fae6a478259d62dd440538b09a6e3ade8649725687":
    raise SystemExit("Q37 capture tree differs from the frozen experiment input")
PYTHON
  anthill_r2_live_dir=$(mktemp -d .anthill/ctbench/r2-live-q37.XXXXXX)
  for anthill_r2_run in 1 2 3; do
    env -u OPENAI_API_KEY -u ANTHILL_MODEL_CONTEXT_TOKENS \
      OPENAI_BASE_URL=https://api.deepseek.com ANTHILL_DIAGNOSE=true ANTHILL_DEEPSEEK_THINKING=false \
      .venv/bin/python scripts/run_ctbench.py --question 37 --server http://127.0.0.1:8030 \
      --model deepseek-flash --archive-sdk --dotenv "$ANTHILL_R2_LIVE_ENV" \
      --run-dir "$anthill_r2_live_dir/$anthill_r2_run"
  done
)
```

按当前 DeepSeek Flash 高峰公开价，每百万输入 tokens 未缓存 USD 0.30、已缓存 USD 0.006，输出 USD 1.20。两份历史 SDK 的输入/输出总计分别为 436,867/7,298 和 676,421/9,446，按历史缓存量换算约 USD 0.08–0.15 每次。按历史最大输入 40,092 tokens 每请求、全部未命中缓存、36 次调用且每次满 6000 输出 tokens 作较保守的规划，约 USD 0.70 每 Case、三次 USD 2.08。输入规模、模型别名、账单和价格随实际环境而异，此估算不是账单上限。[DeepSeek 模型及定价](https://api-docs.deepseek.com/quick_start/pricing/)

逐案复核 Scoping 的调用、读、原文字节、查询、设备、配置及自动/自主拓扑和 handoff 未知条件。记录首 H 的轮次、材料、可检验预期、重复及零匹配 look、首 Goal、HVA 独立交付与取证、Claim/Relation、REPORT 的 coverage、verdict、未决及 GDA 修订。核对停止触发、收尾恢复与纠偏、正式决定、根因设备和配置对象、类别、根因集合匹配、遗漏与误诊、tokens、时间及费用。若仍不能稳定生成有用 H，回看实际 SDK、材料组织、引用摩擦、进展和资源。若环境发现不足，按 Trace 评估局部限额的影响。真实认知判据以候选是否组织有效调查及反馈和正式诊断质量为准。
