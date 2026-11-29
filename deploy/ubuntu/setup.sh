#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if ! command -v python3 >/dev/null 2>&1; then
    echo "缺少 python3，请先安装 Python 3。"
    exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "未检测到 ffmpeg，正在安装 Ubuntu 运行依赖..."
    sudo apt-get update
    sudo apt-get install -y \
        python3-venv python3-pip ffmpeg libgl1 libglib2.0-0 \
        libsm6 libxext6 libxrender1 fonts-wqy-zenhei
fi

case "$(uname -m)" in
    x86_64|amd64)
        ZLM_DIR="zlm/bin.x86.gcc9.4"
        ;;
    aarch64|arm64)
        ZLM_DIR="zlm/bin.arm.gcc9.4"
        ;;
    *)
        echo "当前 CPU 架构 $(uname -m) 没有对应的 ZLM 程序。"
        exit 1
        ;;
esac

CONFIG_PATH="${CHAOXI_CONFIG_PATH:-config.json}"
python3 - "$ZLM_DIR" "$CONFIG_PATH" <<'PY'
import json
import sys
from pathlib import Path

zlm_dir = sys.argv[1]
config_path = Path(sys.argv[2])
config = json.loads(config_path.read_text(encoding="utf-8"))
config["mediaStartPath"] = f"{zlm_dir}/chaoxi_insight_zlm"
config["mediaStartConfigPath"] = f"{zlm_dir}/config.ini"
config["fontPath"] = "static/fonts/tsimhei.ttf"
config["uploadDir"] = "static/upload"
config["storageDir"] = "static/storage"
config_path.write_text(
    json.dumps(config, ensure_ascii=False, indent=4) + "\n",
    encoding="utf-8",
)
PY

chmod +x "$ZLM_DIR/chaoxi_insight_zlm"

if ldd "$ZLM_DIR/chaoxi_insight_zlm" 2>/dev/null | grep -q "not found"; then
    echo
    echo "警告：ZLM 仍有缺失的系统动态库："
    ldd "$ZLM_DIR/chaoxi_insight_zlm" | grep "not found" || true
    echo "常见原因是 Ubuntu 版本与 ZLM 的 OpenSSL 依赖不匹配。"
fi

if [ ! -x ".venv/bin/python" ]; then
    python3 -m venv .venv
fi

# ------------------------------------------------------------------ 数据库引擎
# 安装时决定，之后由 deploy/ubuntu/db.env 固定下来（run.sh 与 systemd 都读它）。
# 中途切换引擎等同于换库：SQLite -> PostgreSQL 需要 tools/migrate_sqlite_to_pg.py，
# 反向或重装建议直接丢弃数据。
DB_ENGINE="${CHAOXI_DB_ENGINE:-}"
if [ -z "$DB_ENGINE" ]; then
    if [ -t 0 ]; then
        printf '选择数据库引擎 [1] SQLite（默认，单机开箱即用） [2] PostgreSQL（大并发推荐）: '
        read -r DB_CHOICE || DB_CHOICE=""
        case "${DB_CHOICE:-1}" in
            2|pg|postgres|postgresql) DB_ENGINE=postgresql ;;
            *) DB_ENGINE=sqlite ;;
        esac
    else
        DB_ENGINE=sqlite
    fi
fi
case "$DB_ENGINE" in
    postgres|postgresql|pg|psql) DB_ENGINE=postgresql ;;
    sqlite|sqlite3) DB_ENGINE=sqlite ;;
    *)
        echo "未知数据库引擎: $DB_ENGINE（支持 sqlite / postgresql）"
        exit 1
        ;;
esac

REQ_FILE="${CHAOXI_REQ_FILE:-requirements-linux.txt}"
if [ -z "${CHAOXI_REQ_FILE:-}" ]; then
    case "$(uname -m)" in
        aarch64|arm64)
            if [ -e /dev/rknpu ] || [ -e /dev/rknpu0 ] || [ -e /dev/mpp_service ]; then
                REQ_FILE="requirements-linux-arm64.txt"
            fi
            ;;
    esac
fi
if [ ! -f "$REQ_FILE" ]; then
    echo "依赖清单不存在: $REQ_FILE"
    exit 1
fi

.venv/bin/python -m pip install --upgrade pip setuptools wheel
.venv/bin/python -m pip install -r "$REQ_FILE"

if [ "$DB_ENGINE" = "postgresql" ]; then
    .venv/bin/python -m pip install -r requirements-pg.txt
fi

ENV_FILE="deploy/ubuntu/db.env"
DB_NAME="${CHAOXI_DB_NAME:-chaoxi_insight}"
DB_USER="${CHAOXI_DB_USER:-chaoxi}"
DB_PASSWORD="${CHAOXI_DB_PASSWORD:-}"
DB_HOST="${CHAOXI_DB_HOST:-127.0.0.1}"
DB_PORT="${CHAOXI_DB_PORT:-5432}"

umask 077
{
    echo "# 由 deploy/ubuntu/setup.sh 生成；systemd 与 run.sh 共同读取"
    echo "# 切换引擎视为换库，请先备份/迁移：tools/migrate_sqlite_to_pg.py"
    echo "CHAOXI_DB_ENGINE=$DB_ENGINE"
    if [ "$DB_ENGINE" = "postgresql" ]; then
        echo "CHAOXI_DB_NAME=$DB_NAME"
        echo "CHAOXI_DB_USER=$DB_USER"
        echo "CHAOXI_DB_PASSWORD=$DB_PASSWORD"
        echo "CHAOXI_DB_HOST=$DB_HOST"
        echo "CHAOXI_DB_PORT=$DB_PORT"
        echo "CHAOXI_DB_CONN_MAX_AGE=${CHAOXI_DB_CONN_MAX_AGE:-60}"
    fi
} > "$ENV_FILE"
umask 022

load_db_env() {
    local file="$1" key value
    [ -f "$file" ] || return 0
    while IFS='=' read -r key value; do
        case "$key" in
            ''|\#*) continue ;;
            CHAOXI_DB_*) export "$key=$value" ;;
        esac
    done < "$file"
}
load_db_env "$ENV_FILE"

if [ "$DB_ENGINE" = "sqlite" ] && [ -f "chaoxi_insight.sqlite3" ]; then
    BACKUP="chaoxi_insight.sqlite3.before-migrate"
    cp -f chaoxi_insight.sqlite3 "$BACKUP"
    echo "数据库已备份到 $BACKUP"
fi

# db_bootstrap 幂等：等待 PostgreSQL、库不存在时自动创建、迁移、写入默认数据。
.venv/bin/python manage.py db_bootstrap --wait "${CHAOXI_DB_WAIT:-60}"
.venv/bin/python manage.py platform_check --fix-config
.venv/bin/python manage.py check

echo
echo "Ubuntu 开发环境已准备完成。"
if [ "$DB_ENGINE" = "postgresql" ]; then
    echo "数据库：PostgreSQL ${DB_USER}@${DB_HOST}:${DB_PORT}/${DB_NAME}"
else
    echo "数据库：SQLite（默认路径 chaoxi_insight.sqlite3）"
fi
echo "启动命令：./deploy/ubuntu/run.sh"
