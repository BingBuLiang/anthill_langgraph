#!/usr/bin/env bash
# 启动 Docker 后，在项目根目录执行：bash scripts/setup_env.sh && source .workspace/activate
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if ! command -v docker >/dev/null 2>&1 || [[ "$(docker info --format '{{.OSType}}')" != linux ]]; then
    echo '需要正在运行的 Linux Docker 引擎。请启动 Docker Desktop、Colima 或 Docker Engine 后重试。' >&2
    exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
    export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
    echo '未找到 uv，正在从 Astral 安装到当前用户目录…'
    curl -fsSL https://astral.sh/uv/install.sh | UV_NO_MODIFY_PATH=1 sh
fi

# 固定使用本项目的环境，不清除额外安装的包。
export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
uv sync --locked --inexact --python 3.13 --extra agents --extra dev
python_bin="$UV_PROJECT_ENVIRONMENT/bin/python"

# 仿真服务、YAML 渲染、回放浏览器测试和配置契约测试。
uv pip install --python "$python_bin" -r CTBench_question/requirements.txt \
    'PyYAML>=6,<7' 'playwright>=1,<2' 'jsonschema>=4,<5'

# 与 native-bash/README.md 一致，使用 DSH_BIN，跳过 SDK 绑定的另一版 runtime-bin。
uv pip install --python "$python_bin" --no-deps 'deepseek-harness-sdk==0.3.0rc2'
"$python_bin" - <<'PY'
import anthill, aiosqlite, dotenv, flask, httpx, openai, pydantic, re2, tiktoken
import networkx, ntc_templates, textfsm, yaml
import jsonschema, playwright.sync_api, pytest, pytest_asyncio
from deepseek_harness import DeepSeekHarness
PY

# 与 run_ctbench.py 一样，环境变量优先于项目 .env。
tokenizer_dir=$("$python_bin" - <<'PYTHON'
from pathlib import Path
from anthill.entrypoints.pipeline import load_pipeline_config

print(load_pipeline_config(Path(".env")).get("ANTHILL_TOKENIZER_DIR") or "")
PYTHON
)
if [[ -n "$tokenizer_dir" ]]; then
    uv pip install --python "$python_bin" transformers
    "$python_bin" -c 'from transformers import AutoTokenizer'
fi

# Mac 的 --serve 入口使用独立的回显服务环境。
if [[ -f scripts/run_public_revision_mac.sh ]]; then
    server=.anthill/ctbench-local/server-venv
    if [[ ! -x "$server/bin/python" ]]; then
        uv venv --python .venv/bin/python "$server"
    fi
    uv pip install --python "$server/bin/python" -r CTBench_question/requirements.txt
    "$server/bin/python" -c 'import flask'
fi

# Host 的 DSH CLI 与容器中的 Bash 插件分别安装。避免修改全局 Node 和 npm。
node_version=24.22.3
dsh_version=0.4.0-rc.2
mkdir -p .workspace/{bin,dsh,setup-cache}
export PATH="$PWD/.workspace/node-$node_version/bin:$PATH"
if ! command -v npm >/dev/null || ! command -v node >/dev/null || ! node -e '
    const [major, minor, patch] = process.versions.node.split(".").map(Number)
    const supported = major === 24 && (minor > 22 || minor === 22 && patch >= 3) ||
                      major > 26 || major === 26 && (minor > 13 || minor === 13 && patch >= 1)
    process.exit(supported ? 0 : 1)
