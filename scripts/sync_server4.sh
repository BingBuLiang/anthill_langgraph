#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ $# -gt 1 || ( $# -eq 1 && $1 != --dry-run ) ]]; then
    echo "Usage: bash scripts/sync_server4.sh [--dry-run]" >&2
    exit 2
fi

destination=server4:/home/hkq/anthill_langgraph/
options=(
    -av -e ssh "$@"
    --exclude='__pycache__/'
    --exclude='*.pyc'
    --exclude='node_modules/'
    --exclude='.env'
)

# 不加尾部斜杠，删除范围限定在目标端的三个同名目录内。
rsync "${options[@]}" --delete-delay scripts src native-bash "$destination"

rsync "${options[@]}" --relative \
    pyproject.toml README.md run.md uv.lock CTBench_question/requirements.txt .env.example \
    "$destination"
