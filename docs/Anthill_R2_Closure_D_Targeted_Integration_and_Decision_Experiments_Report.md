# R2-Closure D · Targeted Integration and Decision Experiments

## 真实档案与回放边界

| 历史运行 | S0 候选调查机会 | S1 停滞计数 2 | S2 开放 Replanning | S3 SETTLEMENT |
| --- | --- | --- | --- | --- |
| Q1 111337 | SDK 0008。两端的 VRRP 状态、配置和地址回显已同时呈现。 | SDK 0013 / diagnosis:5 | SDK 0014 / diagnosis:6。13 个原文窗口。 | SDK 0015 / diagnosis:7 |
| Q37 111656 | SDK 0009。客户端和服务端地址/路由，汇聚、核心和 HQ 网关的相关观测已经呈现。 | SDK 0012 / diagnosis:4 | SDK 0013 / diagnosis:5。10 个原文窗口。 | SDK 0014 / diagnosis:6 |

两份 S2 都没有 H、REPORT 或保留 Span，停止计数为 3。历史 SDK 的收尾菜单在 S3 只有 `look` 和 `respond`。历史 Q1、Q37 各用七次 Scoping 调用，总调用 21、18，各提交正式 PARTIAL，分别保存 8、7 个正式依据 Span。两份档案均未调用 `hypothesize`、`verify`，没有结案拒绝。原始执行原因记录为 NO_PROGRESS。

本轮沿用只读 SQLite 与原始 HTTP 回显，将 Q1 SDK 0001–0013、Q37 SDK 0001–0012 的历史响应交给生产 Host，经 SDK、授权、真实采集归档、绑定和交付重新执行。按设备、命令、范围和摘要重新绑定引用，新 Case 的 Receipt 独立生成。S2 的原文覆盖与档案一致。历史最终文本、未出现的内部推理和未来证据均不参与续演；S3 只核对收尾合同。已有档案内容由输入哈希、原始请求与 SQLite 记录核对。所有续演回复都有单独 SDK 文件，保留生产 Trace 和 SQLite。

| 受控分支 | 结果 |
| --- | --- |
| Q1 续演 | Replanning → 暂定 H → RESET → verify → Assignment → HVA 两份独立配置 Receipt → Claim / SUPPORTS → PROVISIONAL REPORT → GDA Revision → PARTIAL。共 22 次 SDK 调用，其中 Scoping 7、GDA 10、HVA 5，档案物理读取 11 次。 |
| Q37 续演，两次独立 Case | 无可辩护 H，Replanning 后继续一次无匹配查询，按旧阈值进入 SETTLEMENT。一次引用客户端路由表提交合法 PARTIAL，另一次合法 ABSTAIN。每次均为 14 次 SDK 调用、9 次档案物理读取。 |
| 独立评价正反例 | RC-C V1 用配置锚点和完整独立支持提交 COMPLETE。V2 保留实质未决与局部覆盖。V3 的 REFUTED 触发 C07，随后 GDA 修订。R1 已存档的成功 Q1 完整诊断同时通过生产链离线回放。 |

## 后续 GDA 决策实验已准备

`scripts/run_r2_closure_decisions.py --run-dir <新目录>` 默认只运行两组离线入口检查。冻结起点为 Q1 的 SDK 0014，原请求摘要 `35c419b17a9892004e8e21d7c5878b99a6cd218dcb1022d81354c966961089e1`，源 SQLite `310dce059969483bff6a46ec52911882c06ac73cc906658c383ba05e7dc846af`。实际运行中的 Case 身份、时间和 Receipt 会重新产生，比较保留同源正文、范围、菜单、Task 授权和资源状态。实验复用原始前缀回放入口，直接从 S2 观察选择，历史前缀不消耗真实模型调用。

