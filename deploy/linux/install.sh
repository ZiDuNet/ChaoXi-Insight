#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

say() { printf '[install] %s\n' "$*"; }
warn() { printf '[install] 警告: %s\n' "$*" >&2; }
fail() { printf '[install] 错误: %s\n' "$*" >&2; exit 1; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --amd-runtime)
            export CHAOXI_INSTALL_AMD_RUNTIME=1
            ;;
        -h|--help)
            cat <<'EOF'
用法: ./deploy/linux/install.sh [--amd-runtime]

环境变量:
  CHAOXI_DB_ENGINE=sqlite|postgresql
  CHAOXI_DB_NAME / CHAOXI_DB_USER / CHAOXI_DB_PASSWORD
  CHAOXI_DB_HOST / CHAOXI_DB_PORT
  CHAOXI_REQ_FILE              覆盖依赖清单
  CHAOXI_INSTALL_AMD_RUNTIME=1 安装 ROCm PyTorch + VitisAI NPU 运行时
  PYTHON_BIN=python3.11        指定解释器（RKNN 要求 Python 3.11）
EOF
            exit 0
            ;;
        *)
            fail "未知参数: $1（使用 --help 查看用法）"
            ;;
    esac
    shift
done

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        SUDO="sudo"
    else
        warn "当前用户不是 root，且没有 sudo；将跳过系统软件包安装"
    fi
fi

as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    elif [ -n "$SUDO" ]; then
        $SUDO "$@"
    else
        return 1
    fi
}

install_packages() {
    local packages=("$@")
    [ "${#packages[@]}" -gt 0 ] || return 0
    if command -v apt-get >/dev/null 2>&1; then
        as_root apt-get update
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}"
    elif command -v dnf >/dev/null 2>&1; then
        as_root dnf install -y "${packages[@]}"
    elif command -v yum >/dev/null 2>&1; then
        as_root yum install -y "${packages[@]}"
    elif command -v zypper >/dev/null 2>&1; then
        as_root zypper --non-interactive install "${packages[@]}"
    else
        warn "未识别的包管理器；请手工安装 Python 3.10+、ffmpeg、OpenCV 运行库和字体"
    fi
}

if command -v apt-get >/dev/null 2>&1; then
    install_packages python3 python3-venv python3-pip ffmpeg \
        libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 libgomp1 \
        fonts-wqy-zenhei ca-certificates curl
elif command -v dnf >/dev/null 2>&1; then
    install_packages python3 python3-pip python3-virtualenv ffmpeg \
        mesa-libGL glib2 libSM libXext libXrender libgomp \
        google-noto-sans-cjk-ttc-fonts ca-certificates curl
elif command -v yum >/dev/null 2>&1; then
    install_packages python3 python3-pip python3-virtualenv ffmpeg \
        mesa-libGL glib2 libSM libXext libXrender libgomp \
        wqy-zenhei-fonts ca-certificates curl
elif command -v zypper >/dev/null 2>&1; then
    install_packages python3 python3-pip python3-virtualenv ffmpeg \
        libGL1 libglib-2_0-0 libSM6 libXext6 libXrender1 libgomp1 \
        noto-sans-sc-fonts ca-certificates curl
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || fail "缺少 python3"
"$PYTHON_BIN" - <<'PY' || exit 1
import sys
if sys.version_info < (3, 10):
    raise SystemExit("需要 Python 3.10 或更高版本，当前为 %s" % sys.version.split()[0])
PY

ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|amd64)
        ZLM_DIR="zlm/bin.x86.gcc9.4"
        ;;
    aarch64|arm64)
        ZLM_DIR="zlm/bin.arm.gcc9.4"
        ;;
    *)
        fail "不支持的 CPU 架构: $ARCH"
        ;;
esac

ACCEL="cpu"
if [ -e /dev/rknpu ] || [ -e /dev/rknpu0 ] || [ -e /dev/mpp_service ]; then
    ACCEL="rockchip"
elif command -v nvidia-smi >/dev/null 2>&1; then
    ACCEL="nvidia"
elif [ -e /dev/kfd ] || command -v rocm-smi >/dev/null 2>&1; then
    ACCEL="amd"
fi
say "架构=$ARCH 加速器=$ACCEL ZLM=$ZLM_DIR"
if [ "$ACCEL" = "rockchip" ]; then
    PY_VER="$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
    if [ "$PY_VER" != "3.11" ]; then
        fail "RKNN 2.3.2 运行时 wheel 要求 aarch64 + Python 3.11，当前为 $PY_VER"
    fi
fi

REQ_FILE="${CHAOXI_REQ_FILE:-}"
if [ -z "$REQ_FILE" ]; then
    case "$ACCEL" in
        rockchip) REQ_FILE="requirements-linux-arm64.txt" ;;
        nvidia) REQ_FILE="requirements-linux.txt" ;;
        amd) REQ_FILE="requirements-linux.txt" ;;
        *) REQ_FILE="requirements-cpu.txt" ;;
    esac
fi
[ -f "$REQ_FILE" ] || fail "依赖清单不存在: $REQ_FILE"

DB_ENGINE="${CHAOXI_DB_ENGINE:-}"
if [ -z "$DB_ENGINE" ]; then
    if [ -t 0 ]; then
        printf '选择数据库引擎 [1] SQLite（默认） [2] PostgreSQL（大并发推荐）: '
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
    *) fail "未知数据库引擎: $DB_ENGINE（支持 sqlite / postgresql）" ;;
