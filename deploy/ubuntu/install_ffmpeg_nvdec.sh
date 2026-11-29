#!/usr/bin/env bash
# Install or download an FFmpeg build with NVIDIA NVDEC support.
#
# Usage:
#   ./deploy/ubuntu/install_ffmpeg_nvdec.sh
#   ./deploy/ubuntu/install_ffmpeg_nvdec.sh /path/to/ffmpeg
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

check_binary() {
    local binary="$1"
    [ -x "$binary" ] || return 1
    "$binary" -hide_banner -hwaccels 2>/dev/null | grep -qi '^cuda$' || return 1
    "$binary" -hide_banner -decoders 2>/dev/null | grep -q 'h264_cuvid' || return 1
}

CURRENT="${1:-$(command -v ffmpeg || true)}"
if [ -n "$CURRENT" ] && check_binary "$CURRENT"; then
    echo "FFmpeg 已支持 NVDEC: $CURRENT"
    exit 0
fi

if command -v apt-get >/dev/null 2>&1; then
    echo "尝试通过系统包安装 FFmpeg（需要 root）..."
    if [ "$(id -u)" -eq 0 ]; then
        apt-get update
        apt-get install -y ffmpeg
    else
        echo "当前不是 root。请执行: sudo apt-get update && sudo apt-get install -y ffmpeg"
    fi
    if command -v ffmpeg >/dev/null 2>&1 && check_binary "$(command -v ffmpeg)"; then
        echo "系统 FFmpeg 已支持 NVDEC: $(command -v ffmpeg)"
        exit 0
    fi
fi

case "$(uname -m)" in
    x86_64|amd64)
        BUILD="linux64"
        ;;
    aarch64|arm64)
        BUILD="linuxarm64"
        ;;
    *)
        echo "不支持的架构: $(uname -m)。请安装带 NVDEC 的 FFmpeg 并配置 config.json 的 ffmpeg。"
        exit 2
        ;;
esac

URL="https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-${BUILD}-gpl.tar.xz"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ARCHIVE="$TMP_DIR/ffmpeg.tar.xz"

echo "下载 NVDEC FFmpeg: $URL"
if command -v curl >/dev/null 2>&1; then
    curl -L --fail --retry 3 --retry-delay 2 -o "$ARCHIVE" "$URL"
else
    wget -O "$ARCHIVE" "$URL"
fi

tar -xJf "$ARCHIVE" -C "$TMP_DIR"
EXTRACTED="$(find "$TMP_DIR" -maxdepth 2 -type f -name ffmpeg | head -1)"
if [ -z "$EXTRACTED" ]; then
    echo "压缩包中未找到 ffmpeg 可执行文件"
    exit 1
fi

mkdir -p tools/ffmpeg/bin
cp "$(dirname "$EXTRACTED")/ffmpeg" tools/ffmpeg/bin/ffmpeg
cp "$(dirname "$EXTRACTED")/ffprobe" tools/ffmpeg/bin/ffprobe 2>/dev/null || true
chmod +x tools/ffmpeg/bin/ffmpeg tools/ffmpeg/bin/ffprobe 2>/dev/null || true

if check_binary "$ROOT_DIR/tools/ffmpeg/bin/ffmpeg"; then
    echo "安装完成: $ROOT_DIR/tools/ffmpeg/bin/ffmpeg"
    echo "config.json 中 ffmpeg 可保持 \"ffmpeg\"，程序会优先使用 tools/ffmpeg/bin/ffmpeg。"
    exit 0
fi

echo "下载的 FFmpeg 未检测到 NVDEC。"
if [ "$BUILD" = "linuxarm64" ]; then
    echo "ARM 设备建议使用 NVIDIA JetPack 自带 FFmpeg，或按 NVIDIA 文档编译 --enable-nvdec。"
fi
exit 1
