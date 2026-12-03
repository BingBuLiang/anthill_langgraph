# adapt_ctbench — ADAPT 跑 CTBench 故障定位 Q1

将 [Cisco ADAPT](https://github.com/cisco-ie/adapt)（AI-Driven Action Planner &
Troubleshooter，LangGraph + PydanticAI 多 agent 网络排障框架）适配到 CTBench
故障定位基准的第 1 题，作为与 anthill_langgraph **同范式公平对比**的另一套实现。

> 本目录是 ADAPT 源码的**改动版完整副本**（MIT 协议，保留原 LICENSE）。
> 改动仅用于让 ADAPT 能在 CTBench 标准答案格式下评测，不修改任何 agent 自带提示词。

---

## 目录结构

| 路径 | 用途 |
| --- | --- |
| `run_ctbench_q1.py` | 评测入口：跑多 agent 工作流 → 提取答案 → 对标准答案打分 |
| `ctbench_driver.py` | 只读加载 `CTBench_question/server_clean_c.py`（anthill 同款模拟器），脱机解析命令回显，与评分环境逐行一致 |
| `ctbench_prompts.py` | 经 ADAPT 原生 `golden_rules` / `custom_instructions` 注入的环境适配 + 诊断方法论（无任何答案元素） |
| `graph.py` | ADAPT 工作流，新增 `ctbench_mode` 分支（命令走 replay 解析器，不 SSH） |
| `agents/` | 5 个 agent（改 logfire：空 token 不触发网络调用） |
| `requirements_ctbench_NOTES.md` | 实测依赖版本（pydantic-ai 2.77.0 等，官方 0.2.11 不兼容） |
| `.env.example` | 环境变量模板（含 `CTBENCH_DATA_ROOT` 说明） |

配套数据在仓库 `CTBench_question/`（47 台设备回放 + `server_clean_c.py` + 题干标注）。

---

## 安装

```bash
# 1) 创建 venv（Python 3.12+）
cd adapt_ctbench
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux/macOS

# 2) 安装依赖（注意：官方 requirements.txt 的 pydantic-ai 0.2.11 有硬性不兼容，
#    务必按 requirements_ctbench_NOTES.md 升级）
pip install -r requirements.txt
pip install "pydantic-ai==2.77.0" "pydantic-ai-slim==2.77.0" \
            "langgraph==1.2.25" "logfire==6.1.0" "openai==3.62.0"

# 3) 配置环境变量（不填也能跑：模型默认走 OpenAI；数据路径自动相对定位）
copy .env.example .env         # Windows
# cp .env.example .env         # Linux/macOS
```

在 `.env` 里至少填：
```
OPENAI_API_KEY=sk-...          # 或换成 DeepSeek 等任意 pydantic-ai 支持的 provider
# 可选：REASONER_MODEL / LARGE_MODEL / SMALL_MODEL（默认 openai:o4-mini / gpt-4.1 / gpt-4.1-mini）
```

---

## 运行

```bash
# 冒烟验证（不发 LLM 请求，~10s）
python run_ctbench_q1.py --dry-run

# 完整评测（发 LLM 请求）
python run_ctbench_q1.py

# 可选参数
python run_ctbench_q1.py --max-steps 8 --primary-device Core_SW_01
```

输出：
- 终端打印 `==== CTBench Q1 answer ====`、`==== Standard answer ====`、`==== Score ====`
- 答案文件 `CTBench_answers_q1.txt`（单行、无空行、英文符号）
- 评分文件 `CTBench_score_q1_<ts>.json`
- 完整诊断轨迹 `workbench/results_<ts>.json`

### 复评分（不重跑 agent）
```bash
python run_ctbench_q1.py --result-json workbench\results_<ts>.json
```

> PowerShell 里 "Exit code: 1" 是 stderr 警告的包装；只要出现 `==== Score ====` 即运行成功（`$LASTEXITCODE` 实际为 0）。

---

## 与 anthill 的公平性约定

- **同一张卷**：后端只读加载 `CTBench_question/server_clean_c.py`（与 scoring server 同源），命令解析/回显/错误文本逐行一致。
- **零答案泄漏**：prompts 只含环境约束（华为 CLI、只读、`Hostname::` 语法、输出格式）+ 通用诊断方法论（跨设备比对、证据交叉验证），**不含**具体 IP、故障分类名、VRRP 组号或症状→根因映射。
- **同一把尺**：评分精确匹配 `standard_answer`（`Core_SW_01;Vlanif120;interface IP error`）。
- **提取不纠偏**：若 ADAPT 判错，提取层如实输出错误结论（F1=0），不拉回正确答案。

`adbctbench` 运行耗时与 token 消耗因 provider/模型而异；多次运行反映诊断稳定性。

---

## 结果概览（归档）

历史实验结果本地归档，仓库内见实验结果摘录（`docs/` 或 `experiments/` 汇总表）：
强引导调试期约一半跑通（F1=1.0）；公平版后 ADAPT 多次把根因判为
`global VRRP hot standby redundancy protocol not enabled`（≠ 标准答案），
体现其多 agent 诊断与二选一分类的随机性——这正是与 anthill 对比的价值点。

完整 27 条评分记录与 17 份 payload 见本地 `archived/`。
