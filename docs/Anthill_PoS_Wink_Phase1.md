# PoS + Wink 防空转实验

第一阶段只覆盖独立验证者。当前版本在同一个 `assist` 开关下覆盖 Scoping、GDA 和 HVA，使用现有模型输入给出建议。默认值仍为 `off`，保留已有 `shadow` 配置的兼容性。检测不参与故障判定，不新增工具、权限、模型调用、数据库表或结案逻辑。

## 当前版本的检测范围

| 角色 | 历史隔离和可见进展 | 可能收到的建议 |
| --- | --- | --- |
| Scoping | 启动任务或单个已送达的委托，使用已确认的拓扑和回显 | 换相邻链路核查，记录有据的拓扑。启动时可交接，受托时向委托方报告 |
| GDA | 当前诊断任务中的假设版本、认知关系、待调查设备和功能 | 复用已有证据，检查替代解释或独立故障 |
| HVA | 原有单个请求及其绑定的假设版本 | 检查未决条件、反证或按实际覆盖范围报告 |

按 case、实例、任务和执行版本隔离。新消息、待返回的请求、强制交接及原有保护提示优先。未确认送达的提示不计入冷却。所有建议都可以被 Agent 忽略。

### 在线评分

保留相邻两轮相同只读动作和回执的 `short_repeat` 快速检测。另一路 PoS 只统计已确认的进展或停滞，未知样本不计为停滞。新材料、主动刷新及恢复已移出上下文的回显不能作为空转证据。

本地实验采用递增窗口，与八样本参考公式分开验证。少于 3 个有效样本时不计算 H。3–7 个样本按实际样本数计算，最大滞后不超过窗口的一半。提前干预还要求停滞比例至少为 75%，且最后一批检查的动作与回执均在此前 7 个可比较批次内出现过。首次查看同一份回显的其他片段会记录 `NEW_READ_TARGET`，不会单凭短窗口干预。达到 8 个样本后只使用最近 8 个有效样本。两种窗口的 PoS 干预均要求最近两个相邻有效轮次没有进展或新增材料。评分、命中和送达应分开统计。

在主轨迹的 `invoked.pos_wink` 中查看 `precision`、`valid`、`window_kind`（`early` 或 `full`）、`h`、`pattern`、`trigger`、`candidate`、`attempted`、`suppressed`，再按同一个 `turn` 核对 `response.pos_wink_delivered`。不足窗口时查看 `unscoreable`。历史回放脚本仍用于第一阶段的验证者归档，不用于统计当前三角色在线效果。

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

历史回放只读原始归档，把不可重建的量记为未知。离线候选不是实际送达；历史轨迹也不能证明当时模型收到建议后会换一种行动。实时评估须单独记录实际送达、之后三个同角色有效轮次的复发、有效诊断更新和合规报告；不足三轮且未复发记为截尾。无正式答案时精确率未定义、召回为 0，不能按轨迹里的猜测补分。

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
