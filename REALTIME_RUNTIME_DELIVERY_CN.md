# 潮汐明鉴：并发底层落地与验收记录

## 现在可用的链路

主码流走 ZLMediaKit，供直播和 `-c copy` 分段录像。分析默认读本机转发（不是外网域名）；可从「视频流管理」另配 RTSP 子码流、最长边和解码器。最长边只决定分析画面的缩放，**不会降低摄像头本身的码率或源解码负载**。降低源负载要选摄像头的低码率/低分辨率子码流。改动需要重启该路分析，录像仍使用主流。若需要同时观看/复用子码流，可以将分析 URL 指向已有转发地址；系统不会自动建立第二个 ZLM 代理。

配置的模型数量、每路实际使用的模型数、检测类别数和 worker 数是四个独立概念。模型级调度按唯一执行配置拆任务，流内相同配置共用一次推理。比如同帧有 8 个不同且到期的模型，两 worker 同时执行最多两个，剩下排队；可复用的已加载会话优先分配给空闲 worker。轮转、每流/全局上限以及时效共同决定是否执行。成功结果按模型先走自己的规则，没观测到的结果不当作阴性。一个模型支持 5 类时，并不因此执行 5 次。

| 选项 | 默认 | 怎么试 |
|---|---|---|
| `analysisSchedulerMode` | `frame` | 用 `model_fair` 按模型并行、按摄像头公平排队。正常退出或进程崩溃可回收；运行中的算子不能抢占。 |
| `analysisFrameTransport` | `jpeg` | 用 `shm`，同帧数据只写一次共享段；消费完成或超期后删除，不复用仍在读取的槽位。Linux 空间不足回退 JPEG。默认每路分析循环只提交一个未完成帧。 |
| `analysisDurableAlarms` | `false` | 启用后，候选图与事件提交到本地独立 SQLite 队列，再异步截图、复核、入库与发送。 |
| `analysisQueueSize` / `analysisPerStreamPending` / `analysisWorkerModelCache` | `128 / 16 / 16` | 配置在 `config.json`，也可在启动配置页修改并保存；分别约束总请求/模型等待数、每流等待模型数、每 worker 缓存会话数，不代表显存配额。 |

前三项也可在「启动配置」修改。改完重启**分析运行进程**，不是只刷新网页。仅调整推理 worker 数时应通过控制面原地轮换子进程：顶层请求/响应队列保持不变，运行中的采集与规则链路不断开；模型/规则相关配置则由 pipeline 在安全点应用。兼容路径默认保留，现有配置不自动迁移到高负载实验模式。共享调度必须同时开启多进程和共享推理。`/analysis/openStatus` 返回每路取帧/规则覆盖、调度队列、分段耗时直方图和告警队列状态；模型级调度记录 ORT 会话的实际 provider 与请求值（显示 provider 不等于所有算子都在用它）。

告警队列默认保存在 `.runtime/alarms.sqlite3`，证据保存在 `.runtime/evidence`。可通过 `CHAOXI_RUNTIME_DIR` 移到私有持久卷，目录应只允许服务账户访问。**提交成功后**可重放；队列满/数据库错误会计为 `not_committed`，不是零丢失承诺。提交路径仍有一次 JPEG 编码和本地事务；异步阶段负责画框、保存证据、远端视觉复核及数据库写入。视觉失败标记 `unverified`，不等于拒绝；明确 `rejected` 默认从告警列表/统计隐藏。混合视觉的越线**计数**还保留同步复核，避免把未复核的过线累加进去。人工审核与 AI 复核独立。关联录像取同路、覆盖事件时间的已关闭分段；没有录像或分段未关闭时不会显示链接。

可选 `CHAOXI_ALARM_WEBHOOK` 由部署环境设置。`auto` 规则在无需复核或 AI 复核通过时自动入队；`after_review` 规则等待人工确认；人工确认始终是独立动作，即使 AI 复核仍是 `pending/unverified` 也可以入队。收件方按 `Idempotency-Key` 去重，非 2xx 会重试，不跟随跳转。通知/候选各有容量限制；持续下游故障会产生积压，须监控。旧模型版本保留模型摘要和配置，回滚先验 SHA-256 再重载引用该模型的分析任务；请保留旧权重。OpenVINO 上传须同时选择 XML 和 BIN。当前回滚会重启相关任务，不是无缝切换；旧导入模型首次保存才产生版本记录。

## 生产进程边界

Web 页面上的正式布控分析不是小模型测试。`/analysis/openStart`、布控启停和区域热更新都调用 `AnalysisManager()`；只有 `/smallmodel/openTestStart` 才是上传图片/视频的 Web 内存离线测试。生产必须把正式分析放到独立进程：

```bash
./deploy/ubuntu/run.sh analysis   # pipeline、推理池、告警 outbox
./deploy/ubuntu/run.sh web       # HTTP、SIP、ZLM、录像恢复；只通过 Unix socket 代理
```

`web` 必须设置 `CHAOXI_ANALYSIS_SOCKET`；即使同时误设 `CHAOXI_RUNTIME_OWNER=1`，socket 仍优先，Web 不会创建真实 `AnalysisManager`。`all` 是开发/回退模式，会明确警告并让 Web 同时拥有分析。重启 Web 不应停止分析进程；重启分析进程会中断 pipeline，但 Web 可以继续提供管理页面。systemd 模板见 `deploy/ubuntu/chaoxi-insight-*.service`。

## 本机实测（2026-11-21）

宿主：i7-11700 / NVIDIA T1000 8 GB，两个 ORT CUDA worker，各会话 2 个 CPU intra-op 线程。模型 YOLO11n + D-FINE-n。先用虚拟摄像头比较单项改动：50 路各配置 1 + 0.5 FPS，18 秒，帧等待从本地捕获计时。

| 传输 / 调度 | 成功 / 超时 | 已记录跳过的模型采样 | 帧等待 P95 |
|---|---:|---:|---:|
| JPEG / 整帧 FIFO | 1,265 / 23 | 54 | 1,438 ms |
| JPEG / 模型轮转 | 1,206 / 20 | 106 | 1,641 ms |
| 共享内存 / 模型轮转 | 1,222 / 14 | 99 | 1,532 ms |

这组对照在后续亲和性和部分结果处理改动之前采集。表明拆模型不自动提高吞吐；同帧 JPEG 需在多个 worker 解码，调度还增加了一次交接。保留原模式以便现场回退。

真实 **RTSP 会话**：隔离 ZLM、FFmpeg，循环发布 720p H.264 15 FPS 合成片段。用 CPU 解码到 960×540，GPU 推理，模型轮转与共享内存。每个取帧线程持续读，只保留最新帧。此处 P95 是本地取到帧到结果，不是源摄像头曝光到发报警。

| 路数 | 每路模型采样 | 实测窗口 | 模型成功 / 目标 | 超时 | 帧等待 P95 |
|---:|---|---:|---:|---:|---:|
| 10 | 一个模型，1 FPS | 12 s | 120 / 120 | 0 | 697 ms |
| 25 | 一个模型，1 FPS | 12 s | 300 / 300 | 0 | 1,059 ms |
| 50 | 一个模型，1 FPS | 12 s | 600 / 600 | 0 | 1,451 ms |
| 50 | 两个模型，1 + 0.5 FPS | 18 s | 1,168 / 1,350 (86.5%) | 52 | 2,000 ms |

