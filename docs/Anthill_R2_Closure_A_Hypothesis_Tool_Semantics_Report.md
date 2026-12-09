# R2-Closure A · Hypothesis Tool Semantics

## 实际 SDK 合同

开工分支 `feat/repair`，HEAD `30cde24560953454b83072ed4b0597a64c785c14`，运行包 SHA-256 `063bd94939826d7a25bc98b434eb485c898572dedd037210bb9aaa666b0923d1`。已有暂存区为空。

Q1 与 Q37 的第 8 个 SDK 请求均包含 `hypothesize`，原说明为 “Save candidates with a mechanism, rationale and permitted fault targets. Evidence is optional.” 请求均无候选，因此菜单隐藏 `verify`。成功轨迹 20261208-232458-Q1 的 SDK 0009 请求实际投影了原 `verify` 说明 “Delegate a decision-relevant question. The verifier chooses its own authorized reads and archive material.”

| 工具 | 现行参数 | 原 SDK 定义字节 | 本次 SDK 定义字节 |
| --- | --- | ---: | ---: |
| hypothesize | 必填 `hypotheses`，每项必填 `mechanism`、`rationale`、`fault_targets`，可选 `grounds` | 1325 | 1312 |
| verify | 必填 `question`、`rationale`、`target_hypotheses`，可选覆盖范围、目的、焦点和材料线索 | 3019 | 2987 |
| revise | 必填已交付假设引用，可选机制、理由、目标、四态、依据及 REPORT 引用 | 1684 | 1684 |
| respond | 三个互斥分支。完整分支要求相应归因锚点和独立 REPORT，其他分支按既有规则绑定依据 | 7514 | 依任务输出类别，受控案例 6037 |

字节按紧凑 UTF-8 JSON 序列化。历史 Q1/Q37 的 `respond` 包含 CTBench 输出类别，受控案例没有该目录。两份最新轨迹的候选和委派均为零。可确认的摩擦是工具说明只描述了保存参数，未交代候选生成的证据尺度。SDK 也重复投影了同一说明。模型的行动原因未知。

## 变更与消费者

- REPLACE `Hypothesize` 的 SDK 说明，明确尚有因果条件待确认时即可登记暂定解释，返回引用用于调查或独立验证。`Verify` 说明明确可检查未评价 H 的未决条件。GDA 原生注册表依旧从模型类生成工具定义，去掉这两个定义在参数根节点重复的说明。
- REPLACE GDA 已有认知段落，合并候选生成与验证的证据尺度，保留判别调查、原文授权和结案说明。Prompt 为 4,227 → 4,254 字节，定义版本 42 → 43。
- RETAIN `stage_cognition` 和运行时 `action_availability`。前者核对候选目标和显式来源，适用合法观测可作为调查起点。候选提交允许无正式引用，显式非法来源仍拒绝。候选无需 Claim、REPORT、最终锚点或完整因果证明。后者在收到已提交 H 且有相应授权和资源时开放 `verify`。RCA 独立 REPORT 准入继续由结案消费者检查。
- DEFER 真实 GDA 是否更早登记有调查价值的候选，留给独立决策实验。

## 定向验收

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-closure-free/rc-a-http.json -q --tb=short \
  tests/integration/test_r2_incremental_hypothesis.py \
  tests/diagnosis/general_diagnosis/test_native_tools.py \
  tests/diagnosis/general_diagnosis/test_l5_policy_decision.py \
  --basetemp=.anthill/ctbench/r2-closure-free/rc-a
```

30 passed。受控 SDK 请求验证实际工具和 Prompt，候选可指向非种子中间设备。创建后仍可观察，再派发 HVA 独立调查。SQLite 与恢复结果核对 REPORT 采用、图关系和 PARTIAL。负例拒绝未知或排除设备、把归档 locator 当依据以及不存在的外部 Span 引用。既有结案用例保留完整报告及锚点准入保护。同步及异步 HTTP 审计均为零外部尝试、零真实 Provider 请求和 USD 0。
