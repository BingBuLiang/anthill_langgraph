#!/usr/bin/env bash
# 在项目根目录执行：bash scripts/setup_env.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if ! command -v uv >/dev/null 2>&1; then
    export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
    echo '未找到 uv，正在从 Astral 安装到当前用户目录…'
    curl -fsSL https://astral.sh/uv/install.sh | UV_NO_MODIFY_PATH=1 sh
fi

# 固定使用本项目的环境，不清除额外安装的包。
export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
uv sync --locked --inexact --python 3.13 --extra agents
uv pip install --python .venv/bin/python -r CTBench_question/requirements.txt
.venv/bin/python -c 'import anthill, aiosqlite, dotenv, flask, httpx, openai, pydantic, re2'

# Mac 的 --serve 入口使用独立的回显服务环境。
if [[ -f scripts/run_public_revision_mac.sh ]]; then
    server=.anthill/ctbench-local/server-venv
    if [[ ! -x "$server/bin/python" ]]; then
        uv venv --python .venv/bin/python "$server"
    fi
    uv pip install --python "$server/bin/python" -r CTBench_question/requirements.txt
    "$server/bin/python" -c 'import flask'
fi

echo 'Anthill + CTBench 环境已就绪。可直接使用 .venv/bin/python，无需激活。'
if [[ ! -f .env ]]; then
    echo '未找到 .env，请参考 .env.example 配置模型服务后再运行诊断。'
fi
