#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

export PATH="$HOME/.local/bin:$PATH"

# 安装时生成的运行环境文件。新部署写入 deploy/linux/chaoxi.env；旧部署继续
# 兼容 deploy/ubuntu/db.env。显式 CHAOXI_ENV_FILE 优先。
load_env_file() {
    local file="$1" key value
    [ -f "$file" ] || return 0
    while IFS='=' read -r key value; do
        case "$key" in
            ''|\#*) continue ;;
            CHAOXI_*|BIND|YOLO_OFFLINE|TZ) export "$key=$value" ;;
        esac
    done < "$file"
}

ENV_FILE="${CHAOXI_ENV_FILE:-}"
if [ -n "$ENV_FILE" ]; then
    load_env_file "$ENV_FILE"
else
    for candidate in "$ROOT_DIR/deploy/linux/platform.env" \
                     "$ROOT_DIR/deploy/linux/chaoxi.env" \
                     "$ROOT_DIR/deploy/ubuntu/db.env"; do
        load_env_file "$candidate"
    done
fi

if [ ! -x ".venv/bin/python" ]; then
    echo "虚拟环境尚未创建，请先执行 ./deploy/ubuntu/setup.sh"
    exit 1
fi

case "$(uname -m)" in
    x86_64|amd64)
        ZLM_LIB_DIR="zlm/bin.x86.gcc9.4"
        ;;
    aarch64|arm64)
        ZLM_LIB_DIR="zlm/bin.arm.gcc9.4"
        ;;
esac
if [ -n "${ZLM_LIB_DIR:-}" ]; then
    export LD_LIBRARY_PATH="$ROOT_DIR/$ZLM_LIB_DIR:${LD_LIBRARY_PATH:-}"
fi

PY_VER="$(.venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
VENV_SITE="$ROOT_DIR/.venv/lib/python$PY_VER/site-packages"
for NVIDIA_LIB in "$VENV_SITE/nvidia/cu13/lib" "$VENV_SITE/nvidia/cudnn/lib"; do
    if [ -d "$NVIDIA_LIB" ]; then
        export LD_LIBRARY_PATH="$NVIDIA_LIB:${LD_LIBRARY_PATH:-}"
    fi
done

for ROCM_LIB in /opt/rocm/lib /opt/rocm/lib64; do
    if [ -d "$ROCM_LIB" ]; then
        export LD_LIBRARY_PATH="$ROCM_LIB:${LD_LIBRARY_PATH:-}"
    fi
done

# ROCm PyTorch is staged outside the venv because the Ryzen AI onnxruntime
# wheel requires a CPU-only torch.  First on PYTHONPATH so worker processes
# inherit the ROCm build without rewriting the deployed environment.
if [ -d "$ROOT_DIR/.runtime/rocm-torch/torch" ]; then
    export PYTHONPATH="$ROOT_DIR/.runtime/rocm-torch:${PYTHONPATH:-}"
fi

# The Ryzen AI (VitisAI) onnxruntime wheel is installed in its own venv on the
# appliance; export it here so a plain `./deploy/ubuntu/run.sh` reproduces the
# documented NPU setup instead of depending on the caller's shell.
for EXTRA_SITE in "$ROOT_DIR/.venv-rai/lib/python${PY_VER}/site-packages" \
                  "${HOME}/yolo/.venv-rai/lib/python${PY_VER}/site-packages"; do
    if [ -d "$EXTRA_SITE" ] && [[ ":${PYTHONPATH:-}:" != *":${EXTRA_SITE}:"* ]]; then
        export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$EXTRA_SITE"
    fi
done

# Ryzen AI / XRT install the XDNA NPU runtime outside the default loader path.
# XILINX_XRT itself is not optional: VitisAI probes it to decide whether the
# XRT runtime is usable.  With the libs on LD_LIBRARY_PATH but the variable
# unset the EP logs "XRT is not installed ... generates model binaries only"
# and every inference raises inside DequantizeLinear, even though the NPU
# device node is present and privileged.
if [ -z "${XILINX_XRT:-}" ]; then
    for XRT_ROOT in "${HOME}/yolo/_local/xrt/opt/xilinx/xrt" /opt/xilinx/xrt; do
        if [ -f "$XRT_ROOT/version.json" ]; then
            export XILINX_XRT="$XRT_ROOT"
            break
        fi
    done
