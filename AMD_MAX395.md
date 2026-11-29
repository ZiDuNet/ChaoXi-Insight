# AMD Ryzen AI MAX+ 395 适配说明

本分支（`MAX395`）为 AMD 平台补齐硬件识别、设备选项与推理后端映射。
目标机型：Ryzen AI MAX+ 395（Radeon 8060S iGPU + XDNA NPU），Linux。

## 1. 能力与对应设备选项

| 能力 | 设备选项 | 实际后端 | 说明 |
| --- | --- | --- | --- |
| CPU | `cpu` | ONNX Runtime / PyTorch / OpenVINO CPU | 所有引擎 |
| AMD 显卡推理 | `rocm` | `ROCMExecutionProvider` | 预编译 `onnxruntime-rocm` 无 gfx1151 内核，本机标为**不适用**（见 3.1） |
| AMD 显卡推理 | `migraphx` | `MIGraphXExecutionProvider` | 需要 MIGraphX 运行库 |
| AMD NPU 推理 | `npu` | `RyzenAIExecutionProvider` / `VitisAIExecutionProvider` | 需要 Ryzen AI 软件栈 + `vaip_config.json` |
| AMD 显卡（PyTorch） | `rocm` | PyTorch HIP 暴露为 `cuda` | 已装 `torch 2.14.1+rocm7.2`，可用 |
| Intel 显卡（OpenVINO） | `gpu` | OpenVINO GPU 插件 | 与 AMD 无关，仅在 Intel 平台显示为可选 |
| Intel NPU（OpenVINO） | `npu` | OpenVINO NPU 插件 | OpenVINO NPU 插件为 Intel 专用 |
| 视频硬解 | `ffmpeg_vaapi` 或 `auto` | VAAPI / VCN | 需要 `/dev/dri/renderD*` |

**NPU 只走 ONNX Runtime 的 RyzenAI / VitisAI EP**。PyTorch 没有通用 XDNA 后端，
所以小模型页在 PyTorch 引擎下不会显示 `npu`，避免选了却静默跑 CPU。

OpenVINO 的 GPU / NPU 插件面向 Intel 设备；AMD Radeon 不通过 OpenVINO 推理，
界面上会把这两项标为“该引擎不支持”并给出替代路径，而不是让用户选到必然失败的设备。

## 2. 一键自检

```bash
./deploy/ubuntu/check_amd_runtime.sh
```

输出分三类：

- `OK`：该能力可用；
- `WARN`：能力不完整，但系统可以继续以 CPU/VAAPI 运行；
- `MISS`：关键设备节点缺失，必须先修系统层。

容器部署时最常见的是 `/dev/dri`、`/dev/kfd`、`/dev/accel/accel0`
没有透传。容器需要显式挂载：

```bash
docker run --device /dev/dri --device /dev/kfd --device /dev/accel \
  --group-add video --group-add render ...
```

## 3. 软件依赖

### 3.1 GPU（ROCm / MIGraphX）

```bash
# 确认设备节点
ls -l /dev/kfd /dev/dri/renderD*

# 确认 ROCm 可用
rocm-smi
rocminfo | head -20
```

**本机结论（gfx1151，ROCm 10.0 / HIP 7.15）：**

| 运行库 | 状态 | 依据 |
| --- | --- | --- |
| `torch 2.14.1+rocm7.2` | ✅ 可用 | `torch.cuda.is_available()=True`，`arch_list` 含 `gfx1151`；YOLOv8n 640 约 3–5 ms/帧（≈190 img/s） |
| `torch 2.13.0+rocm7.1` | ❌ 不可用 | 首次 `hipMalloc` 即段错误（ROCm 7.1 wheel 与 gfx1151 组合的已知问题） |
| `onnxruntime-rocm 1.22.2` | ❌ 本机不适用 | 内核只覆盖到 gfx110x/gfx120x，跑第一层即 `hipErrorInvalidDeviceFunction`；用 `HSA_OVERRIDE_GFX_VERSION=11.0.0` 顶成 gfx1100 又在 rocBLAS 失败——本机 rocBLAS 只带 `gfx1151` 内核 |
| `onnxruntime-vitisai 1.30.0` | ✅ NPU 可用 | `VitisAIExecutionProvider`，见 3.2 |

