#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ $# -gt 1 || ( $# -eq 1 && $1 != --dry-run ) ]]; then
    echo "Usage: bash scripts/sync_server4.sh [--dry-run]" >&2
    exit 2
fi

rsync -av -e ssh "$@" \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    scripts src server4:/home/hkq/anthill_langgraph/