fi
for NPU_LIB in "${XILINX_XRT:+$XILINX_XRT/lib}" /opt/ryzen_ai/lib; do
    if [ -n "$NPU_LIB" ] && [ -d "$NPU_LIB" ]; then
        export LD_LIBRARY_PATH="$NPU_LIB:${LD_LIBRARY_PATH:-}"
    fi
done
if [ -n "${XILINX_XRT:-}" ] && [ -d "$XILINX_XRT/python" ]; then
    export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$XILINX_XRT/python"
fi

# The VitisAI EP shared object needs libdyn_dispatch_core.so, which ships in
# the Ryzen AI venv and is not on any default loader path.  Without it the EP
# silently falls back to CPU (`Failed to load ... libdyn_dispatch_core.so`).
for RAI_LIB in "$ROOT_DIR/.venv-rai/onnxruntime/lib" \
               "$ROOT_DIR/.venv-rai/lib" \
               "${HOME}/yolo/.venv-rai/onnxruntime/lib" \
               "${HOME}/yolo/.venv-rai/lib"; do
    if [ -d "$RAI_LIB" ]; then
        export LD_LIBRARY_PATH="$RAI_LIB:${LD_LIBRARY_PATH:-}"
    fi
done

# A staged vaip config keeps NPU inference working without /opt writes.
if [ -z "${CHAOXI_VITIS_CONFIG:-}" ] && [ -f "$ROOT_DIR/.runtime/vaip_config.json" ]; then
    export CHAOXI_VITIS_CONFIG="$ROOT_DIR/.runtime/vaip_config.json"
fi

MODE="${1:-all}"
case "$MODE" in
    web|web-dev|analysis|all)
        shift || true
        ;;
    *)
        echo "用法: $0 [web|web-dev|analysis|all]"
        echo "  web      生产 Web/媒体进程，必须设置 CHAOXI_ANALYSIS_SOCKET"
        echo "  web-dev  仅媒体与 HTTP（开发），不创建分析 owner"
        echo "  analysis 独立分析运行进程"
        echo "  all      单进程兼容模式（Web 同时拥有分析），仅开发/现场回退"
        exit 2
        ;;
esac

if [ "$MODE" = "analysis" ]; then
    deploy/ubuntu/check_runtime.sh analysis
    unset CHAOXI_RUNTIME_OWNER CHAOXI_ANALYSIS_DISABLED CHAOXI_WEB_BOOTSTRAP
    exec .venv/bin/python manage.py run_analysis_runtime "$@"
fi

if [ "$MODE" = "all" ]; then
    echo "警告：all 模式会让 Web 进程同时拥有分析链路；生产请用 web + analysis 双进程。"
    unset CHAOXI_ANALYSIS_SOCKET CHAOXI_ANALYSIS_DISABLED CHAOXI_WEB_BOOTSTRAP
    export CHAOXI_RUNTIME_OWNER=1
    exec .venv/bin/python manage.py runserver "${BIND:-0.0.0.0:10001}" --noreload "$@"
fi

if [ "$MODE" = "web" ] && [ -z "${CHAOXI_ANALYSIS_SOCKET:-}" ]; then
    echo "web 模式必须设置 CHAOXI_ANALYSIS_SOCKET（指向独立分析进程）"
    exit 2
fi

if [ "$MODE" = "web" ]; then
    deploy/ubuntu/check_runtime.sh web
fi

unset CHAOXI_RUNTIME_OWNER CHAOXI_ANALYSIS_DISABLED CHAOXI_WEB_ONLY
if [ "$MODE" = "web-dev" ]; then
    export CHAOXI_WEB_ONLY=1
    export CHAOXI_ANALYSIS_DISABLED=1
fi
export CHAOXI_WEB_BOOTSTRAP=1

# Production uses a real WSGI server.  One synchronous worker is intentional:
# ZLM/SIP bootstrap, SQLite connections and metrics are process-local, and
# media recovery must not run N times.  Scale with threads, not web workers.
if [ "${CHAOXI_WEB_SERVER:-gunicorn}" != "runserver" ]; then
    WEB_THREADS="${CHAOXI_WEB_THREADS:-8}"
    exec .venv/bin/python -m gunicorn framework.wsgi:application \
        --bind "${BIND:-0.0.0.0:10001}" \
        --workers 1 \
        --threads "$WEB_THREADS" \
        --worker-class gthread \
        --timeout "${CHAOXI_WEB_TIMEOUT:-120}" \
        --graceful-timeout 30 \
        --access-logfile - \
        --error-logfile - "$@"
fi

exec .venv/bin/python manage.py runserver "${BIND:-0.0.0.0:10001}" --noreload "$@"