'; then
    # Node 官方 v24.22.3 SHASUMS256.txt。
    case "$(uname -s)-$(uname -m)" in
        Darwin-arm64) platform=darwin-arm64; digest=ff6e17d4874b76d272212b908cc020d6e815fba5a6c7eaaa06add725840307fd ;;
        Darwin-x86_64) platform=darwin-x64; digest=977614af0504c81045e7fd85596dbca0e5f951b96681516dadafedcca8c447f7 ;;
        Linux-aarch64|Linux-arm64) platform=linux-arm64; digest=261af2af250dfd7e9f25cf151d1b2713a0adf8f10a9ad116c4947f68627affe8 ;;
        Linux-x86_64) platform=linux-x64; digest=061ec3e3062115705b56b51fa9cc330ab50d34b6969387d4e4b1a50c6809acc2 ;;
        *) echo '请先安装 Node 24.22.3 和 npm。' >&2; exit 1 ;;
    esac
    archive="node-v$node_version-$platform.tar.gz"
    cache=".workspace/setup-cache/$archive"
    if [[ ! -f "$cache" ]]; then
        curl -fSL --retry 3 "https://nodejs.org/dist/v$node_version/$archive" -o "$cache.part"
        mv "$cache.part" "$cache"
    fi
    "$python_bin" - "$cache" "$digest" <<'PY'
import hashlib, sys
with open(sys.argv[1], "rb") as archive:
    if hashlib.file_digest(archive, "sha256").hexdigest() != sys.argv[2]:
        sys.exit(f"Node 安装包校验失败，请检查并移除 {sys.argv[1]} 后重试。")
PY
    mkdir -p ".workspace/node-$node_version"
    tar -xzf "$cache" --strip-components=1 -C ".workspace/node-$node_version"
    hash -r
fi

npm install --prefix "$PWD/.workspace/dsh" --save-exact --ignore-scripts \
    --prefer-offline --no-audit --no-fund "@deepseek-ai/dsh@$dsh_version"
cli="$PWD/.workspace/dsh/node_modules/.bin/dsh"
if [[ ! -e .workspace/bin/dsh ]]; then
    ln -sf ../dsh/node_modules/.bin/dsh .workspace/bin/dsh
fi
if [[ "$("$cli" --version)" != "$dsh_version" ]]; then
    echo "DSH 版本不匹配，预期 $dsh_version。" >&2
    exit 1
fi
"$python_bin" - "$cli" <<'PY'
import sys
from anthill.infrastructure.agent_backends.harness import HarnessBackend

HarnessBackend(sys.argv[1], None)
PY

# 仅发送 Dockerfile 实际复制的文件，不发送实验配置和宿主机 node_modules。
builder=(docker build)
if [[ "$(docker context show)" == colima ]] && command -v colima >/dev/null; then
    # Colima 的构建代理在 VM 内可用，仅构建阶段使用 VM 网络。
    builder=(colima ssh -- docker build --network host --build-arg HTTPS_PROXY
             --build-arg HTTP_PROXY --build-arg https_proxy --build-arg http_proxy)
fi
(
    cd native-bash
    COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile package.json package-lock.json \
        worker.mjs access.py render.ts LICENSE.dsh
) | "${builder[@]}" -t anthill-bash-worker:setup-check -
printf '%s\n' '{"id":"check","command":"printf ok","timeout_ms":3000}' |
    docker run --rm -i --network none --read-only --tmpfs /tmp --cap-drop ALL \
        --security-opt no-new-privileges anthill-bash-worker:setup-check |
    "$python_bin" -c '
import json, sys
ready, result = map(json.loads, sys.stdin)
if not ready.get("ready") or result.get("exit_code") != 0 or result.get("output") != "ok" or result.get("accessed") != []:
    sys.exit("Bash Worker 或文件监听自检失败。")
'
docker tag anthill-bash-worker:setup-check anthill-bash-worker:latest

printf 'source %q\nexport DSH_BIN=%q\nexport PATH="$VIRTUAL_ENV/bin:${DSH_BIN%%/*}":%q:"$PATH"\n' \
    "$PWD/.venv/bin/activate" "$cli" "$(dirname "$(command -v node)")" > .workspace/activate
echo "Python、Node $(node --version)、DSH $dsh_version 和 anthill-bash-worker 已就绪。"
echo '在当前终端执行 source .workspace/activate 加载虚拟环境、Node 和 DSH_BIN。'
echo 'Trace Replay 浏览器测试使用本机 Google Chrome。'
if [[ ! -f .env ]]; then
    echo '未找到 .env，请参考 .env.example 配置模型服务后再运行诊断。'
fi
