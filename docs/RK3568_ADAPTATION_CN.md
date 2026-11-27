# RK3568 本机适配说明（RK3568 分支）

本文档记录 `cx-ws-vibecam` 在 **RK3568 EVB1 DDR4 V10**（Debian 12 bookworm / aarch64 /
kernel 6.1.118 / 4×Cortex-A55 @1.992GHz / 3.8GiB RAM）上的裁剪、适配与部署全过程，
包括：依赖包、代码改动、VPU 硬解、NPU 模型转换与实测数据。

- 分支：`RK3568`
- Web：`http://<板子IP>:10001/`（默认 `admin / admin888`）
- ZLM：HTTP `10002` / RTSP `10554`（随 Web 自动拉起）
- VNC：`x11vnc.service`，端口 `5900`

---

## 1. 硬件能力实测

| 能力 | 实测结果 |
|---|---|
| NPU（librknnrt 2.3.2 / driver 0.9.8） | MobileNetV1 224×224：6.18ms / 161.9 FPS |
| NPU YOLO11n INT8（拆分输出）640×640 | ~185ms / 5.4 FPS（生产使用） |
| NPU YOLO11n FP16 640×640 | ~368ms / 2.7 FPS（备用） |
| VPU 硬解 1080p30 H.264（GStreamer mppvideodec） | 单路 ~300 FPS，4 路并发总吞吐 ~360 FPS |
| VPU 硬解（rkmpp FFmpeg，本项目使用） | 两路摄像头实时解码，单进程 CPU ~10-15%（软解约 100%） |

结论：**解码交给 VPU、推理交给 NPU**，CPU 只跑 Web/后处理，2 路 2FPS 分析余量充足。

## 2. 依赖裁剪（包）

原仓库面向 x86 + CUDA。本机使用裁剪清单 **`requirements-linux-arm64.txt`**：

- 去掉：PyTorch / ultralytics / CUDA / onnxruntime-gpu / OpenVINO
- 保留：Django 5.0.4、opencv-python、onnxruntime 1.30.0（CPU 兜底）等
- 新增：**`rknn-toolkit-lite2==2.3.2`**（必须与板载 `librknnrt 2.3.2` 版本一致）
- 系统包：`ffmpeg`（apt，仅用于 ZLM 转封装等；分析解码用自带的 rkmpp 版，见 §4）

```bash
python3.11 -m venv .venv-rknn
.venv-rknn/bin/pip install -r requirements-linux-arm64.txt -i https://mirrors.ustc.edu.cn/pypi/simple
```

引擎可用性页面（小模型管理）在 ARM 上把 **Yolo-PyTorch / OpenVINO 显示为“不适配”**
（平台不支持，而非“未安装”）；OnnxRuntime / rknn 正常显示版本。
实现：`app/analysis/engines/factory.py::_engine_compatible()` + 前端 `engine_not_compatible` 词条。

## 3. 代码改动清单

| 文件 | 改动 |
|---|---|
| `app/analysis/engines/rknn_engine.py` | **新增** RKNN 引擎（RKNNLite 加载/推理，yolo11 detect 后处理，80 类 COCO）；`_merge_split_outputs()` 兼容拆分输出版 INT8 模型 |
| `app/analysis/engines/factory.py` | 注册 `rknn` 引擎与 `npu` 设备；新增平台适配性 `_engine_compatible()`（ARM 仅适配 rknn/onnxruntime） |
| `app/models.py` | 推理引擎/设备 choices 增加 `rknn` / `npu` |
| `app/views/SmallModelView.py` | 上传白名单支持 `.rknn`；引擎报错区分“未安装/不适配” |
| `app/utils/ZLMediaKitApi.py` | **修复预览失败**：播放 URL 拼接去掉 Web 端口（原先生成 `ws://ip:10001:10002/...` 双端口），新增 `_public_ip()` |
| `app/analysis/ffmpeg_capabilities.py` | 识别 rkmpp 硬解能力（按 decoder 列表判断），`auto` 优先选 VPU；新增 `probe_stream_codec()` |
| `app/analysis/ffmpeg_frames.py` | 新增 `ffmpeg_rkmpp` 解码模式：`-c:v h264_rkmpp/hevc_rkmpp` + `hwdownload,format=nv12`，自动区分 H264/H265 |
| `config.json` | ZLM 切 ARM 路径；`ffmpeg` 指向 rkmpp wrapper；`analysisInferenceWorkers=1`、`analysisTargetFps=2`、`analysisBatchSize=1` |
| `templates/app/smallmodel/index.html` + `language-*.json` | “不适配”显示与 7 语言词条 |
| `tools/ffmpeg-rkmpp/` | **新增** 带 VPU 硬解的裁剪 FFmpeg（见 §4） |
| `tools/rknn-convert/` | **新增** ONNX→RKNN 转换脚本（x86 用），含 INT8 拆分输出修复（见 §5.3） |
| `zlm/bin.arm.gcc9.4/` | ARM 版 ZLMediaKit（可执行权限已修复） |