50 路双模型没有达标，不能把 **50 路能开流**当成**50 路任意组合都能达到监控频率**。本机的 FFmpeg 没有 CUDA 硬解，另做 10 路请求 CUDA 解码时成功回退 CPU；这与 CUDA 推理生效是两件事。

## 复测与下一道门槛

```bash
TEST_DB=$(mktemp /tmp/chaoxi-test.XXXXXX.sqlite3)
CHAOXI_DB_PATH="$TEST_DB" .venv/bin/python manage.py test app
unlink "$TEST_DB"
CUDA_LIB="$PWD/.venv/lib/$(.venv/bin/python -c 'import sys; print(f"python{sys.version_info.major}.{sys.version_info.minor}")')/site-packages/nvidia"
export LD_LIBRARY_PATH="$CUDA_LIB/cu13/lib:$CUDA_LIB/cudnn/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
.venv/bin/python bench_rtsp_replay.py --streams 50 --models-per-stream 2 --device cuda --decoder ffmpeg_cpu --max-side 960 --scheduler model_fair --transport shm --duration 18
```

回放脚本可传 `--clip` 换成现场样本；它不使用生产摄像头配置和生产数据库。还需带现场视频、实际规则/告警率、断流、慢磁盘和并发复核做长期端到端验收。模型驻留现在是进程内有界缓存 + 空闲 worker 亲和性，**不是**显存准入、跨流批处理或多 GPU 放置；这些需要逐模型与逐设备数据。独立运行服务提供本机版本化 Unix socket 控制协议与节点能力查询，**不是**多机编排；尚无跨节点租约、自动故障接管、中心库切换。GB10、ARM、AMD 和 TensorRT/ROCm/MIGraphX/DirectML 未在目标机验证。训练、Paddle、自动标注没有纳入这次性能改造。

## 2026-11-22 第二轮

本轮把“同一模型只算一次、不同业务规则各自解释”落到调度器和引擎：前向完全相同的执行配置在同一帧内复用一次结果；阈值、类别、置信度或模型摘要不同，仍独立解码和过滤。worker 按执行配置亲和分配，并记录 `queue/preprocess/forward/postprocess` 分桶耗时和复用计数。配置热更新以 pipeline 实际应用为准，状态接口同时给出目标版本、已应用版本、心跳、源尺寸/分析尺寸、解码错误和推理状态，避免页面显示“已保存”但子进程尚未切换。

告警侧改成数据库 outbox：每条告警独立通知状态和租约，后台投递不阻塞推理与落库；失败按指数退避，人工重发只重置失败记录。人工审核与 AI 复核彻底解耦。告警可按事件时间查询前后录像，相关分段在保留期内优先保护，普通配额清理不会先删证据片段。

新增环境变量：

| 变量 | 默认 | 说明 |
|---|---:|---|
| `CHAOXI_ALARM_WEBHOOK` | 空 | 通知端点；空表示只落库不发送。 |
| `CHAOXI_EVENT_PRE_SECONDS` | `15` | 事件前纳入证据关联的秒数，上限 120。 |
| `CHAOXI_EVENT_POST_SECONDS` | `30` | 事件后纳入证据关联的秒数，上限 120。 |
| `CHAOXI_EVENT_RETAIN_DAYS` | `7` | 证据录像保护天数；`0` 表示不保护。 |
| `CHAOXI_DB_LOCK` | `1` | 默认保留 SQLite 进程内串行写保护；只有迁移关系库并完成并发验证后才设 `0`。 |

同一权重的 10 路短测（12 秒）为 `180/180`、覆盖率 100%，`120` 次前向中复用 `60` 次，P95 `741.8 ms`。25 路双模型短测为 `441/450`，最低单路覆盖率 `94.44%`，P95 `1767.9 ms`。**50 路尚未通过本轮验收**：两次复测在测试流启动/断流阶段失败，不能把开流失败当作性能达标；历史 50 路双模型基线仍是 `1168/1350`、86.5%、P95 约 2 秒。下一步必须先解决压测源稳定性，再做 50 路 × 每路 5 个执行配置的容量测试，并用目标机 GB10 的显存、硬解和多模型放置数据决定 worker 数量与批量策略。

### 本轮补丁与验证口径

worker 数变更和“清缓存重启”都改为原地重启子进程：顶层 `req_queue` / `resp_queue` 与已注册摄像头的响应队列保持不变，避免运行中的 pipeline 静默失去响应。`rebuild()` 仅作为兼容别名委托给 `restart()`，不再替换 transport。决策依据是 pipeline 启动时捕获队列，替换后旧队列被关闭会让所有在跑摄像头断链。

`analysisQueueSize`、`analysisPerStreamPending`、`analysisWorkerModelCache` 已纳入网页保存白名单和 `to_dict()` 回读，避免一次无关保存把它们抹回默认值。`analysisInferenceWorkers` 可在控制面原地热调整；队列上限、调度模式、传帧方式与告警队列变更仍需重启持有分析任务的进程。

本轮验证：`manage.py check` 通过；全量 `39` 项测试通过；真实 `spawn` 冒烟完成 `2 → 1` worker 轮换且队列身份不变；独立分析运行进程的 Unix socket 控制面可返回 `runtime_config`、`inference_status`、`node_status`。当前数据库有 `3` 路摄像头、`0` 条布控，因此没有做真实布控下的端到端推理验收；`workers_alive=0` 在无运行流时是懒启动的正常状态，不代表降级。HTTP 控制面的人工登录验收未在运行库上完成（未知管理员密码且避免锁号），单元与进程级验证已覆盖核心路径。

“8 个模型 + 2 worker”的边界要按执行配置理解：两个 worker 最多同时执行两个前向；同帧内权重与执行配置完全相同的模型只前向一次，不同权重、阈值、类别与模型摘要仍分别派发。一个模型含 5 类检测只算一次。八个都到期且不能复用的重模型会排队，超出 deadline 的请求标记 `expired`，容量不足标记 `overloaded`，不会当作阴性。一个模型若被多个阈值配置复用权重，当前实现仍按执行配置缓存会话，显存可能重复占用；真正的权重级驻留、显存准入和批处理尚未实现。

## 2026-11-22 第三轮：实时预览验收与生命周期收口

实时预览已完成真实摄像头 HTTP 端到端验收：`/stream/openPreviewStart` 启动后，浏览器播放 ZLMediaKit 原始流，服务端按 2 FPS 抽帧并调用共享推理池；`/stream/openPreviewPoll` 返回归一化检测框、掩码和关键点。实测摄像头 98、YOLO11n ONNX、960×540，首个有效结果检测到 9 个目标，CUDA 推理 19 ms，provider 为 `['CUDAExecutionProvider', 'CPUExecutionProvider']`。

本轮修正两个边界：

- 首次预览需要加载模型，3 秒超时会在冷启动时丢弃第一帧；预览推理等待时间调整为 8 秒，页面同时提示“首次加载可能需要几秒”。后续帧仍受抽帧频率和会话时长约束。
- `SharedInferenceDispatcher.stop()` 会关闭顶层传输队列；再次 `start()` 时现在会重建 `req_queue` / `resp_queue`，避免“停止后重启”把已关闭队列交给新 worker。原地 `restart()` / `rebuild()` 仍保持队列身份不变，不打断运行中的摄像头。