所以本机 GPU 推理走 **Yolo-PyTorch（ROCm）**，ONNX Runtime 保留 NPU + CPU。
界面上 OnnxRuntime 的 `AMD GPU (ROCm)` 显示为
“本机不适用：onnxruntime-rocm 未包含 gfx1151 内核”，而不是“未安装”，
避免运维反复重装一个装了也用不了的包。

### 3.1.1 ROCm 版 PyTorch 的安装位置

Ryzen AI 的 onnxruntime 轮子把 CPU 版 torch 固定在同一套 site-packages 里，
两个构建不能共存。ROCm torch 因此装在项目内的独立目录，不进 venv：

```
<项目>/.runtime/rocm-torch/          # torch 2.14.1+rocm7.2 + torchvision 0.29.1
<项目>/.runtime/wheels/              # 离线轮子，便于同型号机器复制安装
```

加载顺序由两处保证（NVIDIA 机器上目录不存在，逻辑自动跳过）：

- `framework/settings.py` 启动时把 `.runtime/rocm-torch` 插到 `sys.path[0]`；
- `deploy/ubuntu/run.sh` 把它放到 `PYTHONPATH` 最前，分析子进程一并继承。

重新安装（离线轮子）：

```bash
.venv/bin/pip install --no-deps --target .runtime/rocm-torch \
  .runtime/wheels/torch-2.14.1+rocm7.2-cp312-cp312-manylinux_2_28_x86_64.whl \
  .runtime/wheels/torchvision-0.29.1+rocm7.2-cp312-cp312-manylinux_2_28_x86_64.whl
```

自检：

```bash
PYTHONPATH=$PWD/.runtime/rocm-torch .venv/bin/python -c \
  "import torch; print(torch.__version__, torch.version.hip, torch.cuda.get_device_name(0))"
```

> 注意：`requirements-linux.txt` 里固定的是 `onnxruntime-gpu`（CUDA 构建）
> 和一组 `nvidia-*` 包，它们面向 NVIDIA 平台。AMD 机型应跳过这些包，
> 改用 AMD 提供的 onnxruntime（含 ROCM/MIGraphX/RyzenAI provider），
> 否则会出现“ORT 已安装，但列表里没有 ROCm provider”的状态。

Radeon 8060S 属于 gfx1151。选 wheel 时认准 `arch_list` 里含 `gfx1151`，
而不是只看 ROCm 大版本号——本机 `/opt/rocm` 是 10.0，7.2 的 wheel 一样能跑，
因为 wheel 自带一套 ROCm 用户态库。

### 3.2 NPU（XDNA / VitisAI）

需要三样东西同时存在：

1. 内核驱动：`amdxdna`，对应 `/sys/class/accel/accel0` 与 `/dev/accel/accel0`；
2. XRT 用户态驱动：`libxrt_driver_xdna.so`；
3. ONNX Runtime NPU EP：新版为 `libryzenai_provider.so`，旧版为
   `libvitisai_provider.so`，两者都需要 `vaip_config.json`。

配置文件默认查找顺序：

```
<项目>/.runtime/vaip_config.json
<项目>/static/upload/vaip_config.json
/opt/ryzen_ai/vaip_config.json
/opt/ryzen_ai*/**/vaip_config.json
/usr/share/ryzen_ai/vaip_config.json
```

也可以用环境变量显式指定：

```bash
export CHAOXI_VITIS_CONFIG=/path/to/vaip_config.json
```

把 `vaip_config.json` 放到 `.runtime/vaip_config.json` 即可免改 `/opt`；
`deploy/ubuntu/run.sh` 会自动导出 `CHAOXI_VITIS_CONFIG`。

VitisAI EP 还要求可写的编译缓存目录，默认是
`<项目>/.runtime/npu_cache`，可用 `CHAOXI_NPU_CACHE_DIR` 覆盖。
首次加载模型会触发离线编译（YOLO11n 级别通常 10 分钟以上），
编译产物落在该目录，重启后可直接复用。

缺配置文件时，系统不会让推理加载失败，而是记录一条警告并回退 CPU。

## 4. 在界面中配置

1. 打开「小模型」页，添加或编辑模型；
2. 「推理引擎」选 `OnnxRuntime`；
3. 「推理设备」选 `AMD GPU (ROCm)` 或 `NPU (AMD XDNA)`；
4. 保存后启动一次模型测试，确认实际 provider。

状态接口会返回 `requested_device` 与 `providers`。若二者不一致，
说明请求的加速器没有生效，日志里会有一条明确的回退警告。

### 4.1 设备下拉的厂商门控

