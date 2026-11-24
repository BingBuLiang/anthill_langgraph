# CTBench 第 1 题环境与运行说明

Agent 启动命令支持 `--repair-threshold 50 --repair-allow-conditional-drafts`：以 50/100 为修复入口阈值，并允许带假设和待验证条件的具体候选进入 Repair Review。条件式候选默认关闭，可用 `--no-repair-allow-conditional-drafts` 显式关闭。静态回放不验证修复效果，开关也不执行修改。详见 [修复协议](../docs/REPAIR.md#条件式候选开关)。

本目录提供第 1 题的静态回显环境，克隆 `update_by_yxy` 分支即可使用，无需另外下载设备回显，也不需要 Docker、Containerlab 或真实网络设备。服务器根据 API 请求返回已有文本，不执行真实设备命令。

## 文件与入口

| 路径 | 用途 |
| --- | --- |
| `1/<设备名>/*.txt` | 47 台设备、910 份 UTF-8 回显，共 2,087,069 字节；保留原始内容和换行 |
| `q1_full_question_information.json` | 完整题目及评测标注，包括标准答案和黄金路径 |
| `server_clean_c.py` | 原始 Flask 回显服务器，保持原代码 |
| `requirements.txt` | 模拟服务器依赖，与 Agent 依赖分开安装 |
| `../scripts/run_ctbench_server.py` | 推荐服务器入口，绑定本目录并默认监听 `127.0.0.1:8030` |
| `../scripts/run_ctbench.py` | API 冒烟及完整 Diagnosis → Verifier → Judge 入口 |

以下命令均在**仓库根目录**执行。服务器预加载的是整个 `CTBench_question` 根目录，因此 `--data-root` 不要填写为 `CTBench_question/1`。

## 安装与启动

完整 Agent 使用项目的 Python 环境（当前 `.python-version` / `pyproject.toml` 指定 Python 3.15）及 `uv.lock`：

```powershell
uv sync --locked
uv pip install -r CTBench_question/requirements.txt
# 可选：使轨迹 SVG 同时导出 PNG；未安装时仍可使用 SVG。
uv pip install resvg-py==0.5.0
uv run --no-sync python scripts/run_ctbench_server.py --data-root CTBench_question --port 8030
```

保持该终端运行，按 `Ctrl+C` 停止。应看到 `Loaded 910 captures; questions=['1']`。原模拟器在导入时可能先打印 `Preloaded 0`，这是它尝试读取默认的 `./devices_outputs`；包装器随后加载本目录，以上述 `Loaded 910` 为准。不要直接运行原模拟器来加载本题。

如果只需要模拟服务器，可使用已有 Python 独立安装，无需安装 Agent SDK 或配置模型密钥。此路径已在 Python 3.13 上验证：

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r CTBench_question/requirements.txt
.venv/Scripts/python.exe scripts/run_ctbench_server.py --data-root CTBench_question --port 8030
```

Linux/macOS 将 `.venv/Scripts/python.exe` 替换为 `.venv/bin/python`。仅安装 Flask 的环境不具备完整 Agent 依赖；完整运行使用上面的项目安装方式。

## 检查 API（不调用模型）

在另一个 PowerShell 终端运行：

```powershell
Invoke-RestMethod http://127.0.0.1:8030/ip/health
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8030/ip/api/agent/get_devices_list -ContentType 'application/json' -Body '{"question_id":1}'
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8030/ip/api/agent/execute -ContentType 'application/json' -Body '{"question_number":1,"device_name":"Core_SW_01","command":"display ip interface brief"}'
```

健康检查应返回 `status=ok`，设备列表应返回 `device_count=47`，示例命令应返回 `status=success`。设备列表使用 `question_id`，命令执行使用 `question_number`。服务仅有第 1 题；缺少对应回显的命令可能返回 HTTP 422，这不代表真实设备上的资源不存在。

安装完整项目后，还可验证 Agent 的 API 适配层、回显归档和有界检索，同样无需模型密钥：

```powershell
uv run --no-sync python scripts/run_ctbench.py --server http://127.0.0.1:8030 --probe Core_SW_01 "display current-configuration" --search Vlanif120
```

成功时输出请求 `status=SUCCESS`、文件描述符和搜索匹配片段，退出码为 0。运行目录会打印为 `ctbench_run_dir=...`。

## 运行完整多智能体诊断

当前流程为 Diagnosis → Verifier → Judge → 阈值门控 → 固定故障任务、自主取证修复参数 → 修复候选及独立义务复核。使用 `--repair-threshold 80` 设置进入修复的根因支持度阈值（严格大于，默认 80/100），或 `--skip-repair` 跳过。`--repair-queries 8` 控制新增查询，`--repair-turns 24` 控制起草轮数。修复角色不重新诊断；缺少目标地址等参数时先经 API 查询和检索归档，取证后仍不足才记录缺口。修复报告写入 `repair_report.json`，静态环境不执行配置变更。协议见 [修复智能体](../docs/REPAIR.md)。

将仓库根目录 `.env.example` 复制为 `.env`（已有文件则直接编辑），填入本机模型 API 配置。CTBench 通过 HTTP 连接上述服务器，不使用示例中的 Containerlab/Docker 设置。密钥只保存在本机 `.env`，不提交到 Git。

```powershell
uv run --env-file .env --no-sync python scripts/run_ctbench.py CTBench_question/q1_full_question_information.json --server http://127.0.0.1:8030 --max-queries 30
```

完整运行会调用模型。可用 `--scoping-model`、`--model`、`--verifier-model`、`--judge-model` 指定对应角色的模型；默认值及服务端点示例见根目录 `.env.example`。最终答案与分数依赖本次模型判断，不保证与历史运行一致。

题目文件中的答案和黄金路径只供独立评测。`CTBenchCase` 仅把题号、场景 ID 和公开题干投影给 Agent；不会将这些评测标注放入模型上下文。

每次运行默认创建 `.anthill/ctbench/<run_id>/`，包括：

- `candidate_answer.txt`：Diagnosis 的候选答案；`final_answer.txt`：Verifier 支持的正式答案。
- `verification_report.json`、`confidence_report.json`：逐命题复核和 Judge 评分理由。
- `causal_graph.svg/.json/.mmd`：证据、中间结论、最终结论与置信度。
- `multi_agent_trace.svg/.png`：子任务逻辑关联图；`multi_agent_trace_events.svg/.png`：事件传递图；`multi_agent_trace_sequence.svg/.png`：步骤顺序图。
- `outputs/`、SQLite 数据库及其他审计文件：本次查询和证据记录。

PNG 需要可选的 `resvg-py`。使用新的运行目录，不要把 `--run-dir` 指向已存在的目录。上述产物、日志、缓存和 `.env` 均不上传；只发布本题输入环境及启动说明。

## 集成测试与常见问题

安装项目和 Flask 后，在仓库根目录运行：

```powershell
uv run --no-sync python -m unittest discover -s tests -p test_ctbench.py -v
```

测试会自行启动临时端口的 HTTP 服务器，不需要手动运行 8030 服务，也不调用真实模型；SDK 集成部分使用预设模型响应。

- 端口占用：启动时改用 `--port 8031`，Agent 同时改用 `--server http://127.0.0.1:8031`。
- `No CTBench command captures loaded`：确认已下载 `1/`，且 `--data-root` 指向它的父目录。
- 找不到 Flask：在运行服务器所使用的同一个 Python 环境安装 `requirements.txt`。
- 模型鉴权或端点错误：检查本机 `.env` 和模型名称；先通过无模型 API 检查确认回显服务正常。

更多 API 约定、证据流程、智能体交互和历史运行记录见 [CTBench API 交互层](../docs/CTBENCH.md)。
