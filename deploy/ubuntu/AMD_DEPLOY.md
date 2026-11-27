# AMD Ryzen AI MAX+ 395 部署与适配说明

本文记录把本项目适配到 **AMD Ryzen AI MAX+ 395（Radeon 8060S / gfx1151 + XDNA NPU）**
的完整过程、验证数据与已知边界。硬件相关的实现细节见仓库根目录 `AMD_MAX395.md`。

- 目标机：Ryzen AI MAX+ 395，32 线程，128 GB 统一内存
- 系统：Ubuntu，内核 7.0.x
- 分支：`MAX395`

## 1. 与 NVIDIA 机器的差异一览

| 能力 | NVIDIA 机器 | 本机（AMD） | 系统如何选择 |
| --- | --- | --- | --- |
| 视频硬解 | NVDEC | **VAAPI（VCN）** | `auto` 自动探测，优先 NVDEC，其次 VAAPI，都没有才软解 |
| GPU 推理 | CUDA / TensorRT | **ROCm（HIP 暴露为 `cuda`）** | `Yolo-PyTorch` + `AMD GPU (ROCm)` |
| NPU 推理 | 无 | **VitisAI（a8w8 量化模型）** | `OnnxRuntime` + `NPU (AMD XDNA)` |
| 通用 CPU 推理 | ORT CPU | 同 | 任意引擎 + `CPU` |

界面上 NVIDIA 专用选项（CUDA / TensorRT / DirectML）在 AMD 机器上会**灰显并写明原因**，
不会被误选后静默回退。相关逻辑在 `app/analysis/engines/factory.py::_apply_vendor_gate`。

## 2. 安装

### 2.1 主程序

```bash
chmod +x deploy/ubuntu/setup.sh deploy/ubuntu/run.sh
./deploy/ubuntu/setup.sh
```

主程序依赖见 `requirements-linux.txt`。

### 2.2 AMD 专用运行时

AMD 机器不能直接套用 `requirements-linux.txt` 里的 `onnxruntime-gpu`（CUDA 版）。
三套运行时必须分开装：

```bash
# ① ROCm 版 PyTorch：装到项目内，避免污染主 venv
pip install --target .runtime/rocm-torch -r requirements-amd.txt   # 取 torch/torchvision 两行

# ② VitisAI 版 ONNX Runtime：装到独立 venv（与 ROCm EP 同名冲突，不能共存）
python3 -m venv ~/.venv-rai
~/.venv-rai/bin/pip install onnxruntime-vitisai==1.30.0

# ③ quark 量化器：装到同一个 venv，才有完整的 ORT 依赖
~/.venv-rai/bin/pip install amd-quark==0.13 joblib scipy sentencepiece \
    onnxscript "onnxslim>=0.1.84" plotly ninja
```

> **注意**：`amd-quark` 的依赖声明不全，只装它会在 `import quark` 阶段报
> `ModuleNotFoundError`。上面这串是实测补齐的最小集合。

`run.sh` 会自动完成路径注入，无需手工 source：

- `.runtime/rocm-torch` → `PYTHONPATH` 首位
- `~/.venv-rai/lib/python3.12/site-packages` → `PYTHONPATH`
- `~/.venv-rai/onnxruntime/lib`、`~/.venv-rai/lib` → `LD_LIBRARY_PATH`（缺了 `libdyn_dispatch_core.so` 会静默回退 CPU）
- **`XILINX_XRT`** → 指向本机 XRT 安装根（见 §3.1，这一项最容易漏）

### 2.3 自检

```bash
./deploy/ubuntu/check_amd_runtime.sh
```

会逐项报告 GPU 架构、VAAPI、ROCm torch、VitisAI provider、XRT、NPU 设备节点。
装好后应看到 `GPU 架构: gfx1151`。

## 3. NPU 使用的三个硬前提

这是本次适配最主要的发现。**缺任意一条，NPU 都会静默回退到 CPU**，
而且 `session.get_providers()` 仍然显示 `VitisAIExecutionProvider`，从表面看像是成功了。

| # | 前提 | 缺了会怎样 | 解决办法 |
| --- | --- | --- | --- |
| 1 | 模型是 **a8w8 量化图** | 整图 574 个节点切回 CPU，延迟与纯 CPU 相同（~13 ms） | `tools/quantize_npu.py` |
| 2 | 图里没有**多输出 `Split`** | VitisAI 直接 `Check failed: only support single output` **崩溃** | 量化脚本自动改写为等价 `Slice` |
| 3 | 环境变量 **`XILINX_XRT`** | 日志 `XRT is not installed ... generates model binaries only`，推理抛 `DequantizeLinear ... must contain a constructed tensor` | `run.sh` 自动导出 |

关于第 1 条：**FP16 也不行**。实测把权重手工转成 FP16 后，仍是 574 节点全 CPU。
VitisAI 只接受量化图（QDQ 结构，激活/权重 INT8）。

关于第 3 条：库放进 `LD_LIBRARY_PATH` **不够**。VitisAI EP 是通过 `XILINX_XRT`
这个环境变量判断 XRT 运行时可用的；变量缺失时它会退化成"只生成 model binary"模式。

## 4. 模型量化

```bash
XRT=~/yolo/_local/xrt/opt/xilinx/xrt
XILINX_XRT=$XRT \
LD_LIBRARY_PATH=$XRT/lib:$(ls -d ~/.venv-rai/onnxruntime/lib):$HOME/.venv-rai/lib \
PYTHONPATH=~/.venv-rai/lib/python3.12/site-packages:$XRT/python \
~/.venv-rai/bin/python tools/quantize_npu.py \
    static/upload/weight/20260705205352_yolo11n.onnx \
    static/upload/weight/npu_yolo11n_a8w8.onnx
```