## 4. VPU 硬解 FFmpeg（tools/ffmpeg-rkmpp）

Debian 官方 ffmpeg 未编译 `--enable-rkmpp`，只能软解。本目录是裁剪编译的
FFmpeg 5.1.9，带 `h264_rkmpp` / `hevc_rkmpp`：

- `ffmpeg`：入口 wrapper，自动设置 `LD_LIBRARY_PATH` 指向 `lib/` 配套共享库
  （**必须**，否则会错误链接系统 libavcodec 导致找不到 rkmpp decoder）
- `rkmpp-eagain.patch`：关键修复。FFmpeg 5.1/7.1 的 rkmpp decoder 把 MPP 的
  `MPP_ERR_BUFFER_FULL`（EAGAIN，正常背压）当致命错误，RTSP 解几个包就中断。
  补丁让 EAGAIN 时继续取帧。
- `build.sh`：完整 configure/make 参数，可复现构建（依赖 `libdrm-dev` + BSP 的
  `rockchip_mpp.pc`；源码 `apt-get source ffmpeg`）。

用法：`config.json` 的 `ffmpeg` 指向 wrapper；能力探测到 rkmpp 后 `auto` 自动选用。
解码命令形如：

```
ffmpeg -rtsp_transport tcp -timeout 3000000 -c:v h264_rkmpp -i <rtsp> \
  -vf "select=...,hwdownload,format=nv12" -fps_mode passthrough \
  -c:v rawvideo -pix_fmt nv12 -f rawvideo pipe:1
```

## 5. NPU 模型（ONNX → RKNN）

### 5.1 转换环境（x86 Linux）

板端无法跑 rknn-toolkit2（仅 x86），转换在 x86 Ubuntu 机器完成：

- Python 3.11 venv + **`rknn-toolkit2==2.3.2`**（与板端 runtime 版本一致）
- 依赖坑：`onnx==1.16.2`（1.22 缺 `onnx.mapping` 会报 AttributeError）；
  `setuptools==80.10.2`（84 缺 `pkg_resources`）
- 转换脚本见 `tools/rknn-convert/convert.py`（YOLO11n ONNX → rk3568，
  mean=[0,0,0] std=[255,255,255]）

### 5.2 模型文件与注册

| 文件 | 说明 |
|---|---|
| `static/upload/weight/20261123_yolo11n_int8_split.rknn` | **INT8 拆分输出版，生产使用**。识别正常，~185ms / 5.4 FPS |
| `static/upload/weight/20261123_yolo11n_fp16.rknn` | FP16 备用。识别正常，~368ms / 2.7 FPS |

Web 注册模型：engine=`rknn`、device=`npu`、algorithm_type=`yolo11`、task=`detect`、
**input_width/height 必须填 640×640**（模型输入尺寸，不是摄像头分辨率；
填错会导致 NPU 报 `current input size > need input size`）。

### 5.3 INT8 量化塌缩问题与修复（重要）

