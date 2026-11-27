#!/usr/bin/env bash
# AMD (Ryzen AI MAX+ 395) runtime self-check.
#
# The appliance decodes through VAAPI and infers through ROCm/MIGraphX or the
# XDNA NPU.  None of that is visible in the UI's CUDA columns, so this script
# reports what the host actually exposes before an operator blames the model.
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

ok()   { printf '  \033[32mOK\033[0m   %s\n' "$1"; }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$1"; }
bad()  { printf '  \033[31mMISS\033[0m %s\n' "$1"; }

echo "AMD 运行时自检"
echo "----------------"

if grep -qi 'AuthenticAMD' /proc/cpuinfo; then
    ok "CPU: $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | sed 's/^ *//')"
else
    warn "CPU 不是 AMD；本脚本仅做参考"
fi

if compgen -G '/sys/class/drm/card*' >/dev/null 2>&1; then
    found=0
    for card in /sys/class/drm/card*; do
        [ -e "$card/device/vendor" ] || continue
        grep -qi '0x1002' "$card/device/vendor" || continue
        found=1
        display=$(lspci -D 2>/dev/null | grep -i 'VGA\|Display' | grep -i 'AMD\|ATI' | head -1)
        ok "AMD GPU: ${display:-$(basename "$card")}"
    done
    [ "$found" -eq 1 ] || bad "DRM 卡中没有 AMD 显示设备"
else
    bad "未发现 /sys/class/drm/card*（显卡节点不可见）"
fi

if [ ! -e /dev/dri ]; then
    warn "/dev/dri 未创建。容器/虚拟机需透传 GPU；宿主机则检查 amdgpu 是否加载。"
fi

render_node=$(compgen -G '/dev/dri/renderD*' | head -1)
if [ -n "$render_node" ]; then
    ok "VAAPI render 节点: $render_node"
else
    bad "缺少 /dev/dri/renderD*，VAAPI 硬解不可用"
fi

if [ -e /dev/kfd ]; then
    ok "ROCm 计算节点: /dev/kfd"
else
    warn "/dev/kfd 不存在，ROCm 不可用（只用 VAAPI 可继续）"
fi

gfx=""
for props in /sys/class/kfd/kfd/topology/nodes/*/properties; do
    [ -r "$props" ] || continue
    value=$(awk '$1=="gfx_target_version"{print $2; exit}' "$props" 2>/dev/null)
    [ -n "${value:-}" ] && [ "${value:-0}" -gt 0 ] 2>/dev/null || continue
    major=$((value / 10000)); rest=$((value % 10000)); minor=$((rest / 100)); step=$((rest % 100))
    gfx="gfx${major}${minor}${step}"
    break
done
[ -n "$gfx" ] && ok "GPU 架构: $gfx"

if command -v rocm-smi >/dev/null 2>&1 && rocm-smi >/dev/null 2>&1; then
    ok "rocm-smi 可用: $(rocm-smi --showproductname 2>/dev/null | grep -m1 -i 'Card' | sed 's/^ *//')"
else
    warn "rocm-smi 不可用或无法读取设备"
fi

if command -v ffmpeg >/dev/null 2>&1; then
    if ffmpeg -hide_banner -hwaccels 2>/dev/null | grep -q vaapi; then
        ok "FFmpeg: VAAPI 构建可用"
    else
        bad "FFmpeg: 未编译 VAAPI"
    fi
    if ffmpeg -hide_banner -decoders 2>/dev/null | grep -q 'h264_v4l2m2m\|hevc_v4l2m2m'; then
        ok "FFmpeg: V4L2 M2M 解码器可用"
    fi
else
    bad "未找到 ffmpeg"
fi

if compgen -G '/sys/class/accel/accel*' >/dev/null 2>&1; then
    ok "XDNA NPU: $(ls /sys/class/accel | tr '\n' ' ')"
else
    bad "未发现 /sys/class/accel/accel*，NPU 不可见"
fi

if [ -e /dev/accel/accel0 ]; then
    ok "NPU 设备节点: /dev/accel/accel0"
else
    warn "/dev/accel/accel0 不存在（可能在容器内未透传）"
fi

