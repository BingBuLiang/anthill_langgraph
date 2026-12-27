# PoS + Wink 防空转实验

第一阶段只覆盖独立验证者。当前版本在同一个 `assist` 开关下覆盖 Scoping、GDA 和 HVA，使用现有模型输入给出建议。默认值仍为 `off`，保留已有 `shadow` 配置的兼容性。检测不参与故障判定，不新增工具、权限、模型调用、数据库表或结案逻辑。

## 当前版本的检测范围

| 角色 | 历史隔离和可见进展 | 可能收到的建议 |
| --- | --- | --- |
| Scoping | 启动任务或单个已送达的委托，使用已确认的拓扑和回显 | 换相邻链路核查，记录有据的拓扑。启动时可交接，受托时向委托方报告 |
| GDA | 当前诊断任务中的假设版本、认知关系、待调查设备和功能 | 复用已有证据，检查替代解释或独立故障 |
| HVA | 原有单个请求及其绑定的假设版本 | 检查未决条件、反证或按实际覆盖范围报告 |

按 case、实例、任务和执行版本隔离。新消息、未消费的消息队列、强制交接及原有保护提示优先。GDA 作为当前负责人时，只要外发委托的身份与绑定保持稳定，等待报告期间仍可检测其自身动作。发送前重新核对委托、待处理消息、任务和权限。未确认送达的提示不计入冷却。所有建议都可以被 Agent 忽略。

两批相邻且完全相同的无变化证据登记可生成 `repeated_unchanged_evidence`，不计作 PoS 分数。独立 HVA 的 `stalled_investigation` 则要求最近四轮的结构化判断和缺口相同、存在可证明的跨轮片段重访，且无实际进展。合法新读取、恢复与刷新不应被误判为 PoS 空转。二者与原有提醒共用发送前复核、优先级和容量保护。

### 在线评分

保留相邻两轮相同只读动作和回执的 `short_repeat` 快速检测。另一路 PoS 只统计已确认的进展或停滞，未知样本不计为停滞。新材料、主动刷新及恢复已移出上下文的回显不能作为空转证据。

本地实验采用递增窗口，与八样本参考公式分开验证。少于 3 个有效样本时不计算 H。3–7 个样本按实际样本数计算，最大滞后不超过窗口的一半。提前干预还要求停滞比例至少为 75%，且最后一批检查的动作与回执均在此前 7 个可比较批次内出现过。首次查看同一份回显的其他片段会记录 `NEW_READ_TARGET`，不会单凭短窗口干预。达到 8 个样本后只使用最近 8 个有效样本。两种窗口的 PoS 干预均要求最近两个相邻有效轮次没有进展或新增材料。评分、命中和送达应分开统计。

在主轨迹的 `invoked.pos_wink` 中查看 `precision`、`valid`、`window_kind`（`early` 或 `full`）、`h`、`pattern`、`trigger`、`candidate`、`attempted`、`suppressed`，再按同一个 `turn` 核对 `response.pos_wink_delivered`。不足窗口时查看 `unscoreable`。`priority_reason` 是当前轮的优先级，`last_sample` 是前一已处理批次的状态，`excluded_counts` 是最近至多八个同作用域批次中的排除原因；窗口重叠，不能逐轮累加为全局总量。第一阶段的回放脚本仍只用于验证者归档，不代表三角色在线效果。

## 第二阶段离线验收口径

基线为实验分支上的 `5acb6fe4`。在同一工作区保留未提交差异，比较相同的离线用例与 pytest node ID；现有失败与新增失败分开记录。不运行真实模型或 shadow 实验。空拓扑历史修复属于通用投影，与实验开关无关。

历史运行的统计以主结果 JSON 为准：**评分、候选、尝试和实际送达分别计数**；仅同一 `turn` 的 `response.pos_wink_delivered == true` 是送达。`h=0` 是有效分数。旧轨迹如果没有样本排除等字段，按不可获取处理，不把后见信息填回旧轮次。

三角色只读归档汇总（可以传主结果 JSON 或运行目录；不启动模型或回放服务）：

```bash
python -B scripts/summarize_pos_wink.py \
  "$HOME"/anthill-claude-runs/20261225-{163434,164130,164700}-Q37-deepseek-flash
```