**现象**：YOLO11n ONNX 直接转 INT8 后，80 个类别通道输出恒为 0（box 通道正常），
表现为“完全识别不出任何东西”。换真实摄像头帧校准、`optimization_level=0`、
官方混合量化（hybrid proposal）均无效。

**根因**：YOLO11 检测头最后是一个 Concat，把 **box 坐标（0~637）和类别 Sigmoid
分数（0~1）拼成同一个输出张量**。INT8 量化按整个张量取范围 [0, 637]，
scale≈2.5，所有 0~1 的类别分数反量化后全部舍入为 0。FP16 无此问题。
（混合量化 cfg 中可见 `output0-rs: min=0 max=637 scale=2.498`；且 toolkit2 2.3.2
不允许修改 `-rs` 派生张量的 dtype，强制 float16 会触发
`_p_adjust_tanh_sigmoid KeyError` 工具链 bug。）

**修复**：ONNX 手术拆分输出（`tools/rknn-convert/split_onnx.py`）——删掉最后的
`/model.23/Concat_5`，把 box（`Mul_2_output_0`，1×4×8400）和类别分数
（`Sigmoid_output_0`，1×80×8400）作为**两个独立输出**，各自量化各自的范围，
再正常 INT8 转换（`convert_split.py`）。板端 `RknnEngine._merge_split_outputs()`
自动把两个输出拼回标准 (1,84,8400)，后处理无感知。

**实测**：拆分 INT8 类别分数 0.25~0.38（与 FP16 检出一致），185ms/帧 ≈ 5.4 FPS，
比 FP16 快约 2 倍。

复现：
```bash
python split_onnx.py      # 生成 yolo11n_split.onnx（两个输出）
python convert_split.py   # INT8 + 真实帧校准 -> yolo11n_int8_split.rknn
```

### 5.4 校准数据

真实场景校准帧采集方法（rkmpp 硬解抓帧）：

```
ffmpeg -c:v h264_rkmpp -i <rtsp> -t 60 -vf "fps=0.5,hwdownload,format=nv12" \
  -c:v mjpeg -q:v 3 -f image2 calib/cam_%03d.jpg
```

## 6. 部署与启动

```bash
# Web + ZLM（systemd）
sudo systemctl restart cx-ws-vibecam.service
journalctl -u cx-ws-vibecam.service -f
```

- 服务定义：`/etc/systemd/system/cx-ws-vibecam.service`（`manage.py runserver`，生产可换 gunicorn）
- Web 启动时自动拉起 ARM ZLM（`config.json` `autoStartMedia=true`）
- VNC：`x11vnc.service`（共享 XFCE 桌面，限制来源 127.0.0.1 / 192.168.14. / 192.168.15.）

## 7. 验证记录

- 预览：播放地址 `ws://<ip>:10002/live/<stream>.live.flv`（修复双端口后正常）；
  HTTP-FLV 200 持续出流。H265 摄像头走 easyPlayer WASM 软解或改用子码流。
- 分析：两路摄像头 `auto` 均选中 `rkmpp (Rockchip MPP VPU 可用)`；
  H264 2560×1920 子码流 + HEVC 1920×1080 均硬解成功，NV12 → NPU 推理出检测框。
- 资源：解码进程 CPU 从软解 ~100% 降至 ~10-15%；持续运行 0 推理错误。

## 8. 并发能力压测（2026-11-23 实测）

测试条件：RK3568 EVB1，4×A55 @1.992GHz，3.8GiB；系统已有 2 路常驻分析解码
（~24% CPU 基线）。解码源为 ZLM 转发的 1080p25 HEVC 主码流，经 rkmpp 硬解 +
`hwdownload,format=nv12` 输出；推理为 INT8 拆分版 640×640。

### 8.1 解码（全速 25FPS 输出）

| 并发路数 | 聚合 FPS | 单路 FPS | 系统 CPU 占用 | 备注 |
|---|---|---|---|---|
| 1 | 22.9 | 22.9 | 63% | 接近实时 |
| 2 | 34.9 | 17.5 | 82% | 已有掉帧 |
| 4 | 44.8 | 11.2 | 100% | 聚合吞吐见顶 |
| 8 | 44.3 | 5.5 | 99% | 出现 MPP `errinfo frame` 错误 |

