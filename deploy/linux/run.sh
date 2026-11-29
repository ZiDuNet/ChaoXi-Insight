#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if [ ! -x ".venv/bin/python" ]; then
    echo "尚未安装，请先执行 ./deploy/linux/install.sh"
    exit 1
fi

exec ./deploy/ubuntu/run.sh "$@"
