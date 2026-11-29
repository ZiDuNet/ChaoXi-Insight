# 潮汐明鉴：实时监控底层改造

## 目标与取舍

AI 服务器直连现场摄像头，按每路配置持续检测并提供可复核的报警。摄像头数、检测项数、模型数都是变量；50 路是容量验收点，不是配置上限，更不是任意组合都能达到的性能承诺。当前不引入 Paddle、训练平台或 Web 重写。

单机先保留 Django 和 ZLMediaKit。新架构分清四个职责：媒体接入与帧交付、检测计划与推理调度、跟踪和规则、报警证据和投递。这些职责不等于四个微服务。先让契约独立，再按性能和故障隔离需要拆进程；多机时优先把同一摄像头的媒体和分析放在同节点。

## 第一轮：已实现

- **按布控取样**：用现有 `detect_frames / detect_interval_sec` 编译区域布控频率；同区域仍共享该频率。当前帧只跑到期布控依赖的模型，同一个模型配置的结果可供多个规则使用。没有绑定到规则的旧检测器保留运动触发的行为。配置更新在分析循环的帧边界生效。
- **一帧一次传输**：共享进程模式下，一张帧只缩放、编码及传输一次；worker 解码一次，执行该帧模型组，各模型独立返回。完全一致的执行配置共享 worker 内引擎和帧内前向；阈值、后端、尺寸、标签或模型文件不同不强行合并。这不是跨摄像头张量合批。
- **按时效处理**：共享模式的推理截止时间默认 2 秒，从本地取得帧计算；不阻塞等待队列腾空，不执行已过期帧，也不接受过期回包。有结果的模型照常执行自己的规则，超时不是“没发现目标”；缺观察时不累计离岗时间或用旧位置推断越线。未命中的区域观察、丢失的采样周期、模型状态和失败计数可通过状态接口诊断。
- **告警正确性**：轨迹携带模型来源；同一路的不同规则不再使用全局“一次只报一条”限流；区域、目标和规则分别维护去重。离岗事件接入原有写库。截图仍沿用原路径同步写入；同帧多事件使用不同文件名。
- **CPU 线程预算**：共享 worker 中的 ONNX Runtime 会话默认每会话 2 个 intra-op 线程，并关闭空闲自旋。`analysisOrtIntraOpThreads` 和 `analysisInferenceDeadlineSec` 在 `config.json` 中可配置，修改后重启应用。不要把延长截止时间或调大 worker 数当成解决过载的默认办法。
- **媒体可观察性**：取帧器统一处理重连和开流/读流超时，暴露源帧率、分辨率与成功 `grab()` 数。`decode_fps` 沿用旧 API 名称，实际是交付帧率；源抓取计数也不是硬件解码器的独立计量。

**当前仍有共享 FIFO**：一个 worker 一次执行一张帧的模型组，组内模型依次执行，组间并行；同一个模型仍可能在两个 worker 各驻留一份。这轮没有实现跨流合批、模型放置、显存准入或故障自动重放。状态字段不是长期指标存储，累计计数可能随管线重建或重载归零。

## 本机基准与边界

宿主机 x86-64、i7-11700。单模型 CPU 微基准用 YOLO11n ONNX、2 worker、8 个请求源、40 个突发请求。运行时默认线程策略与每会话 2 线程对照：**15.43 → 38.38 请求/秒**；请求完成时间 P95 **2554 → 1022 ms**。这是短时合成压测，不包括 RTSP 和报警，也不代表其它硬件有相同收益。

固定节奏短测采用 YOLO11n ONNX / YOLO11n OpenVINO / D-FINE-n ONNX 三套执行配置，各路绑定两套，目标分别为 1 fps 和 0.5 fps；2 worker，2 秒帧预算，起始同时发请求。

| 模拟路数 | 持续时间 | 成功模型结果 | 超时模型结果 | 帧传输到收齐/超时 P95 |
|---:|---:|---:|---:|---:|
| 10 | 12 s | 180 | 0 | 1407 ms |
| 25 | 12 s | 308 | 53 | 2000 ms |
| 50 | 12 s | 237 | 419 | 2000 ms |

25、50 路对该负载已过载。此处是同一图像模拟摄像头，不含媒体解码、跟踪、告警 IO 和精度验收；P95 包含冷启动和超时截断，**不能当作生产端到端延迟或容量评级**。

```bash
.venv/bin/python manage.py test app.tests -v 1
.venv/bin/python bench_inference_dispatcher.py --workers 2 --ort-threads 0 --requests 40 --streams 8
.venv/bin/python bench_inference_dispatcher.py --workers 2 --ort-threads 2 --requests 40 --streams 8
.venv/bin/python bench_camera_schedule.py --streams 10 --models-per-stream 2 --fps 1 --duration 60
```

## T1000 GPU 实测与后台设置

后台“小模型管理 → 编辑 → 推理设备”按模型配置。NVIDIA T1000 选 `OnnxRuntime + CUDA (GPU)`；CPU 对照时选 `OnnxRuntime + CPU`。同一台机器可以混用。改完如果摄像头已在分析，去布控的引擎管理重启该模型，或停止再启动相关摄像头分析；区域布控引用的模型不一定会随保存立即热更。