esac
if [ -n "${CHAOXI_DB_URL:-}" ]; then
    case "$CHAOXI_DB_URL" in
        postgres://*|postgresql://*|psql://*|pg://*) DB_ENGINE=postgresql ;;
    esac
fi

if [ ! -x ".venv/bin/python" ]; then
    say "创建 Python 虚拟环境 .venv"
    "$PYTHON_BIN" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip setuptools wheel
say "安装主依赖: $REQ_FILE"
.venv/bin/python -m pip install -r "$REQ_FILE"

if [ "$DB_ENGINE" = "postgresql" ]; then
    .venv/bin/python -m pip install -r requirements-pg.txt
fi

if [ "$ACCEL" = "amd" ] && [ "${CHAOXI_INSTALL_AMD_RUNTIME:-0}" = "1" ]; then
    say "安装 ROCm PyTorch 到 .runtime/rocm-torch"
    mkdir -p .runtime
    grep -E '^(torch|torchvision)==' requirements-amd.txt > .runtime/amd-torch.txt
    .venv/bin/python -m pip install --upgrade --target .runtime/rocm-torch \
        -r .runtime/amd-torch.txt
    say "安装 VitisAI ONNX Runtime 到 .venv-rai"
    if [ ! -x ".venv-rai/bin/python" ]; then
        "$PYTHON_BIN" -m venv .venv-rai
    fi
    .venv-rai/bin/python -m pip install --upgrade pip
    .venv-rai/bin/python -m pip install \
        onnxruntime-vitisai==1.30.0 amd-quark==0.13 joblib scipy \
        sentencepiece onnxscript "onnxslim>=0.1.84" plotly ninja
fi

chmod +x "$ZLM_DIR/chaoxi_insight_zlm" deploy/ubuntu/*.sh deploy/linux/*.sh 2>/dev/null || true

DB_NAME="${CHAOXI_DB_NAME:-chaoxi_insight}"
DB_USER="${CHAOXI_DB_USER:-chaoxi}"
DB_PASSWORD="${CHAOXI_DB_PASSWORD:-}"
DB_HOST="${CHAOXI_DB_HOST:-127.0.0.1}"
DB_PORT="${CHAOXI_DB_PORT:-5432}"
RUNTIME_DIR="${CHAOXI_RUNTIME_DIR:-$ROOT_DIR/.runtime}"
mkdir -p "$RUNTIME_DIR"
chmod 700 "$RUNTIME_DIR"

umask 077
cat > deploy/linux/chaoxi.env <<EOF
# 由 deploy/linux/install.sh 生成。数据库切换视为换库。
CHAOXI_ENV_FILE=$ROOT_DIR/deploy/linux/chaoxi.env
CHAOXI_DB_ENGINE=$DB_ENGINE
CHAOXI_DB_PATH=$ROOT_DIR/chaoxi_insight.sqlite3
CHAOXI_RUNTIME_DIR=$RUNTIME_DIR
CHAOXI_ANALYSIS_SOCKET=$RUNTIME_DIR/analysis.sock
CHAOXI_CONFIG_PATH=$ROOT_DIR/config.json
CHAOXI_REQ_FILE=$REQ_FILE
YOLO_OFFLINE=1
BIND=0.0.0.0:10001
EOF
if [ "$DB_ENGINE" = "postgresql" ]; then
    cat >> deploy/linux/chaoxi.env <<EOF
CHAOXI_DB_URL=${CHAOXI_DB_URL:-}
CHAOXI_DB_NAME=$DB_NAME
CHAOXI_DB_USER=$DB_USER
CHAOXI_DB_PASSWORD=$DB_PASSWORD
CHAOXI_DB_HOST=$DB_HOST
CHAOXI_DB_PORT=$DB_PORT
CHAOXI_DB_CONN_MAX_AGE=${CHAOXI_DB_CONN_MAX_AGE:-60}
EOF
fi
umask 022
chmod 600 deploy/linux/chaoxi.env

set -a
. deploy/linux/chaoxi.env
set +a

.venv/bin/python manage.py platform_check --fix-config \
    --write-env deploy/linux/platform.env --quiet
chmod 600 deploy/linux/platform.env

if [ "$DB_ENGINE" = "sqlite" ] && [ -f chaoxi_insight.sqlite3 ]; then
    cp -f chaoxi_insight.sqlite3 chaoxi_insight.sqlite3.before-migrate
    say "SQLite 已备份到 chaoxi_insight.sqlite3.before-migrate"
fi

.venv/bin/python manage.py db_bootstrap --wait "${CHAOXI_DB_WAIT:-60}"
.venv/bin/python manage.py platform_check --probe
.venv/bin/python manage.py check

say "安装完成"
say "启动 Web/媒体:  ./deploy/linux/run.sh web-dev"
say "生产双进程:    ./deploy/linux/run.sh analysis  # 终端 A"
say "               ./deploy/linux/run.sh web       # 终端 B"
if [ "$ACCEL" = "amd" ] && [ "${CHAOXI_INSTALL_AMD_RUNTIME:-0}" != "1" ]; then
    warn "AMD GPU/NPU 运行时未安装。需要时执行:"
    warn "  CHAOXI_INSTALL_AMD_RUNTIME=1 ./deploy/linux/install.sh"
fi
if [ "$ACCEL" = "nvidia" ]; then
    say "如需 NVDEC，请确认 FFmpeg 含 CUDA；可执行 deploy/ubuntu/install_ffmpeg_nvdec.sh"
fi