验证结果：`manage.py check` 通过；`app` 全量 **64** 项测试通过；页面冒烟 `/stream/index`、`/stream/live`、`/alarm/notifications`、`/stream/openPreviewOptions`、`/stream/player`、`/control/index` 均返回 200；真实 HTTP 预览启动、轮询、停止全部成功。预览不写报警、不发通知，单用户 1 路、全局 2 路、单次最长 300 秒的边界保持不变。

## 2026-11-22 第四轮：GPU 解码真正落地

之前“选了 CUDA 仍然跑 CPU”的根因不是调度代码，而是本机 `~/.local/bin/ffmpeg` 只编译了 `vdpau`，没有 `cuda`/`h264_cuvid`；旧实现只按选项拼命令，失败后静默回退。本轮把能力探测、自动选择、GPU 缩放和回退原因全部做成可观测、可配置的链路。

### 实现

- 新增 `app/analysis/ffmpeg_capabilities.py`：探测 `-hwaccels`、`h264_cuvid`、`scale_cuda`，并实际执行一次 `-init_hw_device cuda` 验证设备可初始化；结果按二进制 mtime/大小缓存到 `.runtime/ffmpeg_capabilities.json`，50 路不会重复探测。
- 解码器新增 `auto`：NVDEC → VAAPI → CPU 自动选择；显式选择 `ffmpeg_cuda`/`ffmpeg_vaapi` 不可用时，状态里记录 `cuda_unavailable:<原因>` 或 `vaapi_unavailable:<原因>`。
- CUDA 路径改为 `NVDEC → scale_cuda → hwdownload(format=nv12) → rawvideo nv12`，不再把整帧 RGB PPM 写进管道；每像素管道数据从 3 字节降到 1.5 字节，分析进程只做一次 `COLOR_YUV2BGR_NV12`。
- 硬件解码冷启动加全局信号量，默认最多 4 路同时创建 CUDA 上下文（`CHAOXI_HW_DECODE_START_CONCURRENCY`）。首帧预算从 5 秒提高到 8 秒，并允许一次“进程仍存活”的重试；只有真正失败或第二次超时才回退 CPU，避免 50 路同时启动时把硬解误判成不可用。
- FFmpeg stderr 改为有界采集（最多 8 行），失败时写入 `decoder_error`，不再只有 `TimeoutError` 这种无法定位的信息。
- `MediaServerManager` 启动 ZLM 时自动把二进制目录加入 `LD_LIBRARY_PATH`，修复“run.sh 能启动、Web 自动启动失败”的环境差异。
- 视频管理新增“检测能力”按钮、`auto` 解码器选项和分组批量切换（自动硬解 / 强制 CUDA）；启动配置页也增加“检测硬解”。
- 新增 `deploy/ubuntu/install_ffmpeg_nvdec.sh`：优先系统包，其次下载项目内 `tools/ffmpeg/bin/ffmpeg`；ARM 下载构建不含 NVDEC 时提示使用 JetPack 或自行编译。

### 本机实测

宿主机 i7-11700 / T1000 8GB / 驱动 595.99.02。使用 Ubuntu 源内带 NVDEC 的 FFmpeg 8.0.1（`cuda`、`h264_cuvid`、`scale_cuda` 均可用）。

| 场景 | 结果 |
|---|---|
| 单路 960×540，12 帧 | CPU 软解约 4.2 秒；NVDEC 约 0.3–0.4 秒 |
| 8 路 960×540、25 FPS | CUDA 约 220 帧/秒、CPU 204%；CPU 软解约 306 帧/秒、CPU 305% |
| 32 路 960×540、25 FPS | CUDA 约 692 帧/秒、CPU 587%，无错误 |
| 50 路 1280×720、每路 5 FPS、20 秒 | CUDA 约 255.6 帧/秒、CPU 479%；CPU 软解约 601.6 帧/秒、CPU 1394% |

结论：T1000 上 50 路 × 5 FPS 的**解码量**两种方式都能达到，但硬解把 CPU 从约 14 核降到约 5 核，给推理、跟踪和告警留出余量。32 路以上同时冷启动必须依赖启动限流，否则 CUDA 上下文创建会超过首帧预算；这不是 NVDEC 的硬上限。50 路 × 每路 5 个执行配置的推理容量仍未验收，GPU 显存和推理后端才是下一道门槛。

验证：`manage.py check` 通过；`app` 全量 **68** 项测试通过；新增解码能力、自动选择、无 `scale_cuda` 时先下载再缩放、显式 CUDA 回退原因 4 项测试。真实摄像头 `/stream/live` 仍可用；分析解码器 `auto` 在带 NVDEC 的 FFmpeg 下解析为 `cuda`，在系统默认 FFmpeg 下明确记录回退原因。

## 2026-11-22 第五轮：解码可观测性与存量迁移

GPU 解码不能只停留在“能力探测通过”。本轮把实际后端做成现场可核对的状态，并补齐存量摄像头迁移入口：

- 布控页每路分析状态追加解码后端标签：`CUDA`、`VAAPI`、`CPU` 或 `OpenCV`；发生回退时显示 `CPU 回退`。悬停提示同时给出请求模式、解析结果、回退原因、解码错误、源画面和分析帧尺寸。
- 视频管理“批量操作”新增“全部切换为自动硬解”，调用 `/stream/openMigrateDecoders`，一次把存量 `opencv` / `ffmpeg_cpu` / `ffmpeg_cuda` / `ffmpeg_vaapi` 统一迁移为 `auto`。接口只改配置，不强制打断正在运行的布控，页面明确提示“重启后生效”。
- 本机运行库已把 14 路摄像头全部迁移为 `auto`。真实布控摄像头 98 的端到端状态为：`decoder_requested=auto`、`decoder_resolved=cuda`、`decoder_active=cuda`、`frame_transport=nv12`，源画面 1280×720，推理状态 `ready`，两个模型均返回结果。

验证：`manage.py check` 通过；`app` 全量 **70** 项测试通过；新增解码器批量迁移成功与非法模式拒绝 2 项测试；`/stream/index`、`/control/index` 登录态渲染均返回 200，页面已包含解码后端展示与批量迁移入口。

## 2026-11-22 第六轮：内存模型、权重放置与空闲回收

本轮先回答“为什么占内存”，再按根因收敛。摄像头路数本身不是主要内存来源：每路 pipeline 只保留最新帧和有界队列，真正的大头是推理 worker 进程内的完整运行时。

### 根因

- **每个推理 worker 都有一套 PyTorch / Ultralytics / ONNX Runtime / CUDA / cuDNN / cuBLAS 运行时**。即使还没加载模型，单 worker RSS 也常在 1.2–2.1 GB；worker 数增加，内存近似线性增长。CUDA context 按进程创建，不能靠多开进程共享。
- **同一权重曾被重复加载**。旧 placement key 把 labels、conf、iou 也纳入身份，同一 `yolo11n.pt` 的不同业务阈值会被当成不同模型；亲和 worker 忙时又会把任务交给别的 worker，导致第二份权重和第二个会话。
- **Web 进程曾为了列出引擎导入 torch/ONNX**。`/analysis/openStatus` 等状态查询触发重运行时导入，Web RSS 一度约 836 MB。
- **实时预览使用独立推理池**。预览结束后 worker 不退出，会额外留下约 2 GB。
- **worker 空闲后不回收**，开发服务重载后旧运行代 worker 也可能继续持有 CUDA 内存。

### 实现