设备列表同时服务 NVIDIA 与 AMD 机器，接口为每个选项返回
`vendor`（`nvidia` / `amd` / `intel` / `microsoft` / `any`）和
`selectable`。前端与后端都会做门控：

- AMD 机器：CUDA、TensorRT 灰显且不可选；
- NVIDIA 机器：ROCm、MIGraphX、NPU (AMD XDNA) 灰显且不可选；
- Intel 机器：NVIDIA / AMD 选项灰显，OpenVINO GPU/NPU 保持可选；
- 未检测到任何加速器：保留全部选项（便于先装运行时）；
- DirectML 仅 Windows 可选。

同一厂商但运行时不可用时同样灰显，例如缺 `onnxruntime` 的 ROCm/
MIGraphX 插件、缺 ROCm 版 PyTorch、缺 `vaip_config.json`。因此 AMD
机器上常见的结果是：OnnxRuntime 只可选 `CPU` 与 `NPU (AMD XDNA)`，
Yolo-PyTorch 可选 `CPU` 与 `AMD GPU (ROCm)`。

历史数据兼容：ROCm 版 PyTorch 把 HIP 设备暴露成 `cuda`，所以旧的
`device=cuda` 模型在 AMD 机器上本来就是跑在 AMD GPU 上。列表里显示为
`AMD GPU (ROCm)` 而不是打了个 ⚠；编辑保存时后端会把它改写成 `rocm`，
不会因为“跨厂商”被拦下。OnnxRuntime 的 `cuda` 不在此列——它真的没有
可用的 CUDA/ROCM EP，仍会被拒绝并提示原因。

保存接口会再次校验，直接调用 API 写入跨厂商设备也会被拒绝。

「视频管理 → 分析解码器」同样按 FFmpeg 能力探测结果禁用不可用的
`FFmpeg CUDA` / `FFmpeg VAAPI` 选项；AMD 机器上只保留 VAAPI（或自动）。

### 4.2 占用率

**先记住一件事：`gpu_busy_percent` 不是解码占用。** 本机 `amdgpu`
暴露两个计数器（两处都读了，首页分开显示）：

| 计数器 | 含义 | 解码 50 路 2K 时 |
| --- | --- | --- |
| `gpu_busy_percent` → 首页「计算引擎」 | GFX / CU 计算引擎 | 只有 **2%** |
| `vcn_busy_percent` → 首页「视频解码引擎 VCN」 | VCN 固定功能解码器 | **77–85%** |

只看前者会把解码负载低估一个数量级。`/index/openLoad` 的
`accelerators.gpu` 同时返回 `gfx_util_percent` 和 `vcn_util_percent`。

- GPU：`rocm-smi`（AMD）/ `nvidia-smi`（NVIDIA），首页「显卡」卡片。
  iGPU 的显存分两块，两块都显示：`VRAM` 是 BIOS 划走的专用显存
  （本机 2 GB，常年接近占满，属正常），`GTT` 是 GPU 可用的系统内存
  （本机 115 GB）。推理实际吃的是 GTT，所以卡片形如
  `3% / 1.93GB / 2.00GB / GTT 24.93GB/115.00GB`。
- NPU：`amdxdna` 驱动与 XRT **不提供占用率百分比**，因此首页显示
  `xrt-smi examine -r aie-partitions` 的真实活动：硬件上下文数、
  占用进程数、命令提交速率；`util_percent` 保持 `null`，不会伪造 0%。

首页另有两张归属卡片（`/index/openLoad`），解决「百分比看不出是谁的」：

- **视频解码**：每路显示 昵称 / 分辨率 / 实际解码器 / 取帧与分析帧率，
  一眼能看出哪路在硬解、哪路退到了软件解码；
- **模型推理**：每个模型显示 引擎 / 设备 / 绑定的流数量，以及 worker 与队列积压。

配套的卡片文案也按「谁的数字」重写：GPU 卡写 `GPU · Radeon 8060S`，
下面分三行是 `温度`、`专用显存`、`GTT`；NPU 卡写 `NPU · XDNA (Ryzen AI)`，
并单列「当前使用者」（本机是 halogen 容器，占 10 个上下文）。

### 4.3 推理实测（YOLO11n 640，同一张零图，热身后 50 次）