脚本做三件事：

1. 把多输出 `Split` 改写为逐段 `Slice`（等价变换，值不变）
2. 去重节点名（部分量化配置会生成重名节点导致 `Load model failed`）
3. 用 quark `A8W8_QCONFIG` 做静态量化（默认 20 张随机校准样本）

> 校准集用随机数据只是为了打通链路。**生产模型请换成真实场景帧**，
> 否则检测精度会掉。`tools/quantize_npu.py` 的 `build_reader` 可替换为读取图片目录。

### 4.1 仓库内的量化模型

| 文件 | 说明 |
| --- | --- |
| `static/upload/weight/npu_yolo11n_a8w8.onnx` | YOLO11n COCO 80 类，a8w8，3.1 MB（原 FP32 为 10.7 MB） |

数据库里对应条目：「YOLO11n COCO 80类检测 (NPU a8w8)」，引擎 `onnxruntime`、设备 `npu`。
在「小模型管理」里可直接选用，设备下拉会显示 `NPU (AMD XDNA)`。

### 4.2 预编译缓存可以省掉首次编译

VitisAI 自带的 `vaip_config.json` 里 `mepTable` 已收录 **34 个预编译 YOLO**
（person / hand / face 的 v8n/s/m、worldv2 系列）。若模型结构能与其中条目匹配，
首次加载无需等 9–12 分钟离线编译。未命中时会自动在线编译并写入 `.runtime/npu_cache`。

## 5. 实测数据

### 5.1 视频硬解（VAAPI / VCN）

| 场景 | 并发 | 每路 fps | 聚合 | CPU | VCN |
| --- | --- | --- | --- | --- | --- |
| 1080p25 | 50 | 25.4 | 1270 fps | 3.2 核（10%） | 66% |
| 2K 2560×1920@25 | 50 | 25.6（零丢帧） | 1281 fps | 2.1 核（7%） | 77–85% |
| 2K 2560×1920@25 | 60 | 22.3–25.2 | 1337 fps | 3.1 核 | 83–100%（极限） |
| 2K 2560×1920@25 | 80 | 19.4（超载） | 1554 fps | — | 打满 |

80 路用本地文件 `-re` 绕开 ZLM 重测，结果一致（18.7 fps/路），
说明**瓶颈是 VCN 解码器本身**，不是分发或网络。

**重要**：`gpu_busy_percent` 只统计 GFX 计算引擎，不统计 VCN。
50 路 2K 解码时 `gpu_busy_percent` 只有 2%，而 `vcn_busy_percent` 是 85%。
首页已分开显示「计算引擎」与「视频解码引擎 VCN」，避免误判。

### 5.2 推理

| 后端 | p50 | 备注 |
| --- | --- | --- |
| GPU（ROCm fp16） | 7.2 ms | 含 Python 开销，纯前向 3–5 ms |
| **NPU（a8w8，独占）** | **18.5 ms / 54 fps** | 输出 `(1,84,8400)` 正确 |
| NPU（FP32/FP16 模型） | 12.9 ms | **假加速**，实际跑 CPU |
| CPU（ORT 32 线程） | 12.9–18 ms | 吃掉十几个核 |

NPU 跑实后，推理 worker 的 CPU 占用为 **0.00 核**；`xrt-smi` 显示 3 个硬件上下文
持续累计提交与帧事件。这两条是判断"是否真在 NPU 上跑"的可靠依据。

## 6. 容量建议

| 场景 | 建议路数 | 依据 |
| --- | --- | --- |
| 1080p 接入 + 2fps 分析 | 60–80 路 | VCN 约 66%，CPU 余量大 |
| 2K 2560×1920 接入 | **45–48 路**（要预览/录像则更低） | 50 路已占 85% VCN |
| 推理容量 | 与解码独立 | VCN 与 GFX 是两套硬件，互不抢 |

解码与识别不互相挤占：VCN 做解码、GFX 做推理、NPU 做第三条独立通道。

## 7. 已知边界

- `onnxruntime-rocm` 的预编译包**不含 gfx1151 内核**，RTX 类 GPU EP 在本机不可用。
  GPU 推理统一走 `Yolo-PyTorch (ROCm)`；界面已把 ORT 的 ROCm 选项灰显并注明原因。
- OpenVINO 的 GPU/NPU 插件只支持 Intel 硬件，本机仅 CPU 可用，界面同样灰显。
- NPU 的占用率百分比驱动未提供（`xrt-smi` 无此字段），首页显示硬件上下文数、
  进程数与提交速率，`util_percent` 保持 `null` 而非伪造 0%。
- 降级链是**单级**：请求的加速器不可用时直接落 CPU，不做 NPU→GPU 的跨设备回退。
  原因见 `AMD_MAX395.md`（跨设备需要不同权重格式与不同引擎，静默切换无法排查）。

## 8. 排错速查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 选了 NPU 但实际跑 CPU | 模型未量化 / 缺 `XILINX_XRT` | 见 §3；界面「实际: CPU（未加速）」会提示 |
| `libdyn_dispatch_core.so` 找不到 | 缺 `~/.venv-rai` 库路径 | 用 `./deploy/ubuntu/run.sh` 启动 |
| `XRT is not installed` | 未设 `XILINX_XRT` | 同上，或手工 export |
| `only support single output` | 图里有多输出 `Split` | 用 `tools/quantize_npu.py` 重新量化 |
| `Duplicate definition of name` | 量化器生成重名节点 | 脚本已自动去重 |
| `hipErrorInvalidDeviceFunction` | ORT ROCm EP 无 gfx1151 内核 | 改用 `Yolo-PyTorch (ROCm)` |