- worker 改为**懒启动**：没有摄像头、没有第一帧时不创建 CUDA 运行时；扩容只在“已有 worker 全忙、仍有未放置任务、积压持续 2 秒”时发生。
- placement key 改为**按模型 artifact 身份**：backend、模型文件、revision、device、输入尺寸、算法类型、任务类型；不同业务阈值共享同一份权重。
- 调度优先把任务交给**已驻留该权重的 worker**；权重已在别处驻留时等待该 worker，而不是为了“有空闲进程”复制第二份。
- 新增 `analysisIdleUnloadSec`（默认 120 秒）：无流、无排队、无忙碌任务时整体停止 worker，释放 CUDA/PyTorch 内存；下一次布控再懒启动。
- Web 的引擎列表改为轻量探测，不再导入 torch/ONNX；`/analysis/openStatus` 返回每个 worker 的 PID、RSS、PSS、总推理内存、已注册流数和空闲回收状态。
- 实时预览在最后一个会话结束时关闭独立推理池；`stop_all()`、会话结束和线程退出都会触发回收。
- 调度锁改为可重入锁，修复“空闲回收在持锁状态再次加锁”导致的 `/analysis/openStatus` 卡死；回收测试改为在真实持锁路径下执行。
- 队列默认值收敛为 `analysisPerStreamPending=4`、`analysisWorkerModelCache=8`，避免等待帧和会话缓存无界增长。

### 本机实测

宿主机 i7-11700 / T1000 8GB。单路摄像头 + YOLO11n + D-FINE-n：

| 指标 | 优化前 | 优化后 |
|---|---|---|
| 推理 worker 数 | 3 | 2 |
| 推理 worker RSS | 约 1.72 + 1.27 + 1.66 = 4.6 GB | 约 1.68 + 1.25 = 2.9 GB |
| Web 进程 RSS | 约 836 MB | 约 136–172 MB |
| 停止布控后 | worker 常驻 | 空闲 5 秒测试配置下 worker 退出，推理内存归零 |

实测 `/analysis/openStatus` 从卡住 30 秒以上恢复到约 0.01 秒返回；停止布控后 `inference_workers_alive=0`、`inference_registered_streams=0`、`inference_memory_mb=0`、`inference_idle_unloaded=true`。实时预览（摄像头 98、YOLO11n、2 FPS）首个有效结果 `12 ms`，停止后独立 worker 退出。

### 8 个模型 + 2 个 worker 的实际行为

- 两个 worker 最多同时执行两个前向；其余任务按摄像头公平排队，不会因为“模型有 8 个”就自动起 8 个进程。
- 同一权重只驻留一份；不同阈值共享权重，但业务后处理仍各自执行。
- 8 个不同模型若都被使用，会按亲和性分布在两个 worker 内，每个 worker 可能驻留 4 个模型；吞吐受两个前向并发限制，内存随驻留模型数增长。
- 因此 worker 数不是越大越好，也不能只按摄像头路数配置。正确做法是：先按显存和模型驻留量确定 worker 数，再用模型级调度、抽帧频率和批量推理满足时延；50 路 × 每路 5 个执行配置的最终容量仍需在 GB10 上用真实模型和码流验收。

## 2026-11-22 第七轮：热模型副本、过载降载与 SQLite WAL

第六轮把“同一权重只驻留一份”做对之后，现场暴露出新的瓶颈：多个摄像头共用同一个热模型时，任务会全部等在那一个 worker 上，其余 worker 空闲，GPU 利用率上不去。本轮补上数据并行和过载策略。

### 热模型副本

- 新增 `analysisReplicaWaitSec`（默认 0.6 秒）：同一 artifact 的最老排队任务超过该时间，且持有它的 worker 全部忙碌时，把该 key 标记为需要副本，允许把任务派给其它空闲 worker。
- 副本只在“已有驻留、且驻留 worker 全忙”时触发；尚未驻留的权重仍走普通扩容，不会因为短时抖动复制权重。
- 每个摄像头对每个模型使用**粘性分片**（`(stream_id, placement_key) -> worker`），副本建好后不会在 worker 之间来回跳。
- 同一路摄像头的同一模型**同时只允许一个在途任务**，避免旧帧结果覆盖新帧；不同摄像头仍可并行。
- 副本扩容前做显存准入：`analysisMinFreeVramMb`（默认 512 MB），剩余显存低于阈值时不再扩 worker，并把 `vram_blocked` 写进状态；查询不到 NVML/nvidia-smi 时不做限制，兼容 ARM / 非 NVIDIA 机器。
- 状态接口新增 `replica_keys`、`pending_by_key`（artifact、排队数、最老等待、是否副本）、`affinity_streams`、`vram_free_mb`、`vram_min_free_mb`、`vram_blocked`、`shed`。

### 过载降载

- 全局队列达到 75%，或单路排队达到 `analysisPerStreamPending` 时，调度器直接把整帧标记为 `shed`，不再排队等它必然超时。
- pipeline 收到 `shed` 后暂停送帧：0.5s、1s、2s、4s、8s 逐级退避；恢复后逐级回落。状态里显示 `inference_state=throttled`、`shed_count`、`shed_pause_sec`。
- 这样过载时是“主动降频、画面继续解码”，而不是“任务堆到 deadline 全部 expired、页面还看不出来”。

### SQLite WAL

- 主库连接 PRAGMA 增加 `journal_mode=WAL` 与 `synchronous=NORMAL`。此前只有告警 spool 开了 WAL，Web 与独立分析进程同时读写主库时会互相阻塞。
- 实测运行库 `PRAGMA journal_mode` 返回 `wal`、`synchronous=1`（NORMAL）。

### CPU 多 worker 的隐藏坑

多 worker 压测时发现 3 个 CPU worker 的吞吐反而只有 1 个 worker 的十分之一。根因不在调度器：Ultralytics 的 `select_device` 每次 CPU `predict` 都会把 `torch` 线程数重置为 `min(8, cpu_count-1)`，三个进程就是 24 个 OpenMP 线程，自旋等待把机器拖死。

- `YoloPytorchEngine` 现在把 `ultralytics.utils.torch_utils.NUM_THREADS` 固定为 `analysisOrtIntraOpThreads`，并在加载后再次 `torch.set_num_threads`。
- worker 启动时设置 `OMP_NUM_THREADS`、`MKL_NUM_THREADS`、`OPENBLAS_NUM_THREADS` 和 `OMP_WAIT_POLICY=passive`。
- 实测：同一 yolo11n、320×320、CPU，1 进程 13.8 ms/帧；修复前 3 进程约 750 ms/帧，修复后 3 进程约 24 ms/帧。

### 本机实测

8 路、320×320、yolo11n、CPU、每路 4 FPS：

| worker | 成功帧 | P95 | 说明 |
|---|---|---|---|
| 1 | 262 / 16s | 0.48s | 单副本 |
| 3 | 412 / 16s | 0.32s | 同一权重 3 副本，全部驻留 |

修复线程重置前，3 worker 只有 41–53 帧/16s、P95 超过 5s；修复后恢复线性扩容。真实运行库 4 路、3 个不同 artifact、3 个 worker：推理内存约 4.56 GB，显存剩余约 6.27 GB，无 shed、无副本（当前负载不需要）。

验证：`manage.py check` 通过；`app` 全量 **80** 项测试通过；新增热模型副本、在途串行、显存准入、过载 shed、pipeline 退避 6 项测试。

## 2026-11-23 第八轮：帧环复用、动态批处理与生产 Web 入口