- Baseline 采用历史 GDA SDK 系统正文、旧 `hypothesize` 和 `verify` Schema 及通用 Replanning 提示。旧 `verify` 来自实际包含它的 20261208-232458-Q1 SDK 0009。Treatment 使用本轮生产 Prompt、工具说明与反馈，工具和授权能力与 Baseline 一致。两组使用 `deepseek-flash`、温度 0、关闭 thinking，输出上限 6000 tokens，不强制工具选择。
- 获得授权后，`--live --expected-runtime-sha256 <已复核指纹>` 是实际专项入口。每组运行三个独立 Case，按组交错运行。每 Case 2–3 次 GDA 上游尝试，默认最多 18 次。达到上限、Host 进入收尾、模型自行完成，或 Host 接受首个 Verification Goal 时结束观察。已接受的 Goal 经生产执行派发或记录阻塞。若启动 HVA，只返回标记为受控且没有独立判断的报告，测量结果不含 HVA 表现。申请额外角色动作会留下超出测量范围的受控失败。未归档的读取保留实际不可获得反馈。
- 归档包括 `frozen_inputs.json`、每组 `experiment.json`、测量 SDK 请求与响应、真实上游尝试审计 `paid.jsonl`、生产 Trace 和独立 SQLite。先核对真实候选提交及首个提交所需调用数，评估候选的因果具体性、观测基础、实际可调查性，以及 Goal 对候选未知的判别价值。副指标为重复 look/读取、机械准入错误、新观测、认识变化、Token、耗时和费用。工程 Mock 检查了两组能得到同等材料和菜单，并能在两次受控决策后实际派发 Goal。
- 对比只评价工具说明、Prompt 和 Replanning 的组合。重建后的标识和时间不同，旧答复的上下文只复用了确认的公开工具行为。回放环境缺少未归档命令，样本小且只有一个冻结起点。后续真实实验需单独授权最多 18 次 GDA 请求。
- 用历史 SDK 0014–0016 的实际用量估算，三个请求约 106k 输入和 450 输出 tokens。六个 Case 都用满三次时，约 635k 输入、2.7k 输出。按历史缓存比例约 USD 0.07–0.14，输入全未缓存且按高峰计价约 USD 0.19。按每次 40k 输入和 6k 输出作规划约 USD 0.35。实际用量与账单以该轮 Provider 审计为准。[DeepSeek 官方定价](https://api-docs.deepseek.com/quick_start/pricing/)

## HVA 验证尺度实验入口

`scripts/run_r2_closure_verification.py v1|v2|v3 --run-dir <新目录>` 可分别准备三个合成材料组。默认走 Mock SDK；本轮三个入口都完成离线检查。Fixture 输入指纹依次为 `198598d9c024a58d14ff907045e7bda9cac8ae0b52adbcb2497fce3f8533b103`、`53d30f18c76254ff22b1c3c43211de2e77e436e3ce15c0eb8a4a84d2af115191`、`b3af4bbff0bf9ac2b462ef6bd6b8d17533823fc9aa712b71af9cbda87814e48b`。

后续可分别观察最多 5 次 HVA 调用，三组共最多 15 次，保持同一模型、目标选择策略与授权。主指标是独立报告对充分间接证据、实质未知及反证的区分，辅助指标为依赖不可获得理想观测的程度、独立引用与 Claim、方向、覆盖和实质未知是否一致。该项与 GDA 预算分开，需独立授权。合成材料用于隔离证据尺度差异。

## 交付和验收

- EXTRACT 现有离线回放的 SDK 续演入口供生产集成测试和专项实验共用，保留旧脚本的同步受控续演消费者。仅实验可为无档案命令返回明确不可用。RETAIN 原始动作解释、Case 与角色保护、历史终态与证据真实性。
- RC-D 定向 5 passed，涵盖历史前缀续演、两个实验组的实际 SDK 投影和已接受但无预算 Goal 的明确 BLOCKED。R2、R1、S5/S6 定向联合分别为 13、18、13 项通过。RC 联合验收为 19 项通过。两个 CLI 的同步、异步外部 HTTP 拦截审计都为零。正式全量 1374 passed、1 skipped。
- DEFER 真实认知验收和任一单项变量消融。两份运行以正式 PARTIAL 结案的事实继续单独保留。

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-closure-free/rc-d-http.json -q --tb=short \
  tests/integration/test_r2_closure_archive.py \
  tests/integration/test_c3_report_authority.py::test_accepted_open_goal_with_no_read_budget_is_blocked_without_handoff \
  --basetemp=.anthill/ctbench/r2-closure-free/rc-d
```
