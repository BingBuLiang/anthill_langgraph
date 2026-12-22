# ADAPT 的 CTBench 运行依赖

ADAPT 官方 `requirements.txt` 锁定的是旧的 `pydantic-ai 0.2.11`，与本项目实测搭配会产生
硬性不兼容（`LogfireSpan` 不匹配）。运行 `run_ctbench_q1.py` 前，请将关键依赖升级到以下
版本（在项目虚拟环境中执行）：

```bash
pip install "pydantic-ai==2.77.0" "pydantic-ai-slim==2.77.0" \
            "langgraph==1.2.25" "logfire==6.1.0" "openai==3.62.0"
```

实测可用版本（2026-12-03，Python 3.13）：

| 包 | 版本 |
| --- | --- |
| pydantic-ai / pydantic-ai-slim | 2.77.0 |
| langgraph | 1.2.25 |
| logfire / logfire-sdk | 6.1.0 |
| openai | 3.62.0 |
| pydantic | 2.14.4 |
| netmiko | 4.5.0 |
| python-dotenv | 1.2.4 |
| streamlit | 1.45.1（UI 用，`run_ctbench_q1.py` 不需要） |

其余包可按官方 `requirements.txt` 安装。若只想跑 `run_ctbench_q1.py`（命令行评测），
`streamlit`、`boto3`、`fastavro` 等非必需。