本轮继续压缩 50 路场景的固定开销，并把“能跑”升级为“可长期运行”。

### 共享内存帧环

- 旧实现每帧 `SharedMemory(create=True)`、`posix_fallocate`、`unlink`，50 路 × 5 FPS 约 250 次/秒。新实现每路按分辨率复用固定槽位，默认 3 个（`CHAOXI_FRAME_RING_SLOTS`）。
- worker 打开共享内存后立即复制成私有 ndarray 并回传 `frame_released`，生产者按引用计数释放槽位；worker 崩溃时按 20 秒租约回收，避免永久占用。
- 槽位用满时仍回退一次性共享内存，不退回 JPEG；非 POSIX / 非 4GB 单段场景继续兼容。
- 状态接口返回 `frame_transport_stats`：`ring_alloc`、`ring_hits`、`ring_busy`、`ephemeral`、`released`、`lease_expired`，可按摄像头核对是否仍在逐帧分配。

### 传输尺寸

- 原先发送边长取 `2 × max(640, 模型尺寸)`，640 模型实际发送 1280，resize 与拷贝都多 4 倍。现改为模型输入长边；多模型同帧取最大长边，检测坐标仍按发送尺寸还原到原图。

### 动态批处理

- 调度器在同一 artifact、同一 forward key、不同摄像头的排队任务之间攒批，默认 `analysisBatchSize=4`，一次 `session.run` / `predict` 执行多帧。
- 同一路摄像头同一模型仍只允许 1 个在途任务，避免旧帧覆盖新帧；超过 deadline 的帧不进入 batch。
- PyTorch 走 `YOLO.predict(list[frames])`，ONNX 走批预处理 + `session.run` 后按 batch 切分输出；没有原生批能力的引擎自动回退逐帧。
- 状态新增 `batch_forwards`、`batch_frames`，可直接计算平均批大小。

### 告警落盘异步化

- pipeline 不再在推理线程里做 JPEG 编码 + SQLite 连接 + commit。`AsyncAlarmSink` 使用有界队列（默认 32），写线程负责压缩与 spool 提交；队列满时快速返回 `False`，不阻塞分析。
- 每路状态返回 `alarm_async`：已接收、已提交、丢弃、失败、队列深度。
- 关闭分析进程时会等待写线程排空，最多 5 秒。

### ONNX 预热与生产 Web

- ONNX 会话加载后执行一次 dummy forward，CUDA autotune / 首次分配不再计入首个业务帧。
- 生产 `run.sh web` 改用 gunicorn `gthread`：1 个 Worker、默认 8 线程。单 Worker 是刻意的：SIP/ZLM 启动锁、SQLite 连接、媒体恢复都是进程内资源；并发靠线程与反向代理扩展。
- 临时回退：`CHAOXI_WEB_SERVER=runserver`；线程数：`CHAOXI_WEB_THREADS=16`；超时：`CHAOXI_WEB_TIMEOUT=120`。

### 本轮实测

宿主机 i7-11700 / T1000 8GB，yolo11n、320×320、CPU、8 路 × 4 FPS、16 秒：

| 配置 | 成功帧 | P95 |
|---|---|---|
| 3 worker，帧环 + 尺寸修正 | 448 | 0.30s |
| 3 worker，动态批处理 | 455 | 0.30s |

16 路 × 4 FPS：

| 配置 | 成功帧 | P95 | 批处理 |
|---|---|---|---|
| 关闭批处理 | 452 | 0.62s | 0 |
| `analysisBatchSize=4` | 520 | 0.65s | 519 帧 / 130 次 forward |

真实运行库 4 路、2 个 artifact、3 worker：`ok=276`、`expired=7`、`shed=0`；每路 `ring_alloc=3`、`ephemeral=0`，确认帧环复用生效。gunicorn 实测 `GET /login` 200，未创建分析 owner。

验证：`manage.py check` 通过；`app` 全量 **85** 项测试通过；新增帧环复用、传输尺寸、动态批、异步告警、gunicorn 启动决策 5 项测试。

## 2026-11-23 第九轮：静态批熔断、动态导出、运动门控与可观测性

第八轮的批处理有一个隐藏前提：模型必须真的支持 batch>1。核对现场模型库后发现 **5 个 ONNX 全部是静态 `[1, 3, H, W]`**，其中包括 D-FINE 与 YOLO26 导出。它们不会报“不支持批处理”，而是把批张量送进写死 batch=1 的 Reshape，整批失败后再逐帧重跑，等于每帧多付一次失败的 forward。

### 静态批识别与熔断

- `BaseEngine.max_batch_size()` / `supports_batch()` 成为统一能力声明。ONNX 读取输入第 0 维：静态值直接作为上限；动态维度（符号）按 16 处理。PyTorch 原生批处理声明 16；OpenVINO 与 D-FINE 当前声明 1。
- dispatcher 组批时按 worker 上报的 `max_batch` 切分，不再用全局愿望值硬塞；artifact 尚未驻留时先做一次探测批，失败即熔断。
- executor 按 `max_batch_size` 切块，最后不足一块的余数也走批接口，不额外增加逐帧调用。整批失败只熔断该执行配置一次，并记录 `batch_disabled`，后续直接顺序执行。
- 真实库核对结果：`yolo11n`、`human-det-yolo26n`、`pytorch_model`、`helmet_0507`、`fall_cls_0419` 全部 `max_batch=1`。因此现场此前“开了批处理”实际没有收益，只是把失败路径隐藏了。

### 动态 batch 导出（产品能力）

只改 ONNX 输入元数据是错的：图内注意力层的 Reshape 仍写死 1，加载能过、batch>1 必炸。现在由 ultralytics 正式重新导出：

- 小模型管理里对 `.pt/.pth` 模型显示「动态批」按钮，调用 `/smallmodel/openExportDynamic`。
- 导出过程在临时目录完成，成功后才原子切换算法记录；失败不动数据库、不留半成品，并对导出文件回滚删除。
- 切换前、切换后各记一次模型版本；原 PyTorch 文件保留，可回滚。引用该模型的分析任务会重启。
- 实测 yolov8x 137MB 权重导出约 2–3 秒，产出 260MB ONNX；`input=['batch',3,'height','width']`，batch 1/4 都能跑。
- 转出的 yolo11n 640 动态模型加载后 `max_batch=16`，一次 `forward_batch(4 帧)` 成功。

### 运动门控

此前只有 fallback 模型受运动门控，布控区域内的模型无论画面是否静止都按周期推理。现按规则语义拆分：

- `LINE_CROSS` / `LINE_COUNT` / `DIRECTION` 属于纯运动规则，静止画面跳过采样，不占算力。
- `AREA` / `DWELL` / `DENSITY` / `ABSENCE` 必须继续周期采样：人站着不动也可能需要滞留、离岗、密度判断。
- 一个区域同时挂了运动和静态规则时，按静态规则处理，不因门控漏报。

### 告警语义与可观测性

- `alarm_handoff` 的计数改为 `accepted/rejected`；异步队列只承诺“已受理”。真实落盘看 `alarm_async.committed`，并新增 `accepted_uncommitted` 暴露崩溃窗口。
- 修复 `AlarmSpool` 的初始化递归（`_db()` ↔ `initialize()` 无限递归）与 `os` 未导入；`chmod 0600` 移到数据库文件创建之后。
- 新增 `/analysis/openMetrics`（Prometheus 文本，需登录或 `Safe` 头）：每路健康、分析 FPS、心跳、shed、帧环分配、推理积压、批处理次数、显存、告警队列与投递状态。没有引入第二份状态源，全部来自控制面已有的状态结构。