# The system xrt-smi (2.25.x) is not the copy VitisAI links against.  The EP
# reads $XILINX_XRT to decide whether XRT is usable at all; with the variable
# unset it degrades to "generate model binaries only" and every inference
# raises inside DequantizeLinear.  Report the one that will actually be used.
xrt_root="${XILINX_XRT:-}"
if [ -z "$xrt_root" ]; then
    for candidate in "$HOME"/yolo/_local/xrt/opt/xilinx/xrt /opt/xilinx/xrt; do
        if [ -f "$candidate/version.json" ]; then xrt_root="$candidate"; break; fi
    done
fi
if [ -n "$xrt_root" ] && [ -f "$xrt_root/version.json" ]; then
    xrt_version="$(sed -n 's/.*"BUILD_VERSION" *: *"\([^"]*\)".*/\1/p' "$xrt_root/version.json" | head -1)"
    ok "XRT (VitisAI 使用): $xrt_version  $xrt_root"
elif command -v xrt-smi >/dev/null 2>&1 && xrt-smi examine >/dev/null 2>&1; then
    warn "仅系统 XRT 可用 ($(xrt-smi --version 2>/dev/null | head -1))，但 XILINX_XRT 未设置；NPU 推理可能不可用"
elif ldconfig -p 2>/dev/null | grep -q 'libxrt_driver_xdna' \
    || compgen -G '/opt/xilinx/xrt/lib/libxrt_driver_xdna*' >/dev/null 2>&1; then
    warn "XRT XDNA 驱动库已安装，但未找到带 version.json 的 XRT 根目录"
else
    warn "未找到 xrt-smi / libxrt_driver_xdna"
fi

# Ryzen AI 的 onnxruntime 轮子装在独立 venv 里，不在 ldconfig 搜索路径上。
provider=""
for capi in "$HOME"/yolo/.venv-rai/lib/python*/site-packages/onnxruntime/capi \
            "$ROOT_DIR"/.venv/lib/python*/site-packages/onnxruntime/capi \
            /opt/ryzen_ai/lib /opt/xilinx/xrt/lib; do
    [ -d "$capi" ] || continue
    # 命名随 Ryzen AI 版本变化：早期 libvitisai_provider.so，
    # 1.30 起为 libonnxruntime_providers_vitisai.so。
    if compgen -G "$capi/libvitisai_provider*" >/dev/null 2>&1 \
        || compgen -G "$capi/libonnxruntime_providers_vitisai*" >/dev/null 2>&1; then
        provider="VitisAI"; break
    fi
    if compgen -G "$capi/libryzenai_provider*" >/dev/null 2>&1 \
        || compgen -G "$capi/libonnxruntime_providers_ryzenai*" >/dev/null 2>&1; then
        provider="RyzenAI"; break
    fi
done
if [ -n "$provider" ]; then
    ok "ONNX Runtime ${provider} provider 已安装"
else
    warn "未找到 RyzenAI/VitisAI provider：NPU 推理需要 AMD 提供的 onnxruntime 插件"
fi

rocm_torch=$(basename "$(compgen -G "$ROOT_DIR/.runtime/rocm-torch/torch-*.dist-info" | head -1)" .dist-info 2>/dev/null)
if [ -n "${rocm_torch:-}" ]; then
    ok "ROCm 版 PyTorch: $rocm_torch（.runtime/rocm-torch）"
elif [ -d "$ROOT_DIR/.venv/lib" ] && compgen -G "$ROOT_DIR/.venv/lib/python*/site-packages/torch-*rocm*.dist-info" >/dev/null 2>&1; then
    ok "ROCm 版 PyTorch: $(basename "$(compgen -G "$ROOT_DIR/.venv/lib/python*/site-packages/torch-*rocm*.dist-info" | head -1)" .dist-info)"
else
    warn "未安装 ROCm 版 PyTorch：AMD GPU 上的 Yolo-PyTorch 推理不可用（CPU 不受影响）"
fi

if ldconfig -p 2>/dev/null | grep -q 'libmigraphx' \
    || compgen -G '/opt/rocm/lib/libmigraphx*' >/dev/null 2>&1; then
    ok "MIGraphX 运行库已安装"
else
    warn "未找到 MIGraphX（本机 ROCm 未打包）：GPU 推理走 Yolo-PyTorch(ROCm)"
fi

echo
echo "结论：VAAPI 解码；GPU 推理走 Yolo-PyTorch(ROCm)；NPU 推理走 OnnxRuntime VitisAI。"
echo "预编译 onnxruntime-rocm 未提供 gfx1151 内核，本机标为“不适用”，无需反复重装。"
echo "任一项 MISS 时，先在系统层修复，再在小模型页选择对应设备。"