下一轮先核对稳定性和原因（正常结束、策略异常、上下文失败、预算耗尽），再按 Scoping、GDA、HVA 分开看有分数的窗口数、重复读率、无变化证据写入批次、纯在途请求与真正新消息的抑制比例，以及独立报告的接收率。收到提示的本轮回复及后两次同实例、同任务调用，分别检查原动作是否重复、新材料/证据、假设修订或被接收的报告；不满窗口标截尾。工具名换了不等于恢复。诊断效果单列交卷率、根因命中数、误报数和完整答对率，不以提示次数替代。

## 方法与来源

- [PoS 论文 §3.3、附录 D.4 和 F](https://arxiv.org/html/2610.01415v1)。已核对作者仓库 `6818cfa6434dbc91fcf67f0b3eb12a91db47433f`：`belief/trappingDetection.py::detect_belief_trapping`、`belief/recoveryPlanning.py::compose_recovery_instruction`、`belief/progressScoring.py::diagnostic_progress`。按任务书公式独立实现，未复制源码。Anthill 不使用上游推断置信度阈值、自然语言缺口匹配或 Belief Sentinel，而以 Host 能确认的材料及诊断变化为依据。
- [Wink 论文 §3、§4 与图 4](https://arxiv.org/html/2602.17037v2)。复用它的局部干预思路，而不是其异步模型观察器；本阶段由 Host 在轮次边界判定。未使用 Wink 源码，也不把论文效果或历史回放当作 Anthill 的真实效果。

## 本地验证与回放

在仓库根目录运行，下例使用已配置的 Python 3.13 和测试环境。离线运行器会阻断真实 HTTP / socket 请求，并单独写出审计摘要。

```bash
OUT=$(mktemp -d /tmp/anthill-pos-wink.XXXXXX)
python -B scripts/run_r1_guarded_regression.py "$OUT/pytest-audit.json" -q -p no:cacheprovider \
  tests/unit/test_pos_wink.py tests/unit/test_pos_wink_replay.py tests/integration/test_verifier_pos_wink.py \
  tests/integration/test_owner_pos_wink.py -k 'not shadow'
python -B scripts/run_r1_guarded_regression.py "$OUT/pytest-all-audit.json" -q -p no:cacheprovider
python -m ruff check src tests
PYTHONPATH=src:. python -B scripts/replay_pos_wink.py --run-dir "$HOME/anthill-claude-runs/20261224-230044-Q37-deepseek-flash" \
  --out "$OUT/230044"
```

历史回放只读原始归档，把不可重建的量记为未知。离线候选不是实际送达；历史轨迹也不能证明当时模型收到建议后会换一种行动。实时评估须单独记录实际送达、送达当轮回复及后两次同实例同任务调用是否复发、产生有效诊断更新或提交合规报告；观测不足三轮标为截尾。无正式答案时精确率未定义、召回为 0，不能按轨迹里的猜测补分。

## 关闭与后续真实测试

关闭用 `export ANTHILL_POS_WINK=off` 或 `unset ANTHILL_POS_WINK`；从新 case 验证，不强改已开始 case 的模式。若需撤销已经发布的代码，在个人分支对本阶段提交执行 `git revert <本阶段提交>`，正常推送，不重写分支历史。

以下命令会调用真实模型，必须由实验负责人批准后运行。本轮没有运行它们。已核对现有脚本使用 WSL 主工作区、8037 回放服务、同一 DeepSeek 模型、关闭 thinking、80 次上限；通过进程环境传入实验开关。

```bash
ANTHILL_POS_WINK=assist bash ~/anthill-test-deepseek.sh 37 deepseek-flash
```

本轮直接使用 assist。按角色分别统计有效窗口、实际送达和送达后重复情况，另行统计最终根因命中和结案。角色覆盖和窗口同时变化，历史对比无法分离两项改动各自的贡献。

## 第一阶段历史回放结果

| 归档时间 | 模型调用 / 动作 / 事件 | 验证者模型调用 / 动作 | 短期候选 |
| --- | --- | --- | --- |
| 22:36:19 | 80 / 176 / 734 | 21 / 49 | 0 |
| 23:00:44 | 80 / 194 / 774 | 16 / 41 | 第 71、80 轮完成后各 1 次 |
| 23:12:48 | 80 / 184 / 768 | 25 / 52 | 0 |

主样本第 71 轮后的候选有下一次调用（第 72 轮）；第 80 轮后的候选已截尾。三份历史轨迹的真实送达均为 0，恢复效果未知。第 74 轮的新邻居观测和第 79 轮的新页不算重复。主样本第 75–80 轮的 12 个动作中，9 次读取已有片段（2 次可证同窗口当时可见，7 次无当时可见证明）、2 次确定性拒绝、1 次首次取得片段；9 次旧片段不等同于 9 次物理读。三份档案缺少可可靠还原的逐轮活跃缺口世界，完整 PoS 评分覆盖为 0；没有读最终图或标准答案来补值。留出样本无短期候选不表示没有其他空转行为。

第 71 轮的离线日志节选（未发给模型）：

```json
{"actor":"A4","call":71,"valid_window":0,"gap_precision":"coarse","candidate":true,"trigger_reason":"equivalent_read_only_batch","attempted":false,"delivered":false,"eligible_future_call":72,"outcome":"unknown_no_intervention"}
```

## 第一阶段本地验收记录

个人分支的 28 项新增离线用例通过。脚本化 SDK 在 off/shadow 的完整请求体（包括菜单、剩余额度）及用量、决策上等价，只归一化随机引用；assist 实际收到一条提醒。覆盖新材料读取、已驱逐内容恢复、小容量回退、一次供应商容量重试、优先级抑制，以及部分反证通过原报告协议交回与不当支持被拒。网络护栏记录 0 个外部 HTTP 尝试、0 个真实供应商调用。新增文件 Ruff 通过；仓库原有 Ruff 问题未在本任务修复。

80 次历史调用结果与脚本化测试不代表真实模型效果。完整 PoS 分类由公式向量验证；没有把历史档案当成一次线上长窗口验证。进程级故障重启与真实异步消息竞争未做端到端故障注入。


## Phase 3：HVA 混合读取漏检

本轮基线是 `experiment/pos-wink-q37` 的完整 Phase 2 工作树（HEAD `5acb6fe4`），不是该提交的裸内容。修改前在仓库外保存源码指纹、文件清单及相关文件字节副本。Phase 3 只改 `host/pos_wink.py` 中的防停滞候选识别，以及独立的离线统计、测试和说明；不改变 Host 的通用调度、读取、进展、原生协议、证据、权限、结案或工作集保留策略。

- **检测。** 只在已有合法 HVA 委托内接受新的混合路径。必须同一任务、委托、假设版本、执行和授权视图，连续四轮无新材料、实质进展或认知提交，且 assessment 和 gap 经原有空白规范化后完全一致。每批至少含一条同轮模型输入中完整可见、已见、精确版本与区间的真实重读，和至少一条可验证为成功但空输出的原生 CLI。空输出不是材料、设备状态证据、PoS 样本或有效重访。设备、命令、参数、有效区间的来源与摘要、顺序和条数都用于比较；自由文本 purpose、原生调用 ID 和空观测每次新分配的 ID 不参与比较。任何未验证回执、部分可见、恢复、刷新、未知错误、新页、授权快照改变、委托变动、缺失判断或混入其他动作，都不能拼接这个窗口。普通调查路径维持原样。
- **候选与投递。** 继续使用 `stalled_investigation` 和原提示，命中混合窗口时在内部 trace 额外记录 `trigger_detail=mixed_empty_cli`。签名、命令、设备、判断正文不进入模型输入或统计。优先序、预算、容量回退、发前撤销、冷却、已有反馈、重试和送达确认沿用原实现。保持默认 off；只有已确认轮次的 `response.pos_wink_delivered=true` 才算实际送达。没有调整 PoS 公式、阈值或评分输入，混合轮可继续记作 `MIXED_BATCH`、`h=null`。
- **离线统计。** `summarize_pos_wink.py` 保留旧键和 `reread`：使用 read_cli/read_observation 上布尔 `_redelivered` 的旧分子分母。新增同轮实际输入的 `full/partial/absent/unknown`（四类之和等于分子），需要同 actor/turn 的成功请求与响应 attempt 和 wire 摘要匹配、版本化源、原文投递确认及半开区间覆盖；不可核对时分到 unknown，不从最终材料池倒推。空输出与混合批次是暴露量，不是合格窗口。各阶段分别报告判定、尝试、准备抑制、发送撤回和送达；旧归档缺 trigger_detail 不反填。送达后观察当前及后两次同作用域回复，遇到任务/委托/执行切换即停止；范围比对只以前两批同作用域回执为参考，观察不足标截尾。首次材料、登记或停止都不能单独证明脱困。

### Phase 3 离线复现

在 WSL 原项目目录、已有测试环境内执行。守卫会审计外部 HTTP 与真实模型请求。不要启动真实模型或 shadow 实验。

```bash
OUT=$(mktemp -d /tmp/anthill-wink-phase3.XXXXXX)
python -B scripts/run_r1_guarded_regression.py "$OUT/pytest.json" \
  -q -p no:cacheprovider --tb=short -k 'not shadow' \
  tests/unit/test_pos_wink.py tests/unit/test_pos_wink_replay.py \
  tests/unit/test_summarize_pos_wink.py tests/integration/test_verifier_pos_wink.py \
  tests/integration/test_owner_pos_wink.py tests/integration/test_pos_wink_phase2_boundaries.py \
  tests/integration/test_host_no_progress.py tests/integration/test_host_read_loop.py \
  tests/integration/test_repetition_feedback.py tests/integration/test_host_concurrent_scheduling.py \
  tests/integration/test_working_set_reconstruction.py tests/integration/test_working_set_projection.py

python -B scripts/summarize_pos_wink.py \
  "$HOME/anthill-claude-runs/20261225-234917-Q37-deepseek-flash" \
  "$HOME"/anthill-claude-runs/20261226-{013923,014803}-Q37-deepseek-flash > "$OUT/history.json"
```

真实归档只读观察（候选、尝试和送达为当时旧版实际日志）：

| 归档 | 调用 | 重读 | 有效 PoS 评分 | 候选 / 尝试 / 送达 | 完整 / 部分 / 不在输入 / 未知 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 234917 | 80 | 60/143 | 7 | 2 / 1 / 1 | 21 / 4 / 35 / 0 |
| 013923 | 53 | 24/63 | 9 | 0 / 0 / 0 | 1 / 3 / 20 / 0 |
| 014803 | 56 | 21/92 | 0 | 0 / 0 / 0 | 0 / 6 / 15 / 0 |
| 合计 | 189 | 105/298 | 16 | 2 / 1 / 1 | 22 / 13 / 70 / 0 |

在 234917 归档中，A3 的 #56 是首次材料，#58、#60、#62、#64 才是四轮有效混合重读；用真实历史已确认输入做前缀复核，Phase 3 最早可以在准备 #66 时识别为候选。#66 回复不参与这个判定，历史上 A3 并没有收到该提醒。唯一真实历史送达来自 A4 的旧 `short_repeat`，不能归因于本轮新增路径。

### 后续实验口径

用户另行启动真实实验。隔离本次修复时对比完整 Phase 2 + assist 和 Phase 3 + assist；衡量整套防停滞时才用同源码的 off 与 assist 对照。不以历史不同配置代替因果对照。先记合格片段数、首次候选延迟、误提示及抑制，再记实际送达和后续三次窗口里的同批复发、有效新增证据、认知修订、已接受报告和截尾。同步记录全部启动的停止原因、预算及正式提交质量。未遇到混合模式、识别到候选、实际收到提示和诊断脱困是四个不同结论。


## Phase 4：已可见技能与原文一起复读

基线为 `experiment/pos-wink-q37` / `54b06af0667f8310b6dc77a7f8ba1939b9b6ef5d`，开始时工作区和暂存区均无差异。

- **唯一新增在线行为。** HVA 的同一委托内，若最近两个已完成批次各自只包含已可见的精确技能和各自输入中完整可见的相同读取，且有证明两批无进展，则可产生原有 `short_repeat`，日志细分为 `mixed_visible_skill_read`。技能身份取 ID、章节、技能版本、引用版本和内容摘要；依据各自输入的 `visible_skills` 与原文范围核对，不靠适用性标记或自由文本。首次加载、目录查询、未知或被拒动作、缺回复、作用域或快照变化、部分可见、真实恢复和新材料都不合格。交错的另一个实例不占用其相邻窗口。
- **评分和投递不变。** 技能不加入通用只读回执，不贡献 PoS 样本；该候选仍可与 `last_sample=MIXED_BATCH`、`h=null` 并存。保留原提示、候选边界、节流、容量、新输入、授权检查及重试规则。只有同轮确认回执算实际送达。比较键不进入提示和日志；Scoping/GDA 与关闭模式不走新路径。
- **离线新增字段。** `already_visible_without_flag` 是旧缺布尔标志读动作的子集，而不是旧重读分子或分母的增量，另外独立核对可见性。顶层 `offline_observations` 记录连续观察片段、未知缺口、实际候选/送达、重复恢复的轮次和评分样本更新。送达后的三次同作用域回复区分原文命中与整批复发；参照仅以前两批为限。仅靠分数或窗口大小不变，不能认定样本没有更新；缺字段或范围证据时保留未知。离线反复恢复不触发新策略，也不能直接判定为浪费。

### Phase 4 复现与证据

在原 WSL 项目目录、已有 Python 3.13 测试环境执行；全量命令不启动真实模型，不运行 shadow。

```bash
OUT=$(mktemp -d /tmp/anthill-wink-phase4.XXXXXX)
python -B scripts/run_r1_guarded_regression.py "$OUT/green.json" -q \
  -p no:cacheprovider --tb=short -k '(visible_skill_read or phase4) and not shadow' \
  tests/integration/test_verifier_pos_wink.py tests/unit/test_summarize_pos_wink.py
python -B scripts/run_r1_guarded_regression.py "$OUT/all.json" -q \
  -p no:cacheprovider --tb=short -k 'not shadow'
python -B scripts/summarize_pos_wink.py \
  "$HOME"/anthill-claude-runs/20261226-{201002,202001,204542}-Q37-deepseek-flash
```

真实 Host、模拟 SDK 的同一正例在旧代码上到达触发断言但没有候选。修复后，第 4 次 HVA 输入收到一次提醒；当轮模拟执行新读取，第 5 轮登记证据，第 6 轮接受报告。脚本证明投递，不衡量真实模型。

三份 Phase 3 归档原有的 236 次调用、179/379 重读、15/5/159/0 可见性、9 次可评分调用及 1/1/1 候选/尝试/送达不变。新增的明确已可见但缺布尔标志计数依次为 2/1/0。E 的 #65 是首次技能加载和读取；#67、#69 在各自输入中证据齐备，新规则用准备 #71 前的前缀得出最早候选，不依赖 #71 之后的回复。独立的后段核查显示 #75 虽无布尔标志，窗口仍可证明完整可见。E 历史真实送达仍仅 A2 #32，A4 无历史送达。D A3 的 #60/#66、#61/#68 反复恢复同一组范围，并非驻留复读；F A3 #72–79 的八次评分也不是八个独立停滞片段。

下轮实验只由用户单独启动。比较冻结的 Phase 3 + assist 与 Phase 4 + assist 时，分别记录适用片段、候选延迟、抑制/撤回、确认送达、原批次复发、实质新增证据和报告。没有适用片段不等于机制无效；送达不等于诊断质量提升。

### WSL 重启后的离线补跑

| 范围 | 通过 | 失败 | 跳过 | 排除 | 守卫记录的连接尝试 | 真实模型请求／费用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Phase 4 专项 | 17 | 0 | 0 | 27 | 0 | 0／0 |
| 关联回归 | 257 | 87 | 2 | 2 | 0 | 0／0 |
| 全量守卫回归 | 2250 | 242 | 71 | 16 | 27（被拦截） | 0／0 |

关联回归未出现 WSL 挂载 I/O 错误；其中 24 项为并发超时。全量用时 3:20:32，退出码 1；实际筛选为 `-k 'not shadow and not test_gns3_console and not test_console_script_pushes_commands_and_detects_rejection'`。失败清单末段包含 GNS3 client/environment 测试；守卫没有放行记录中的连接尝试。关联与全量失败数不可相加。WSL 临时审计目录在最终核对时已不可用，以上全量数据来自完整进程的退出摘要，不据此推断全量挂载错误数或逐项基线归因。专项验证通过，但不能宣称全量通过或没有新增回归。8037 未由本次验证启动，未运行 shadow 或真实模型。