**结论**：全速 1080p HEVC 硬解+NV12 搬帧的聚合上限约 **45FPS**；瓶颈在把帧从 VPU
搬到用户态（hwdownload/rawvideo），4 核 CPU 被吃满。严格实时（25FPS/路）只能撑 1 路。

### 8.2 解码（项目模式：select 2FPS 取帧）

| 并发路数 | 输出帧 | 墙钟 | 备注 |
|---|---|---|---|
| 4 | 80/80 | 7.98s | 正常 |
| 8 | 160/160 | 8.48s | 正常 |
| 16 | 320/320 | 16.46s | 明显滞后 + MPP `Failed to get a frame` |

**结论**：项目每路 2FPS 分析模式可稳定撑 **约 8 路**（含已有 2 路基线则约 10 路）；
16 路开始过载。注：另测 2560×1920 H.264 主码流单路仅 9.6FPS（4MP 搬帧成本高），
生产应使用 720p 子码流。

### 8.3 推理（多 worker 并发）

| Worker 数 | 聚合吞吐 | 平均延迟 | 备注 |
|---|---|---|---|
| 1 | 6.7 FPS | 136ms | 单实例最低延迟 |
| 2 | 9.0 FPS | 193ms | |
| 4 | 10.3 FPS | 322ms | 吞吐甜点 |
| 8 | 10.3 FPS | 554ms | 吞吐不再涨，延迟线性增加 |

**结论**：NPU 单核算力决定聚合上限约 **10FPS**；4 个 worker 是吞吐/延迟甜点，
超过 4 个只增加延迟和内存。

### 8.4 端到端：1080p25 输入 + 每路 1FPS YOLO 识别

用 N 路 ZLM 1080p25 HEVC，rkmpp 硬解后 select 每秒取 1 帧（NV12），
4 个 INT8 推理 worker 并发，实测 14 秒窗口：

| 路数 | 解码帧数/路 | 推理聚合 FPS | 端到端延迟 | 评价 |
|---|---|---|---|---|
| 4 | 14（达标 1FPS） | 3.7 | 383ms | **稳定，舒适上限** |
| 6 | 11~12（~0.85FPS） | 5.0 | 433ms | 临界，轻微滞后 |
| 8 | 8~11（~0.7FPS） | 5.4 | 541ms | 掉帧，不推荐 |
| 12 | 6~9（~0.5FPS） | 5.8 | 519ms | 严重滞后 |

注：纯推理可达 10FPS，但组合场景下 1080p NV12→BGR 转换与解码搬帧争抢
CPU（4×A55），聚合推理降到 ~5~6FPS，这才是真实瓶颈。

**结论：1080p25 输入、每路 1FPS YOLO 的场景，本机稳定承载约 4 路，极限约 6 路。**

### 8.5 综合建议

- 解码能力（2FPS 模式 ~8 路）远大于推理能力（~10FPS 聚合）。
- 端到端实时分析上限 ≈ **5 路 × 2FPS**（受推理限制）；需把
  `config.json: analysisInferenceWorkers` 从 1 调到 4 才能跑满。
- 若要做全速 25FPS 实时检测，单路 1080p 就接近解码搬帧上限，不建议多路上全速。

## 9. 已知问题 / 注意

1. ~~INT8 模型类别通道全 0~~ **已修复**：拆分输出版 INT8（§5.3），生产在用。
   直接转的 INT8（未拆分）仍会塌缩，勿用。
2. HEVC 主码流浏览器不能原生播放，预览建议用子码流（`Streaming/Channels/102`）。
3. `rknn-toolkit-lite2` 与板载 `librknnrt` 版本必须一致（当前均 2.3.2）。
4. 模型注册的 input_width/height 是**模型输入尺寸 640×640**，不是视频分辨率。
5. x86 转换机访问：SSH（内网），转换目录 `/home/ubt-yolo/rknn-convert/`。