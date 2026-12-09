# R2-Closure C · Verification Calibration

## 实施

- REPLACE HVA Prompt 中的证据充分性段落及 `report` 的工具说明。核定指定命题时可以综合直接观测、间接证据、领域语义和有判别价值的对照。观察不可取得本身没有证据方向。实质未决条件写入 `unresolved`。只影响精度的观测限制在现有 `rationale` 说明。原工具说明把 REPORT 的时机绑定到无法继续补齐材料，本轮改为在依据足够或实质缺口仍未解决时报告。
- RETAIN Claim 独立交付、版本、图关系、四态、Scope 与 REPORT 的实际覆盖和执行记录。`prepare_report`、REPORT 交付、独立验证与 C07 准入均沿用原合同。Host 继续核定真实生产者、适用性、来源闭包和 REPORT 消费。
- RETAIN 领域 Skills。本工作包没有变更 Skill 内容。
- DEFER 真实 HVA 对证据尺度的自主选择。两份最新真实档案均未运行 HVA。

HVA 定义版本 29 → 30，Prompt 4,036 → 4,773 字节。旧 Prompt 已要求区分局部状态与因果贡献。新段落明确间接证据的充分性、观测能力限制以及局部前提与完整机制的覆盖边界。

## 独立材料组与生产结果

使用有明确标签的合成 OSPF 数据。HVA 经真实 Assignment 恢复自身的配置、邻居原文，另读取接口状态，用自身 Receipt 建 Claim 并引用原文与 Claim 提交 REPORT。预设判断属于 MockTransport。

| 组 | 实际材料 | 受控结果 |
| --- | --- | --- |
| V1 | 进程 10 的 passive 配置、空邻居表、接口当前为 Passive，且同进程其他接口有 Full 邻居。无报文时间戳。 | FULL_MECHANISM / SUPPORTED，精度限制记录在 rationale。GDA 用合法配置锚点提交 COMPLETE。 |
| V2 | 进程 20 的 passive 语句，进程 10 的邻居状态缺接口绑定，接口视图无法给出进程和 area。 | FULL_MECHANISM / PROVISIONAL 或 UNDETERMINED 可完成并送达。PREMISE_ONLY / SUPPORTED 仅支持配置语句存在。三支均不能完成 RCA，随后提交 PARTIAL。 |
| V3 | 进程 10 的显式非 passive 例外、活动 Hello 定时器和 Init 邻居。 | REFUTED 正常送达，完整提交触发 C07，GDA 采纳后把候选修订为 REFUTED。 |

`scripts/run_r2_closure_verification.py` 复用已有 S5 受控前缀和隔离 HVA 的 SDK 入口。默认使用 MockTransport。三个材料组可分别冻结，保留真实独立实验入口。

## 定向验收

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-closure-free/rc-c-http.json -q --tb=short \
  tests/integration/test_r2_closure_verification_calibration.py \
  tests/integration/test_p3_s5_verification.py tests/integration/test_p3_diagnostic_response.py \
  --basetemp=.anthill/ctbench/r2-closure-free/rc-c
```

30 passed。实际 SDK 核对 Prompt、工具、覆盖和报告。SQLite 恢复核对正式结果，Trace 核对独立 HVA Receipt、Claim 的依据闭包、报告采用和 C07 原子提交保护。外部 HTTP 尝试 0，真实 Provider 请求 0，费用 USD 0。
