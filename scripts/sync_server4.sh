#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ $# -gt 1 || ( $# -eq 1 && $1 != --dry-run ) ]]; then
    echo "Usage: bash scripts/sync_server4.sh [--dry-run]" >&2
    exit 2
fi

rsync -av --relative -e ssh "$@" \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    --exclude='node_modules/' \
    --exclude='.env' \
    scripts src native-bash pyproject.toml README.md run.md uv.lock \
    CTBench_question/requirements.txt .env.example \
    server4:/home/hkq/anthill_langgraph/
