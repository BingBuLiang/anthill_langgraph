#!/usr/bin/env bash
# Live Q81 only. Use an already prepared public revision view and a local Docker daemon.
set -eu
umask 077
cd "$(dirname "$0")/.."
base="${ANTHILL_BASE:-$PWD/../anthill_delivery_contract}"
export PYTHONPATH="$PWD/src:$PWD"
port="${CTBENCH_PORT:-18082}"
if [[ ${1:-} == --serve ]]; then
    exec .venv/bin/python -u scripts/run_ctbench_server.py \
        --source "$base/public_revision/server_clean_c.py" \
        --data-root "$base/public_revision/public/devices_outputs/RCA" \
        --host 127.0.0.1 --port "$port"
fi
[[ ${1:-} == 81 ]] || { echo "Use --serve or 81 (paid DeepSeek run)" >&2; exit 2; }
export DSH_BIN="${DSH_BIN:-$PWD/.workspace/bin/dsh}"
export CTBENCH_CASE_TIMEOUT_SECONDS="${QUESTION_TIMEOUT:-3600}"
[[ -x "$DSH_BIN" ]] || { echo "Set DSH_BIN to dsh 0.4.0-rc.2" >&2; exit 2; }
docker image inspect anthill-bash-worker >/dev/null
run="$PWD/.workspace/$(date +%Y%m%d-%H%M%S)-Q81"
.venv/bin/python -u scripts/run_ctbench.py "$base/.anthill/public_run/q81.json" \
    --question 81 --server "http://127.0.0.1:$port" --dotenv "$base/.env" \
    --runtime dsh --archive-sdk --run-dir "$run" || status=$?
if [[ -f "$run/dsh.jsonl" ]]; then
    .venv/bin/python scripts/dsh_trace.py "$run"
    echo "SDK trace: $run/index.html"
fi
exit "${status:-0}"