本机 ONNX Runtime 1.30.0 对 YOLO11n 和 D-FINE-n 各做一次 profiling，分别记录到 239 和 744 个 CUDA provider 算子执行事件；并检查压测 worker 日志均加载了 `CUDAExecutionProvider`。OpenVINO 在本机只发现 CPU，菜单的 `GPU` 指 Intel 图形设备，不是 NVIDIA CUDA；现有 OpenVINO 路径可能回退 CPU。设备配置值不能当成实际执行证明。

同机、两 worker、120 个突发 YOLO11n ONNX 请求：CPU **38.16 req/s**，T1000 CUDA **83.16 req/s**（**2.18 倍**），P95 请求完成时间为 **3020 / 1397 ms**，包含排队。

| 模拟路数 | CPU 成功 / 超时 | CUDA 成功 / 超时 | CUDA 帧等待 P95 |
|---:|---:|---:|---:|
| 10 | 180 / 0 | 180 / 0 | 1105 ms |
| 25 | 395 / 1 | 450 / 0 | 1254 ms |
| 50 | 212 / 438 | 818 / 24 | 1554 ms |

上表是 YOLO11n + D-FINE-n 两个 ONNX 模型，各路目标分别为 1 fps / 0.5 fps（交错绑定），12 秒短测含冷启动，2 秒截止时间。未提交的采样周期不计作超时；50 路 CUDA 仍跳过 44 个采样周期。

同配置单独复测 50 路 CUDA 30 秒：成功 1945 次、超时 30 次、跳过 261 个模型采样周期，帧等待 P95 为 1569 ms。30 次超时均对应前 5 秒发出的请求；后 25 秒无超时，但仍跳过 246 个采样周期。不能把无超时当作所有检测频率都达标，也不能仅凭这次分窗认定超时由冷启动造成。测试使用同一静态图像模拟各路，不含 RTSP 解码、告警 IO 或准确率评估。此轮未修改后台模型设备，也未启停实际监控。

在 Ubuntu 上，`deploy/ubuntu/run.sh` 已为服务加入虚拟环境的 CUDA/cuDNN 库目录。独立复测可用：

```bash
CUDA_LIB="$PWD/.venv/lib/$(.venv/bin/python -c 'import sys; print(f"python{sys.version_info.major}.{sys.version_info.minor}")')/site-packages/nvidia"
export LD_LIBRARY_PATH="$CUDA_LIB/cu13/lib:$CUDA_LIB/cudnn/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
.venv/bin/python bench_inference_dispatcher.py --device cuda --workers 2 --requests 120 --streams 8
.venv/bin/python bench_camera_schedule.py --device cpu --onnx-only --streams 25 --models-per-stream 2 --fps 1 --duration 12
.venv/bin/python bench_camera_schedule.py --device cuda --streams 25 --models-per-stream 2 --fps 1 --duration 12
.venv/bin/python bench_camera_schedule.py --device cuda --workers 2 --streams 50 --models-per-stream 2 --fps 1 --duration 30
```

## 下一阶段：按验收顺序推进

| 工程阶段 | 设计与改造范围 | 放行条件 |
|---|---|---|
| 1. 媒体基线、现场回放 | 继续复用 ZLM：每个实际码流一个上游会话；录像主流与分析子流可以各取一路。接入配置分开保存协议/主子流、源 FPS/编码/分辨率和模型输入尺寸。用相同录像比较子流、软件与硬件解码；实测真实解码帧数，不能以交付帧数冒充解码吞吐。 | 10 路混合录像，包含短事件、静止事件、小目标和断流；检测覆盖不回退，记录解码、排队、推理、报警各阶段时间。 |
| 2. 模型运行服务与准入 | 计划由检测需求映射到可用模型解；按模型版本、后端、输入形状与精度做兼容队列。调度器按到期时间和流配额发任务，基于设备与显存预算放置模型；初始只测单设备单驻留服务，热点再扩副本。合批必须有产物和后端支持；单帧模型继续 batch=1。不要把网络或驻留控制做进帧热路径。 | 负载明确：逐模型图像/秒、观察频率、超时率、尾延迟和内存峰值。每个 SLO 单独验收，不足时拒绝超容量配置或显式标记覆盖缺口，不自动降监控频率。 |
| 3. 报警与复核解耦 | 实时规则产候选和对应帧时间；证据异步、关联录像与帧；本地持久队列、幂等事件 ID、提交确认和重试。LLM/VLM 使用独立资源预算与队列；按业务规则处理 `pending`、`verified`、`rejected`、`unverified`，不能把服务超时当模型否决。 | 注入复核挂起、磁盘写慢和重启；识别吞吐不被阻塞，已持久接收的告警可恢复。验证同一时刻多规则报警、证据一致性和回放。 |
| 4. 容量扩展、生产部署 | 在 10 路基线通过后跑 25/50/更高阶梯和长稳；在 GB10、x86、AMD、ARM 上分别登记真实后端能力。拆开 Django 与运行态所有权后，再扩大 Web worker。多机在控制面保留节点归属、租约和计划版本，通过 IPC/节点 RPC 传配置和事件，默认不跨节点搬原始帧。 | 冷启动、并发重连、模型切换、数据面故障隔离；按摄像头灰度和可回退。这些通过后再给出具体机型的容量承诺。 |

任意混合部署的推理需求由 `Σ(各唯一执行配置的实际输入帧率)` 决定，同时受媒体解码、预处理、输出追踪和证据 IO 约束。业务的 5 项检测用一个模型还是 5 个模型，由实际能力与准确性决定，不由 worker 数决定。