### 本轮实测

宿主机 i7-11700 / T1000 8GB，yolo11n 640、CUDA、16 路：

| 模型 / 配置 | 每路 FPS | 成功帧 | P95 | 批处理 |
|---|---:|---:|---:|---|
| 静态 ONNX，batch=1 | 4 | 1010 / 16s | 0.11s | 0 |
| 动态 ONNX，batch=1 | 4 | 1006 / 16s | 0.11s | 0 |
| 动态 ONNX，batch=4 | 4 | 1007 / 16s | 0.14s | 822 帧 / 251 次 forward |
| 动态 ONNX，batch=1 | 30 | 973 / 12s | 0.20s | 0 |
| 动态 ONNX，batch=4 | 30 | 1025 / 12s | 0.19s | 1024 帧 / 256 次 forward |
| 动态 ONNX，batch=8 | 30 | 1107 / 12s | 0.23s | 1098 帧 / 204 次 forward |

低帧率下 GPU 不饱和，批处理收益被提交与调度开销吃掉；每路 30 FPS 时 batch=8 相对逐帧提升约 14%，P95 只多 30ms。结论：**先导出动态模型再开批处理**，否则开关没有意义。

现场 4 路（97/98/104/108）已重新提交启动，但源地址 `rtsp://192.168.14.18:8554/sanhe` 当前返回 `404 Not Found`，四路均处于重连；这是外部测试流消失，与本次改动无关。同一时刻 ZLM 内无任何代理。

验证：`manage.py check` 通过；`app` 全量 **95** 项测试通过；新增静态批熔断、批上限切分、运动门控、动态导出、Prometheus 指标共 13 项测试。

## 2026-11-23 第十轮：布控整批启停、报警保留与首页运行健康度

现场 18142 条报警、6085 条当日报警说明“能跑”之后，运维问题的重心从推理延迟转到
“能否一键恢复、能否查得到、磁盘会不会被写满、出问题时首页能不能立刻看出来”。

### 布控整批启停

- 新增 `POST /control/openBatchAnalysis`，`action=start|stop`，可选 `stream_id`。
- 启动只针对有启用布控的摄像头；已在跑的计入 `skipped`，不再重复启动。
- 停止默认只停当前运行中的分析，不删除布控配置；停止后重新启动即可恢复。
- 返回 `started/stopped/skipped/failed/total/details`，首个失败原因直接拼进 `msg`。
- 布控页工具栏新增「全部启动 / 全部停止」，带二次确认；只影响分析进程，不改单条布控语义。

### 报警保留

- `alarmRetainDays` 默认 30 天，`alarmRetainMax` 默认 100000 条；任一为 0 表示该项不限。
- 保留线程每小时执行一次，按时间和条数清理旧报警，并同步删除证据图/快照。
- 「系统设置 → 录像」新增「报警与事件保留」卡片，展示当前条数、最早时间与生效上限。
- `GET /alarm/openRetentionStatus` 返回实际执行状态，供页面和巡检使用。

### 报警查询与导出

- 列表支持 `hours`、`from/to` 与 `q` 关键词；导出 CSV 复用同一套筛选条件。
- 新增 `search_text` 聚合列，把描述、原因、区域、算法、目标转为可检索文本；老库按
  `av_schema_meta` 版本标记做一次性回填。原因是历史 `metadata` 为 ASCII 转义 JSON，
  直接 `LIKE '%中文%'` 匹配不到。
- CSV 增加 UTF-8 BOM，Excel 打开不再乱码。

### 首页 AI 运行健康度

- 新增 `GET /index/openHealth`，聚合运行路数、健康路数、worker 存活、模型/请求积压、
  shed、今日与近 24 小时报警、通知失败/重试、录像段数与报警保留状态。
- 首页新增「AI 运行」卡片；异常状态直接显示为“部分异常 / 运行服务不可用”，并链接到
  布控、报警和通知设置。
- `build_analysis_status_data(lite=True)` 同步暴露 `inference_request_backlog` 与
  `inference_response_backlog`，首页无需再探测引擎。

### 本轮验证

- 真实库升级：18142 条历史报警全部补齐 `search_text`，中文关键词检索可用。
- 现场接口：`/index/openHealth`、`/alarm/openRetentionStatus`、`/alarm/openIndex?q=...`、
  `/alarm/openExport`、`/control/openBatchAnalysis` 均返回 200；CSV 带 BOM。
- 现场 4 路（97/98/104/108）已恢复提交；源地址 `rtsp://192.168.14.18:8554/sanhe`
  仍为外部测试流缺失，处于重连，属于环境问题。
- `manage.py check` 通过；`app` 全量 **105** 项测试通过（新增报警保留、CSV 导出、
  批量启停、首页健康度等 10 项）。

## 2026-11-23 第十一轮：RTSP 断流与自动恢复闭环

用户反馈“RTSP 波动或中断后，摄像头分析不会自动恢复”。排查结论不是解码层没有重试，
而是四件事叠加：解码层重连被状态语义掩盖、进程级故障无人拉起、ZLM 代理丢失无人修复、
“期望运行”意图没有持久化。

### 解码层

- `FFmpegFrameSource` 原本就按 3–30 秒指数退避重连；`open()` 也能重新拉起 ffmpeg。
- 硬件解码首帧失败（`hardware_first_frame_*`）过去会永久降级 CPU。现在每 900 秒
  重新尝试一次硬解，NVDEC 初始化失败或驱动瞬时故障不会把整路永久钉在 CPU。

### 状态语义

- `CameraPipeline.status()` 的 `running` 改为反映“管线是否存活”，不再把
  `disconnected` 等同于“已停止”。断流时继续显示在运行列表里，健康度为
  `disconnected / reconnecting`。
- 布控页文案由“视频流中断，分析已停止工作，请手动重启分析”改为
  “视频流中断，正在自动重连；持续无帧将自动恢复代理或重建分析”。
- 徽标显示“断流·自动恢复中 / 卡死·自动恢复中”，避免运维误判为需要人工重启。

### 期望运行持久化

- `StreamModel.analysis_enabled`：记录操作者“希望这路分析保持运行”的意图。
- 旧库升级时自动补列，并按“存在启用布控的摄像头”一次性回填，避免升级后全部变停止。
- 布控新增/编辑/删除、单条启停、批量启停、摄像头分组启停、解码器切换都会同步该字段。
- 编辑单条布控时按“该摄像头是否仍有启用布控”推导，而不是用当前这一条的状态覆盖，
  避免多布控摄像头被误清。
- `AnalysisManager.start()` 不再顺手写期望状态；只有启动成功才置 1，显式启动失败回滚为 0。
- 所有内部重启（共享推理切换、算法实例重启、布控热更新、解码器切换、进程退出）
  使用 `stop(keep_desired=True)`，不会让看门狗失去目标。

### 看门狗（`app/analysis/watchdog.py`）

进程内单例线程，随分析 owner 启停；Web 代理不启动，避免多进程重复拉起。

每个巡检周期按 `analysis_enabled=1` 做对账：

- **进程不在**：先确认 ZLM 代理存在（必要时 del + add），再自动 `start()`。
- **代理丢失**：只修代理，不杀管线。主播流类型 `1/2/3/4` 才处理；预览/录像正在读的
  代理视为健康，不打断。