| 后端 | p50 | 说明 |
| --- | --- | --- |
| GPU（ROCm fp16） | 7.2 ms | 含 Python 调用开销；纯前向约 3–5 ms |
| **NPU（VitisAI a8w8，2026-11-24 实测）** | **18.5 ms / 54 fps** | 独占 NPU，输出 (1,84,8400) 正确 |
| NPU（VitisAI，FP32/FP16 模型） | 12.9 ms | **假加速**：整图切回 CPU，与纯 CPU 13.1 ms 无差别 |
| CPU（ORT，32 线程） | 12.9–18 ms | 与 NPU 同量级，但吃掉十几个核 |

历史隔离测试（halogen 空闲时）：`yolov8n` NPU 8.15 ms（123 fps）、
`yolov8s` 11.99 ms（83 fps）、`yolov8m` 21.2 ms（47 fps）；
GPU 侧 `yolov8n` 5.24 ms（191 fps）、`yolov8s` batch=4 达 398 fps。
NPU 单独编译一次约 9–12 分钟，缓存后加载 1–3 秒。

### 4.3.1 让 NPU 真正可用的三个前提（2026-11-24 已验证）

踩完全部坑之后，NPU 要在本机跑实只需三件事，缺一即**静默回退 CPU**：

| 前提 | 缺了会怎样 | 做法 |
| --- | --- | --- |
| 模型是 **a8w8 量化图** | 574 个节点全切 CPU，provider 列表却仍显示 VitisAI | `tools/quantize_npu.py`（quark `A8W8_QCONFIG`） |
| 图里没有**多输出 `Split`** | VitisAI 直接 `Check failed: only support single output` 崩进程 | 脚本自动改写成等价的 `Slice` |
| 有 **`XILINX_XRT` 环境变量** | 日志 `XRT is not installed ... generates model binaries only`，推理抛 `DequantizeLinear ... must contain a constructed tensor` | `run.sh` 自动导出本机 XRT 2.26.89 路径 |

注意第二条容易漏：**FP32 和 FP16 都上不了 NPU**，我实测过手工转 FP16 权重，
依然是 574 节点全 CPU。而第三条最隐蔽——库在 `LD_LIBRARY_PATH` 里不够，
VitisAI 是通过 `XILINX_XRT` 变量判断运行时可用的。

实测结果（服务进程内，非手工脚本）：

```
/analysis/openStatus → placements 3 个，全部 providers=[VitisAI, CPU]，provider_fallbacks=无
/index/openLoad      → ok_total 92 → 110 → 128 持续增长，backlog 0
xrt-smi aie-partitions → 3 个 HW context，累计 450 次提交、741 个帧事件
推理 worker CPU      → 0.00 核（证明没有偷偷跑 CPU）
```

量化工具链：`amd-quark 0.13` 已装入 `~/.venv-rai`（依赖 joblib/scipy/onnxscript/
onnxslim/ninja 一并补齐）。注意 VitisAI 自带 `mepTable` 里已有 34 个预编译 YOLO
（person/hand/face 的 v8n/s/m、worldv2 系列），命中可省掉首次编译。

## 5. 视频解码

AMD 平台走 VAAPI，不走 NVDEC。`auto` 模式现在会在
`analysisVaapiDevice` 为空时自动使用 `/dev/dri/renderD128`。
也可以在「启动配置 → VAAPI 渲染节点」里显式填写；配置的节点不存在时
会重新自动探测，不会被当作可用设备。

验证：

```bash
ffmpeg -hide_banner -hwaccels | grep vaapi
ffmpeg -hide_banner -decoders | grep h264_v4l2m2m
```

或在「视频管理 → 编辑摄像头 → 分析解码器 → 检测能力」中查看。
AMD 显卡在控制台显示为 `AMD` 标签，并带实时 GPU 占用、显存和温度。

### 5.1 解码实测（2026-11-23，本机 32 线程 + Radeon 8060S / VCN）

按现场两路流实测每路 CPU 开销（原生 25fps，`-f null` 纯解码）：

| 流 | 软件解码（CPU） | VAAPI（GPU） |
| --- | --- | --- |
| HEVC 1920×1080@25 | 0.11 核（11%） | 0.014 核（1.4%） |
| H.264 2560×1920@25 | 0.18 核（18%） | 0.011 核（1.1%） |

吞吐上限（本地文件循环解码，无网络影响）：

