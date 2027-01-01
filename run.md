# 公开 RCA 诊断（DSH + Workspace）

在项目根目录运行。首次安装请先启动 Docker，按 [README](README.md) 准备环境并执行 `bash scripts/setup_env.sh`。两个 Bash 入口会自动加载 `.workspace/activate`，直接运行 Python 时请先手动加载。

- 公开数据需单独准备。脚本优先使用本项目的 `public_revision/`，缺失时使用 `../anthill_delivery_contract/public_revision/`。也可在两个终端设置相同的 `ANTHILL_BASE`，指向包含 `public_revision/` 的目录。
- 配置优先使用项目根目录的 `.env`，没有时读取数据所在项目的 `.env`。可用 `ANTHILL_DOTENV` 或 Python 的 `--dotenv` 指定文件。已导出的环境变量优先。
- **真实诊断会调用付费 DeepSeek 模型。** 请配置 `OPENAI_API_KEY`、`OPENAI_BASE_URL=https://api.deepseek.com`，保持 `ANTHILL_DIAGNOSE=true`。当前流程只诊断，不执行配置修复。
- 两个入口都按 **公开题号** 运行。当前索引中，公开 37 对应原始 48，原始 37 对应公开 30。请勿混用 `CTBench_question` 和公开题服务。

## 离线检查（不调用模型）

以下两条命令分别检查题号映射和设备回显。第二条临时启动单题服务，结束后自动停止。

```bash
source .workspace/activate
python scripts/run_public_revision.py --question 37 --prepare-only
python scripts/run_public_revision.py --question 1 --serve --server http://127.0.0.1:19834 \
  --probe AGG_SW_01 "display interface brief"
```

## macOS

终端一启动公开题服务。首次加载全部回显可能需要几分钟，保持终端运行即可。

```bash
bash scripts/run_public_revision_mac.sh --serve
```

终端二先检查服务，看到 `{"status":"ok"}` 后再选一条诊断命令运行。

```bash
curl -fsS http://127.0.0.1:8031/ip/health
```

```bash
# 单题
bash scripts/run_public_revision_mac.sh 37

# 连续运行
bash scripts/run_public_revision_mac.sh 1-10

# 混合题号和范围
bash scripts/run_public_revision_mac.sh 1,3,5-7

# 随机抽取 10 题，每题外层超时 1 小时
QUESTION_TIMEOUT=3600 bash scripts/run_public_revision_mac.sh random=10
```

若默认端口 8031 被占用，在**两个终端**都先执行 `export CTBENCH_PORT=19836`，再运行相同命令，健康检查地址也改用 19836。诊断端如已设置 `SERVER`，会优先连接该完整地址。单题结束或超时后共享服务继续运行，全部完成后可在终端一按 Ctrl+C 停止。

## Linux / WSL

每题自动启停独立的回放服务，默认使用 8030，需确保端口空闲。

```bash
bash scripts/run_public_revision.sh 37
QUESTION_TIMEOUT=$((60*60)) bash scripts/run_public_revision.sh random=10
# 8030 已有其他服务时指定空闲端口
SERVER=http://127.0.0.1:19835 bash scripts/run_public_revision.sh 1-10
```

## 批量规则和结果

两个脚本都支持留空（第 1 题）、单题、范围、逗号组合、`all`、`random` 和 `random=N`。组合按首次出现顺序去重。`random` 默认抽取 20 题，单根因和多根因各半，奇数时多根因多一题。批量任务逐题执行，每题均可能产生费用。

- `QUESTION_TIMEOUT` 控制每题整个进程，默认 900 秒，0 仅关闭外层超时。macOS 无需安装 GNU timeout。内部诊断仍遵守 `CTBENCH_CASE_TIMEOUT_SECONDS` 和调用预算等配置，调大外层超时不会自动放宽这些限制。
- 默认会话目录为 `.anthill_runs/session-YYYYMMDD-HHMMSS/`。可用 `SESSION_DIR` 指定已有目录追加 `results.csv` 和 `session.log`，不会自动跳过已跑题号。
- 每题有独立日志和运行目录。正常结束后查看结果 JSON、`state.sqlite3`、`multi_agent_trace.json` 和 `trace_replay.html`（默认启用，可用 `ANTHILL_TRACE_REPLAY_ENABLED` 控制）。超时后会尝试恢复已提交结果，可能没有完整回放。
- DSH 在每题目录中使用 `workspace/` 和 `sessions/`，并写入 `dsh.jsonl` 与 `sdk/`。`CTBENCH_ARCHIVE_SDK=0` 无法关闭 DSH 自身的记录。运行目录可能含敏感配置和模型输入输出，请妥善保管。

### 常用批次

```bash
QUESTION_TIMEOUT=3600 bash scripts/run_public_revision_mac.sh 81,80,31,17,56,79,98,45,83,95
QUESTION_TIMEOUT=3600 bash scripts/run_public_revision_mac.sh 81,80,56,45,95
```

## 其他命令

原始 CTBench 数据服务单独启动，诊断步骤见 [README](README.md)。

```bash
.venv/bin/python scripts/run_ctbench_server.py \
  --data-root CTBench_question --host 127.0.0.1 --port 8030
```

源码打包

```bash
tar -czf ../anthill_source_audit_1213.1049.tar.gz \
  --exclude='__pycache__' \
  --exclude='.DS_Store' \
  --exclude='*.pyc' \
  src/anthill/
```