- **管线卡死**：`stalled` 超过阈值，或心跳陈旧，或断流前曾有帧且停滞超阈值，则
  `stop(keep_desired=True)` + `start()` 原地重建。
- **从未拿到帧的断流**：只恢复代理，不反复重启进程，避免上游长时间掉线时空转。
- 每步动作前重新读取 `analysis_enabled`，用户刚点停止时看门狗不会抢回。
- 启动失败、重建失败、代理修复失败都按指数退避（30s → 300s 上限），避免每轮打满日志。
- 线程每轮 `close_old_connections()`，长时间运行不会持有陈旧 SQLite 连接。

### 可观测性

- `AnalysisManager.runtime_config()` 暴露 `watchdog` 快照：运行状态、巡检次数、启动恢复、
  管线重建、代理恢复、错误数与每路最近动作。
- `/analysis/openStatus` 回传 `watchdog`；布控页概览条显示“自动恢复守护 · N 次”。
- `/analysis/openMetrics` 新增 `chaoxi_watchdog_running` 与
  `chaoxi_watchdog_actions_total{action=start|restart|proxy}`。

### 配置

`config.json` 新增三项，均有安全下限：

- `analysisWatchdogIntervalSec`：巡检间隔，默认 15 秒，最小 5。
- `analysisWatchdogStallSec`：卡死判定，默认 90 秒，最小 30。
- `analysisWatchdogRetrySec`：失败重试基准间隔，默认 30 秒，最小 10。

### 本轮验证

- `manage.py check` 通过；`app` 全量 **118** 项测试通过（新增自动恢复、状态语义、
  期望状态持久化等 12 项）。
- 现场校验：看门狗已在开发 owner 中运行，并把同时具备“启用布控 + 期望运行”的
  摄像头 110 自动拉起，`running_count=1`、健康度 `ok`；97/98/104/108 当前没有布控规则，
  不会被无意义拉起。
- 现有 `rtsp://192.168.14.18:8554/sanhe` 仍为外部测试流缺失（DESCRIBE 404），
  代码层会持续重试并尝试恢复代理，不再永久停在“已停止”。

### 补充（同日）：转发代理自愈与可调参数

- 看门狗每轮还会扫描 `forward_state=1` 的拉流摄像头。ZLM 或机器重启会清空全部
  proxy，导致“分析在跑但网页/录像黑屏”；现在发现代理缺失即自动重建，并回写
  `forward_state=1`。`analysisWatchdogForwardScan=false` 可关闭该扫描。
- 代理重建前会检查读者数：预览或录像正在读的代理不会被打断；ZLM 仍列出但
  `getMediaInfo` 已无轨道的僵尸代理会 del + add 强制重新 DESCRIBE。
- 「系统设置 → 视频分析」新增三项巡检参数，保存后提示需重启持有分析任务的进程；
  默认 15 秒巡检、90 秒卡死判定、30 秒重试基准。
- 首页「AI 运行」新增「自动恢复」格子：累计恢复次数、重连路数、重建与代理修复数；
  `/index/openHealth` 同步返回 `recovery` 段。
- 现场实测：删除 ZLM 中 `live/34020000132000253660` 代理后，看门狗在约 15 秒内
  自动补回，分析画面未中断（`decoded_count` 持续增长）；强制结束管线子进程后，
  看门狗在 45 秒内自动拉起，`start` 恢复计数 +1。

最终验证：`manage.py check` 通过；`app` 全量 **122** 项测试通过。

### 并发启动优化（同日）

排查中发现一个直接影响多路规模的缺陷：`AnalysisManager.start()` 全程持有全局
管理锁，锁内包含布控/算法数据库查询、`Process.start()` 以及 0.35 秒的存活确认。
单路时无感，但整机重启后 50 路同时恢复，会让 `/analysis/openStatus` 等状态查询
排队——现场曾出现监听队列打满、新连接超时。

改为三段式：

1. 锁内只判断“已在运行 / 正在启动”，并用 `_starting` 集合占位防重复拉起；
2. 锁外完成布控、算法、修订版本查询与子进程/线程创建；
3. 注册 pipeline 时才重新取锁。

实测（隔离测试库、8 路并发）：并发启动总耗时由 3.6s 降至 0.8s，期间状态探测
最长阻塞由 1.6s 降至 0s。新增 `ManagerStartConcurrencyTests` 覆盖该行为。

最终验证：`app` 全量 **123** 项测试通过。

### 巡检开销收口

- ZLM `getMediaList` 在 50 路时会重复请求 50 次。改为单轮内 2 秒短缓存，
  分析对账与转发对账共用一次查询；新增代理后立即失效缓存，不会掩盖刚补回的代理。
- 新增 `test_media_list_is_fetched_once_per_pass` 覆盖该行为。

最终验证：`manage.py check` 通过；`app` 全量 **124** 项测试通过。

### 代理抖动熔断

- ZLM 反复重启时，同一路代理会被反复 del+add，反而不断打断正在运行的分析。
  现在每路记录 `proxy_repairs`：5 分钟内修复满 5 次则退避 300 秒，期间只依赖
  解码层自身 RTSP 重连，不再动代理。
- 状态中会显示 `proxy_backoff`，便于现场判断问题在媒体服务而非摄像头。

最终验证：`manage.py check` 通过；`app` 全量 **125** 项测试通过。

### 断流被判成硬件故障（同日修复）

真实断流演练暴露出一个比"恢复慢"更严重的问题：上游一断，NVDEC 首帧立刻
报 `Invalid data found when processing input`，旧逻辑把它当成"硬件不可用"，
于是这一路永久退回 CPU 解码（15 分钟后才重试一次）。

50 路规模下这是致命的：一次上游抖动就会让整机 CPU 解码预算翻倍，而且
问题会一直累积到下次重启。现在改为先看失败原因再决定：

| 首帧失败信息 | 判定 | 动作 |
| --- | --- | --- |
| `Invalid data found`、连接超时、拒绝连接、404、EOF | 上游问题 | **保留 CUDA**，按 RTSP 重连节奏重试 |
| `Cannot load libcuda`、`cuvid`、`hwaccel` 初始化失败 | 硬件问题 | 降级 CPU，并按 120s → 240s → 480s → 900s 指数重试硬件 |
| 失败后成功拿到首帧 | — | 清零重试计数，回到正常硬解 |

断流演练结果（真实删代理 + 上游中断）：

```
t+0s    删除 ZLM 代理
t+5s    media=0，stream_health=disconnected
t+40s   代理自动补回，decoder_active=cuda（不再降级 CPU）
t+55s   stream_health=ok，decoded_count 恢复增长，total_reconnects=1
```

### 布控采样抖动与静止画面误报（同日修复）

断流恢复后的 40 秒里，布控区因为一个采样周期没跟上就被标成 `stale`，
整路 `healthy=false`，页面显示"不健康"但画面其实已经正常。

第一版改成"允许漏掉 2 个采样周期"，实测仍会周期性闪红：2 fps 的布控
调度每轮会跳过 2 个槽位，加上 1 秒的状态上报精度，健康状态下
`updated_at` 的正常间隔就有 1.9 秒左右，用固定墙钟阈值必然误判。

