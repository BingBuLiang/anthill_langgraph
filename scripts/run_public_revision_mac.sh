#!/usr/bin/env bash
# macOS 自带 Bash 3.2 可用。公开题服务独立运行，跨批次复用。
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/run_public_revision.sh"

port="${CTBENCH_PORT:-8031}"
case "${1:-}" in
  --serve)
    cd "$ROOT" || exit 1
    umask 077
    public="$("$PY" -c 'from scripts.run_public_revision import PUBLIC; print(PUBLIC)')" || exit 1
    exec "$PY" -u scripts/run_ctbench_server.py \
      --source "$public/../server_clean_c.py" \
      --data-root "$public/devices_outputs/RCA" \
      --host 127.0.0.1 --port "$port"
    ;;
  -h|--help)
    cat <<'HELP'
终端一启动公开题服务，首次加载全部回显可能需要几分钟，保持运行即可。
  bash scripts/run_public_revision_mac.sh --serve

终端二运行 DSH + Workspace 诊断（付费），每题和每个批次都复用该服务。
  bash scripts/run_public_revision_mac.sh 37
  QUESTION_TIMEOUT=3600 bash scripts/run_public_revision_mac.sh random=10

题号支持单题（默认 1）、1-10、1,3,5-7、all、random、random=N。
默认每题超时 900 秒，设为 0 取消限制。SESSION_DIR 可指定会话目录，DSH 自动保存 SDK 记录。
两端可用 CTBENCH_PORT 更改默认端口 8031，诊断端也可用 SERVER 指定完整地址。
请勿使用 CTBench_question 服务，原始题号和公开题号不同。
HELP
    exit 0
    ;;
esac

SERVER="${SERVER:-http://127.0.0.1:$port}"
main "${1:-1}" external
