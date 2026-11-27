#!/usr/bin/env bash
set -euo pipefail

# Fail fast when a production role is missing its control-plane endpoint.
MODE="${1:-web}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if [ "$MODE" = "analysis" ]; then
    : "${CHAOXI_ANALYSIS_SOCKET:?analysis 模式必须设置 CHAOXI_ANALYSIS_SOCKET}"
    if [ -e "$CHAOXI_ANALYSIS_SOCKET" ] && [ ! -S "$CHAOXI_ANALYSIS_SOCKET" ]; then
        echo "CHAOXI_ANALYSIS_SOCKET 已存在但不是 socket: $CHAOXI_ANALYSIS_SOCKET"
        exit 1
    fi
    DIR="$(dirname "$CHAOXI_ANALYSIS_SOCKET")"
    install -d -m 700 "$DIR"
    PERM="$(stat -c '%a' "$DIR")"
    if [ "$PERM" != "700" ]; then
        echo "分析 socket 目录权限必须是 700，当前为 $PERM: $DIR"
        exit 1
    fi
    exit 0
fi

: "${CHAOXI_ANALYSIS_SOCKET:?web 模式必须设置 CHAOXI_ANALYSIS_SOCKET}"
if [ ! -S "$CHAOXI_ANALYSIS_SOCKET" ]; then
    echo "警告：分析 socket 尚未就绪；Web 将启动但分析功能不可用。"
fi
exit 0