最终改为**按调度槽位计龄**：`CameraExecutionPlan` 记录每个布控最后一次
被调度的时间，状态判定比较"距上次调度过了几个 `period`"，连续 **6 个
槽位**（2 fps 下即 3 秒）没有更新才判 `stale`。实测 89 次连续采样
`unhealthy=0`，不再闪红；真正停摆 3 秒以上仍会准确上报。

进一步排查还发现更普遍的一类误报：**只对运动敏感**的规则（越线、方向、
人数统计）在静止画面下本来就应当不推理，但过去这种"安静"被算成
`stale`，于是安静的院子、无人值守的通道会**长期显示推理异常**，
`healthy` 恒为 false。现在这类布控在静止时报告 `idle`
（页面文案"静止·按需分析"），不计入降级。

### 转发代理"在线但已死"（同日修复）

ZLM 的 `getMediaList` 自带 `is_online`，但此前只在"代理完全消失"时才补。
上游断流后 ZLM 常常保留条目并继续显示 `clients>0`，导致：

- 纯转发（无人分析）的摄像头永远黑屏，除非人工点一次"开始转发"；
- 有预览窗口时，看板以为"有人正在看，别动它"，实际观众也在看黑屏。

现在判定分三级：

1. `is_online=0` → 直接用列表字段判定失效，**不额外发 getMediaInfo**（50 路零额外请求）；
2. 条目在线但不给媒体信息 → 再走一次 `getMediaInfo` 确认；
3. 确认失效则先 `del` 再 `add`，强制重新 DESCRIBE；有读者也照做，因为读者本来就在看死流。

### 大模型复核阻塞分析线程（同日修复）

在没有报警落盘通道（`alarm_sink`）的路径上，多模态复核（`flow_type=2`）会在
**分析线程里同步发起 HTTP 请求**，默认超时 30 秒。这意味着一次慢 API
就会让这一路整整半分钟不再采样——状态上看是"卡死"，实际上是线程被网络 I/O 占住。

演练中出现的 `healthy=False` 正是这个原因：解码、心跳、模型全都正常
（`models=ok`、`decoder=cuda`、`heartbeat 0.4s`），只有布控区连续几个周期
没有结果，被记成 `stale`。

现在改为：

- 复核放到独立 daemon 线程，分析线程只做 JPEG 编码后立即返回；
- 同一 `(zone, rule)` 同时只允许一个在途请求（`_llm_pending`），避免堆积；
- 无论肯定还是否定结论都写冷却时间，静止画面不会反复调用 API。

新增 `test_llm_verification_never_blocks_the_analysis_loop` 断言调用即刻返回
且不重复发起。

### 进程泄漏（同日修复，现场已清理 6 个孤儿）

排查时发现同一路摄像头同时挂着 **6 个 ffmpeg 解码进程**，各自约 80MB，
另外还有 5 个 160MB 的分析子进程——全部来自之前几次重启遗留的孤儿。

根因：`daemon=True` 只保证父进程正常退出时清理；开发/运维常用 `kill -9`，
孤儿会被 systemd --user 收养并继续空转，各自还持有 `/dev/shm` 帧环和 CUDA 上下文。

三层收口：

- **子进程自杀**：pipeline 与推理 worker 每 2 秒核对 `getppid()`，发现 owner
  不见就主动 `pipeline.stop()` 并退出；ffmpeg 读取端关闭后随之退出；
- **父子登记表**：`.runtime/analysis-children.json` 记录每个子进程的 pid
  **和内核启动时间**；新 runtime 启动时只回收"登记过 + owner 已死 + 启动时间仍匹配"
  的进程，pid 复用不会误杀；
- **共享内存清理**：`/dev/shm/chaoxi-ring-*`、`chaoxi-frame-*` 按 owner pid
  存活情况回收，SIGKILL 留下的 tmpfs 不再永久占用。

实测：`kill -9` 当前 owner 后，解码与推理子进程数秒内自行退出；
重启新实例时 `reaped` 与 `rings` 计数出现在日志中，内存回到基线。

最终验证：`manage.py check` 通过；`app` 全量 **142** 项测试通过。

## 2026-11-23 第十二轮：实时预览改单时钟标注流（框画进帧）

原来的实时预览是"两条时钟"：浏览器用 MSE 播放 ZLM 原流（缓冲区 0.5–2 秒），
检测框由前端按 450ms 轮询接口后叠加。于是无论服务端算得多快，框都会领先画面，
而且默认只跑 2 FPS，观感就是"帧率低 + 框乱飘"。布控编辑弹窗里同时把画面限制在
`34vh`，描点区域过小。

### 根因

| 现象 | 原因 |
| --- | --- |
| 框与画面不同步 | 检测结果没有帧时间戳，前端只能把最新结果贴到当前画面 |
| 帧率低 | 抽帧默认 2 FPS，服务端上限 5 FPS；前端再按 450ms 轮询一次 |
| 提档无效 | FFmpeg `select` 只能取整数倍源帧，25 fps 源设 15 档实际得 12.5 |
| 弹窗画面小 | `.zone-video-wrap` 与 `img` 都被 `max-height:34vh` 卡死 |

### 改法

- **框画进帧**：`annotate_frame()` 在推理的那一帧上直接绘制框/掩膜/关键点，
  再用 `cv2.imencode` 编码成 JPEG，以 `multipart/x-mixed-replace` 推送。
  画面和框来自同一次编码，天然同帧，不再需要任何延迟补偿或校准滑杆。
- **解码/推理双线程**：解码线程按源帧率持续解码并且**只保留最新一帧**，
  推理线程按检测帧率（默认 10）取帧推理，中间帧复用最近一次结果但画面仍是新的。
  队列里永远不会堆积旧帧，延迟上限就是一个源帧间隔。
- **通知改为条件变量**：初版用 `threading.Event` 等待新帧，`clear()` 会吞掉
  刚到达的信号，实测吞吐被压到 12.6 fps；换成 `Condition.notify_all()` 后恢复 25 fps。
- **中文标签**：OpenCV Hershey 字体渲染 CJK 只会得到 `??????`，改用项目自带的
  `static/fonts/tsimhei.ttf` 走 Pillow 渲染，并按 `(文本, 颜色)` 缓存成小图只贴 ROI，
  单帧标注开销从 11.5ms 降到 0.1ms。
- **关闭二次 gzip**：MJPEG 响应声明 `Content-Encoding: identity`，
  否则 `GZipMiddleware` 会逐帧压缩并缓冲整个流。
- **前端**：预览页与布控弹窗都改为播放标注流；`<img>` 解码失败会带时间戳重连；
  指标显示"画面帧率 / 检测帧率"。
- **布控弹窗**：宽度 820px→1280px、高度 86vh→92vh，画面占满剩余空间并新增
  "⛶ 放大"剧场模式；画布按视频真实比例对齐（去掉黑边），否则描点坐标会整体偏移。

### 实测（办公室 1080p H.265，NVDEC 解码 + ONNX CUDA，D-FINE-n）

| 指标 | 改造前 | 改造后 |
| --- | --- | --- |
| 画面帧率 | 源流 25 fps / 框 2 fps | 25.0 fps（框与画面同帧） |
| 每帧体积 | — | 77 KB（720 长边，质量 78） |
| 推理耗时 | 27 ms | 26 ms |
| 端到端框偏移 | 0.5–2 s（MSE 缓冲） | 0（同帧编码） |

新增测试：`annotate_frame` 断言框落在几何边缘而非别处、MJPEG 分帧头与权限隔离。
`manage.py check` 通过；`app` 全量 **144** 项测试通过。
