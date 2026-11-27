#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if [ ! -x ".venv/bin/python" ]; then
    echo "尚未安装，请先执行 ./deploy/linux/install.sh"
    exit 1
fi

ENV_FILE="${CHAOXI_ENV_FILE:-deploy/linux/chaoxi.env}"
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

.venv/bin/python manage.py platform_check --probe "$@"
if [ -n "${CHAOXI_ANALYSIS_SOCKET:-}" ] && [ ! -S "$CHAOXI_ANALYSIS_SOCKET" ]; then
    echo "提示: 分析 socket 尚未创建：$CHAOXI_ANALYSIS_SOCKET" >&2
fi
