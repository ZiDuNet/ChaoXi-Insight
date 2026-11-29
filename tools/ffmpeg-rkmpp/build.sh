#!/bin/sh
# Rebuild the rkmpp-enabled FFmpeg used for RK3568 VPU hardware decode.
#
# Requirements (Debian 12 bookworm, aarch64):
#   sudo apt-get build-dep ffmpeg      # or: gcc make pkg-config libdrm-dev
#   librockchip_mpp / rockchip_mpp.pc  # shipped by the board BSP
#
# Steps:
#   1. apt-get source ffmpeg           # gets ffmpeg-5.1.9 (bookworm)
#   2. apply rkmpp-eagain.patch to libavcodec/rkmppdec.c
#   3. run this script from the ffmpeg source tree
#
# The resulting binary is installed into tools/ffmpeg-rkmpp and launched via
# the ./ffmpeg wrapper (sets LD_LIBRARY_PATH to the bundled shared libs).
set -e

PREFIX="$(cd "$(dirname "$0")" && pwd)"

./configure \
    --prefix="$PREFIX" \
    --enable-rkmpp --enable-libdrm \
    --enable-gpl --enable-version3 \
    --enable-shared --disable-static \
    --disable-doc --disable-debug --disable-stripping \
    --disable-ffplay --disable-ffprobe \
    --disable-encoders --enable-encoder=rawvideo,mjpeg,wrapped_avframe \
    --disable-decoders --enable-decoder=h264_rkmpp,hevc_rkmpp,h264,hevc,rawvideo,mjpeg \
    --disable-muxers   --enable-muxer=rawvideo,image2,null \
    --disable-demuxers --enable-demuxer=rtsp,h264,hevc,image2,rawvideo \
    --disable-filters  --enable-filter=select,format,fps,null,scale,setpts,hwdownload,hwupload \
    --disable-parsers  --enable-parser=h264,hevc,mjpeg \
    --disable-protocols --enable-protocol=rtsp,tcp,udp,file,pipe,http \
    --enable-pthreads

make -j"$(nproc)"
make install

echo "Installed rkmpp FFmpeg to $PREFIX"
echo "Verify: $PREFIX/ffmpeg -hide_banner -decoders | grep rkmpp"