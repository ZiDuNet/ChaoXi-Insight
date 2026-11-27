# ffmpeg-rkmpp — RK3568 VPU 硬解 FFmpeg

Debian 自带 ffmpeg 未编译 `--enable-rkmpp`，只能 CPU 软解。这里是一份裁剪编译、
带 Rockchip MPP 硬解（`h264_rkmpp` / `hevc_rkmpp`）的 FFmpeg 5.1.9，供分析流水线
把视频解码卸载到 RK3568 的 VPU。

## 用法
- 入口是 `./ffmpeg` wrapper（自动设置 `LD_LIBRARY_PATH` 指向 `lib/` 里的配套共享库，
  否则会错误链接到系统 libavcodec 而找不到 rkmpp decoder）。
- `config.json` 的 `ffmpeg` 字段指向本目录的 `ffmpeg`。
- 能力探测（`app/analysis/ffmpeg_capabilities.py`）识别到 `h264_rkmpp/hevc_rkmpp`
  后，`auto` 模式会自动选择 `ffmpeg_rkmpp`。

## 关键补丁
`rkmpp-eagain.patch`：修复 FFmpeg 5.1/7.1 rkmpp decoder 把 MPP 的
`MPP_ERR_BUFFER_FULL`(EAGAIN) 当致命错误、导致 RTSP 解码几个包就中断的问题。
`build.sh` 记录了完整 configure/make 参数，可复现构建。

## 实测
- 1080p30 H.264 裸流：300 帧全部硬解。
- 两路摄像头（H264 2560×1920 子码流 / HEVC 1920×1080）经 RTSP 硬解 + `hwdownload`
  输出 NV12，供 NPU 推理；单进程 CPU 占用从软解的 ~100% 降到 ~10-15%。