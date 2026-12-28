#!/usr/bin/env bash
# macOS 自带 Bash 3.2 可用。公开题服务独立运行，跨批次复用。
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/run_public_revision.sh"

case "${1:-}" in
  --serve)
    cd "$ROOT" || exit 1
    exec .anthill/ctbench-local/server-venv/bin/python -u scripts/run_ctbench_server.py \
      --source public_revision/server_clean_c.py \
      --data-root public_revision/public/devices_outputs/RCA \
      --host 127.0.0.1 --port 8031
    ;;
  -h|--help)
    cat <<'HELP'
终端一启动公开题服务，首次加载全部回显可能需要几分钟，保持运行即可。
  bash scripts/run_public_revision_mac.sh --serve

终端二运行诊断，每题和每个批次都复用该服务。
  bash scripts/run_public_revision_mac.sh 37
  QUESTION_TIMEOUT=3600 bash scripts/run_public_revision_mac.sh random=10

题号支持单题（默认 1）、1-10、1,3,5-7、all、random、random=N。
默认每题超时 900 秒，设为 0 取消限制。SESSION_DIR 和 CTBENCH_ARCHIVE_SDK 同原脚本。
SERVER 默认 http://127.0.0.1:8031，可指定其他已启动的公开题服务。
请勿使用 CTBench_question 服务，原始题号和公开题号不同。
HELP
    exit 0
    ;;
esac

SERVER="${SERVER:-http://127.0.0.1:8031}"
main "${1:-1}" external