| 场景 | 单路 | 饱和吞吐 | CPU 占用 |
| --- | --- | --- | --- |
| 1080p HEVC 软件解码 | 2138 fps | ~3600 fps（4 路） | 10.6 → 25.6 核 |
| 1080p HEVC VAAPI | 1085 fps | ~2100 fps（8–16 路） | 1.4 → 4.3 核 |
| 2560×1920 H.264 VAAPI | 37.6 fps（现场流）/ 100 fps（测试片） | 线性叠加（8 路仍 301 fps） | ≈0 |
| 2560×1920 H.264 软件 | 1029 fps | ~2500 fps（4 路） | 7.1 → 24.6 核 |

### 5.1.1 50 路并发实测（2026-11-24，真实 RTSP 流）

用现场两路真实流交替接入（HEVC 1080p25 + H.264 2560×1920@25，均走
VAAPI），**50 路全部建连、ZLM 零拒绝**：

| 场景 | 每路 fps | 聚合 | CPU | VCN | GFX | 错误 |
| --- | --- | --- | --- | --- | --- | --- |
| 1080p × 50，满速解码 | 25.4 | 1270 fps | 3.2 核（10%） | 66% | 2.3% | 0 |
| 1080p × 50，分析链路（2fps 抽帧） | 1.9 | 95 fps | 1.7 核（5%） | — | 4.2% | 0 |
| **2K × 50，满速解码** | **25.6**（50 路一致） | **1281 fps** | 2.1 核（7%） | **77–85%** | 2.1% | 0 |
| **2K × 50，分析链路（2fps 抽帧）** | 1.9 | 96 fps | 1.9 核（6%） | — | 4.4% | 0 |

天花板判别（2K 2560×1920@25）：

| 路数 | 每路 fps | 结论 |
| --- | --- | --- |
| 50 | 25.6（零丢帧） | 稳，VCN 约 85% |
| 60 | 22.3–25.2（已在边缘） | VCN 100%，接近极限 |
| 80（RTSP 扇出） | 19.4，单路 673–765 帧不齐 | 超载 |
| 80（本地文件 `-re`，绕开 ZLM） | 18.7 | 与 RTSP 版一致 → **瓶颈是 VCN，不是 ZLM/网络** |

内核日志确认硬件 IP 块：`vcn_v4_0_5` + `jpeg_v4_0_5`，即 Radeon 8060S
（gfx1151）的视频编解码单元。VCN 空闲基线约 10%。

结论：

- **1080p 及以下交给 VAAPI**：每路 1.4% 单核，理论上百路量级才碰到 VCN 上限；
- **2K（2560×1920@25）单路解码充裕，但聚合成瓶颈**：整机 VCN 约
  1500 fps，折合 60 路 25fps；**50 路已用掉 85% VCN**，若还要预览、
  回放、录像转封装（同样吃 VCN），建议降到 45–48 路；
- 超载表现不是报错，而是**每路帧率一起下降**（80 路时 19fps），
  单路 `drop_frames` 仍为 0，所以只看错误日志不会发现过载；
- 业务实际配置是「VAAPI 解码 → GPU 侧 select 抽帧 → 只把分析用的帧
  hwdownload 回 CPU」，所以两路在跑时 ffmpeg 各自只占 1–2% 单核。

## 6. 当前验证边界

本分支已在 Ryzen AI MAX+ 395 机器上实测：

- CPU 型号、Radeon 8060S 设备 ID（`gfx1151`）、`amdxdna` 驱动识别；
- `rocm-smi` 实时占用/显存(GTT)/温度读取，首页卡片与设备下拉共用；
- `torch 2.14.1+rocm7.2`：`cuda` 可用，YOLOv8n/YOLO11n 640 约 3–5 ms/帧；
- 服务实跑：两路相机 2/2 healthy，3 个推理 worker，`rocm-smi --showpids`
  能看到两个 python 进程占用 GPU；告警链路正常写入；
- `onnxruntime-rocm` 在 gfx1151 上不可用的结论（`hipErrorInvalidDeviceFunction`
  + rocBLAS 只有 gfx1151 内核），界面按“本机不适用”呈现；
- `onnxruntime-vitisai 1.30.0`：`VitisAIExecutionProvider` 可用，NPU 遥测可读；
- FFmpeg VAAPI 与 V4L2 解码器存在性；
- provider 映射、厂商门控与不可用时的 CPU 降级逻辑（28 个单元测试）。

尚未验证：

- 真实 VitisAI EP 的 NPU 推理吞吐（首次编译约 10 分钟，需单独安排）；
- 多模型并发下的 NPU 上下文与调度。
