# Frigate 与 DeepCamera 对标研究

> 版本：1.0  
> 日期：2026-11-21  
> 研究对象：`blakeblackshear/frigate`（dev 分支快照）、`SharpAI/DeepCamera`（master 分支快照）  
> 目的：为「潮汐·明鉴」的接入、推理、报警和算法扩展找可落地的借鉴点，不讨论照抄。  
> 关联文档：`ARCHITECTURE_REBUILD_PLAN_CN.md`、`HIGH_CONCURRENCY_PRODUCTION_ARCHITECTURE_CN.md`

---

## 0. 一句话结论

| 项目 | 本质 | 最值得借鉴 | 不能直接照搬 |
|---|---|---|---|
| **Frigate** | 单机优先的本地 NVR，把“少量摄像头的实时检测”做到极致 | 帧路径（共享内存 + 只传 ID）、运动门控 + 区域检测、事件/复核分层、录像分层保留、检测器插件 | 单机 SQLite、单检测器串行、per-camera 进程模型 |
| **DeepCamera** | 边缘 AI 技能平台，把“算法能力”做成可安装、可配置、可替换的技能 | 算法即技能（SKILL.md + params + capabilities）、统一推理契约、硬件自动适配、最新帧背压 | JSONL + JPEG 文件传输、Celery 遗留架构、每技能每路一个进程 |

**融合方向：Frigate 的数据面 + DeepCamera 的技能面 + 我们自己的多租户/国标/报警语义。**

---

## 1. 研究方法与版本

- Frigate：拉取 `dev` 分支源码快照，约 11 万行 Python，重点阅读 `frigate/video/`、`frigate/object_detection/`、`frigate/events/`、`frigate/review/`、`frigate/record/`、`frigate/comms/`、`frigate/config/`。
- DeepCamera：拉取 `master` 分支（约 331 MB，含模型/二进制），重点阅读 `README.md`、`docs/pipeline.md`、`docs/detection-protocol.md`、`docs/skill-development.md`、`docs/skill-params.md`、`skills/lib/env_config.py`、`skills.json`。
- 两者都是**单机/边缘优先**的项目，不能把它们的部署模型直接套到我们的多租户、多 Cell 目标上；本文只提取机制。

---

## 2. Frigate 架构解剖

### 2.1 进程与线程拓扑

```mermaid
flowchart LR
    subgraph Camera[每路摄像头]
        FF[ffmpeg detect role] --> CAP[CameraCapture 进程]
        CAP -->|YUV 原始帧| SHM[(共享内存环)]
        CAP -->|frame_queue maxsize=2| TRK[CameraTracker 进程]
    end

    TRK -->|connection_id| DQ[(detection_queue<br/>按模型共享)]
    TRK -->|tensor 写入输入 SHM| SHM
    DQ --> DET[DetectorRunner 进程<br/>每加速器一个]
    DET -->|结果写输出 SHM| SHM
    DET -->|ZMQ 信号| TRK

    TRK -->|tracked objects| DFQ[(detected_frames_queue)]
    DFQ --> TOP[TrackedObjectProcessor 线程]
    TOP --> EVT[EventProcessor]
    TOP --> REV[ReviewSegmentMaintainer]
    TOP --> REC[RecordProcess]
    TOP --> DISP[Dispatcher/MQTT/WS/WebPush]
```

关键事实：

1. **每路摄像头确实有 capture + tracker 两个进程**，但它们只做 ffmpeg 读帧、运动检测、区域聚类和跟踪，**不做模型推理**。
2. 重推理集中在 `DetectorRunner`，每个加速器/模型一个进程，所有摄像头共享。
3. 帧队列只有 **2 格**（`frigate/camera/__init__.py:36`），满了直接丢帧，不阻塞采集（`frigate/video/ffmpeg.py:105`）。
4. 检测请求只传一个 `connection_id`，张量在共享内存；结果也写共享内存，ZMQ 只负责发“算完了”的信号（`frigate/object_detection/base.py:159`、`frigate/object_detection/base.py:439`）。
5. 共享内存是固定大小的环，避免每帧 JPEG 编解码和跨进程拷贝。

> **对我们的直接启示**：Frigate 的 per-camera 进程之所以成立，是因为每路进程很轻；我们的 per-camera 进程同时做解码、JPEG 编码、推理等待、快照和事件上报，所以不能类比。要学的是“重活集中、轻活分散”，而不是“继续一路一进程”。

### 2.2 运动门控 + 区域检测

Frigate 不是每帧全图推理，而是：

1. 每帧先做低开销运动检测（降采样灰度/轮廓）。
2. 把运动框聚类成若干 **region**，再加上已跟踪目标的框。
3. 只把这些 region 裁剪、缩放到模型输入尺寸后推理。
4. 对静止目标按 `stationary.interval` 降频复检，避免对不动的车/人反复算。
5. 启动时做一次 `startup_scan`，把画面网格扫一遍，避免“静止目标永远不被发现”。

相关代码：`frigate/video/detect.py:318` 之后的主循环、`frigate/config/camera/detect.py` 的 `fps/stationary` 配置。

> **对我们的直接启示**：我们已经有 `motion.py`，但仍是“整帧送模型”。改成“运动框 → 区域裁剪 → 只算区域”，在 1080p 画面下可以把单帧像素量降一个数量级，而且不牺牲对运动目标的召回。

### 2.3 检测器插件化

Frigate 的检测器抽象非常干净：

```python
class DetectionApi(ABC):
    type_key: str
    supported_models: list[ModelTypeEnum]
    runtime_manifest: ClassVar[RuntimeManifest | None] = None

    @abstractmethod
    def detect_raw(self, tensor_input) -> np.ndarray: ...
```

配套能力：

- 每个硬件后端一个 plugin：Edge TPU、Hailo、OpenVINO、ONNX Runtime、TensorRT、RKNN、Apple Silicon 等。
- `runtime_manifest` 描述运行时依赖，主进程在启动 detector 子进程前统一安装，避免每个进程重复装。
- `ensure_dependencies()` / `activate_dependencies()` 把“装依赖”和“当前进程可导入”分开。
- 模型按 `model.scene` 分组，每组一个 `detection_queue`，摄像头可以绑定到不同模型/检测器。
- `DetectorRunner` 与 `AsyncDetectorRunner` 两种执行器，后者支持异步检测器（如 Hailo）的重叠执行。

相关代码：`frigate/detectors/detection_api.py`、`frigate/detectors/detection_runners.py`、`frigate/object_detection/base.py`。

> **对我们的直接启示**：我们的 `app/analysis/engines/*` 和 `AlgorithmModel` 仍是“写死的引擎 + 字段”，新增模型要改代码。应改成 `DetectorPlugin` 注册表：声明支持的模型格式、设备、输入尺寸、批能力、运行时依赖，再由调度器按能力匹配。

### 2.4 事件与复核：两层语义

Frigate 把“检测”与“人要看的东西”分开了：

| 层 | 含义 | 关键字段 |
|---|---|---|
| **Tracked object event** | 一个被跟踪目标的完整生命周期 | `start_time/end_time`、`label`、`zones`、`top_score`、`sub_label`、`attributes`、`has_clip`、`has_snapshot` |
| **Review item** | 一段时间内多个目标的聚合，供人快速复核 | `severity`（`alert`/`detection`）、`start_time/end_time`、`detections`、`zones`、`thumb_path` |

关键规则：

- 同一摄像头的 review item **不允许重叠**；重叠的活动合并进同一个 item。
- `alert` 与 `detection` 是**严重级别**，不是两种检测器：同一批目标可以因为“是否进入 required_zones / 是否属于 alert labels”而被升级为 alert。
- `cutoff_time`：最后一次 alert 活动之后等待多久才切段，避免一个人走过去被切成七八段。
- `required_zones`：只有进入指定区域才算 alert；区域外只算 detection。
- `should_update_db()` 只在关键字段变化时写库，避免每帧/每次跟踪更新都打数据库（`frigate/events/maintainer.py:18`）。

相关代码：`frigate/events/maintainer.py`、`frigate/review/maintainer.py`、`frigate/config/camera/review.py`。

> **对我们的直接启示**：我们的 `alarm_event + merge` 方向是对的，但还缺三样东西：严重级别、切段/合并窗口、区域准入。把这三样补上，报警列表才能从“流水账”变成“可复核的事件”。

### 2.5 录像：分层保留

Frigate 的录像不是“每路一个 ffmpeg 一直录”，而是按角色和保留策略组织：

- 采集角色：`detect`、`record`、`record_sub`、`audio`（`frigate/config/camera/ffmpeg.py:123`）。
- 保留模式：`all` / `motion` / `active_objects`（`frigate/config/camera/record.py`）。
- 事件录像有 `pre_capture` / `post_capture`，默认前后各 5 秒。
- alert 与 detection 可以有不同的保留天数和保留模式。
- 支持子码流录制（低清长保留 + 高清短保留）。
- 导出支持章节（按 review item 或 recording segment），并限制并发导出数。

> **对我们的直接启示**：我们的 `recording/manager.py` 是每路一个 ffmpeg 常开，既浪费解码又难扩。应改为媒体节点统一录制 + 分层保留：高清短保留、低清长保留、报警片段单独保留。

### 2.6 配置与热更新

- 全量配置用 Pydantic 模型校验，字段自带 `title/description`，前端和文档可以从 schema 生成。
- 每类配置有 `CameraConfigUpdateSubscriber`，摄像头进程只订阅自己关心的变更（`frigate/video/detect.py:116` 附近）。
- 运行时状态（摄像头启用、检测开关、录像开关）持久化，重启后恢复。
- 配置更新通过内部 pub/sub 广播，不需要重启进程。

> **对我们的直接启示**：我们的 `config.json` 是全局文件 + 内存单例，改一个摄像头要重启分析器。应做“配置版本 + 按摄像头订阅 + 热更新”，并把算法参数 schema 化。

### 2.7 功能面（可产品化借鉴）

| 功能 | Frigate 做法 | 对我们的价值 |
|---|---|---|
| **语义搜索** | CLIP/Jina 嵌入，按图片或文字搜历史目标；支持触发器 | 报警检索从“按时间翻”升级为“按描述搜” |
| **GenAI 描述** | VLM 对 review item 生成描述/摘要 | 报警可读性、值班减负 |
| **人脸/车牌** | 作为 classification 插件，挂到 tracked object 上 | 行业客户高价值功能 |
| **PTZ 自动跟踪** | ONVIF + 目标位置驱动云台 | 周界/大场景 |
| **Birdseye** | 多路拼接全景 | 指挥中心大屏 |
| **go2rtc 重流** | 一路源转 RTSP/WebRTC/MSE，多端共享 | 解决“每个客户端重复回源” |
| **MQTT/WS/WebPush** | 多通道事件分发 | 对接第三方平台/移动端 |
| **Timeline** | 按摄像头记录事件时间线 | 事后取证 |

### 2.8 可靠性细节

- `CameraWatchdog`：按角色（detect/record/audio）维护状态，检测流是否“陈旧”，重启前给 grace period，避免抖动导致反复重启（`frigate/video/ffmpeg.py:141`）。
- `DroppedFrameTracker`：30 秒窗口内丢 5 帧就发 notice，明确告诉用户“处理跟不上了”，而不是静默丢（`frigate/video/detect.py:68`）。
- `FrigateProcess` 统一设置进程优先级、退出事件、日志配置，避免子进程野跑。

> **对我们的直接启示**：我们的队列丢弃目前是静默的。应补 `drop_reason`、每路 watchdog、重启 grace，并把“处理落后”变成可见告警。

---

## 3. Frigate 可借鉴清单

| 编号 | 借鉴点 | 我们现状 | 落地方式 | 收益 | 优先级 | 工作量 |
|---|---|---|---|---|---|---|
| F1 | 共享内存帧 + 只传 ID | 每帧 JPEG 编码后进 `mp.Queue` | `FrameRef` + `SharedMemory` 环；推理请求只传 `frame_id` | 去掉每帧每模型的 JPEG 编解码和拷贝 | P0/P1 | 2~3 周 |
| F2 | 帧队列 2 格 + 丢旧保新 | `deque(maxlen=2)` 但仍编码/入队 | 队列满直接丢最旧，记录 `drop_reason` | 延迟不累积，实时性优先 | P0 | 3 天 |
| F3 | 运动门控 + 区域裁剪 | 有运动检测，但仍整帧推理 | 运动框聚类 → region → 裁剪缩放 → 推理 | 单帧像素量降一个数量级 | P1 | 2~3 周 |
| F4 | 静止目标降频 | 无 | `stationary.interval/threshold`，静止目标隔 N 帧复检 | 减少重复推理 | P1 | 1 周 |
| F5 | 检测器插件化 | `engines/*` 硬编码 + `AlgorithmModel` 字段 | `DetectorPlugin` 注册表 + 能力声明 + 运行时依赖 | 新增模型不改核心 | P1/P4 | 3~4 周 |
| F6 | review severity + cutoff + required_zones | 单一报警流，每路全局节流 | 报警加 `severity/cutoff_time/required_zones`，同摄像头事件不重叠 | 报警可复核、不刷屏 | P2 | 2 周 |
| F7 | diff-based persistence | 每条报警都查一次、写一次 | 内存态 + 只在关键字段变化时 upsert | 写放大降一个数量级 | P0/P2 | 3 天 |
| F8 | 录像分层保留 | 每路一个 ffmpeg 常开 | 媒体节点统一录制；all/motion/active_objects；pre/post；子码流 | 降 CPU、降存储、可扩展 | P3/P4 | 3 周 |
| F9 | 配置 schema + 热更新 | `config.json` 全局单例 | Pydantic/JSON Schema + 按摄像头订阅 + 版本号 | 改配置不重启 | P3 | 2 周 |
| F10 | watchdog + drop notice | 无 | 每路/每角色状态、陈旧检测、重启 grace、丢弃告警 | 故障可定位 | P0 | 1 周 |
| F11 | restream / go2rtc | 单 ZLM，客户端可能重复回源 | 媒体节点统一重流，RTSP/WebRTC/MSE 多端共享 | 降低源站压力 | P3 | 2 周 |
| F12 | 语义搜索 / GenAI / 人脸车牌 | 无 | 作为独立 enrichment 服务，异步挂到事件上 | 产品差异化 | P6/产品线 | 4~8 周 |

---

## 4. DeepCamera 架构解剖

### 4.1 算法即技能

DeepCamera 把一个 AI 能力封装成一个自包含目录：

```
skills/<category>/<skill-name>/
├── SKILL.md              # YAML frontmatter：name/version/entry/deploy/requirements/parameters/capabilities
├── config.yaml           # 给 UI 的参数 schema
├── deploy.sh             # 零假设安装脚本
├── requirements.txt
├── requirements_cuda.txt
├── requirements_rocm.txt
├── requirements_mps.txt
├── requirements_cpu.txt
├── scripts/main.py       # 入口
└── tests/
```

`SKILL.md` 的 frontmatter 同时是**机器契约**和**人类/LLM 文档**：

```yaml
name: yolo-detection-2026
version: 2.0.0
entry: scripts/detect.py
deploy: deploy.sh
requirements:
  python: ">=3.9"
  ultralytics: ">=8.3.0"
  platforms: ["linux", "macos", "windows"]
parameters:
  - name: model_size
    type: select
    options: ["nano", "small", "medium", "large"]
    default: "nano"
  - name: fps
    type: select
    options: [0.2, 0.5, 1, 3, 5, 15]
    default: 5
capabilities:
  object_detection:
    script: scripts/detect.py
```

配套的 `skills.json` 是全局注册表，声明 `id/version/category/path/platforms/requirements/capabilities/ui_unlocks`。

> **对我们的直接启示**：我们的算法接入是“数据库字段 + 后端 if-else + 硬编码引擎”。应该把算法变成“带 manifest 的部署单元”：参数 schema、能力声明、硬件要求、版本、健康检查、性能统计全部自带。这样新增算法是“安装一个技能”，不是“改一遍后端”。

### 4.2 统一推理契约（JSONL）

DeepCamera 的技能协议是 JSON Lines，stdin/stdout 各一条流：

```jsonl
// Aegis → Skill
{"event":"frame","frame_id":42,"camera_id":"front_door","timestamp":"2026-03-01T14:30:00Z","frame_path":"/tmp/aegis_detection/frame_front_door.jpg","width":1920,"height":1080}

// Skill → Aegis
{"event":"ready","model":"yolo2026n","device":"mps","classes":80,"fps":5}
{"event":"detections","frame_id":42,"camera_id":"front_door","objects":[{"class":"person","confidence":0.92,"bbox":[100,50,300,400]}]}
{"event":"error","frame_id":42,"message":"...","retriable":true}
{"event":"perf_stats","total_frames":50,"timings_ms":{"inference":{"avg":12.5,"p50":11.9,"p95":18.2,"p99":24.0}}}
```

协议里有四个值得抄的设计：

1. **`frame_id` 关联请求/响应**，天然支持乱序、超时、丢弃。
2. **`retriable` 错误语义**，调用方知道下一帧能不能继续。
3. **`perf_stats` 内建**，p50/p95/p99 随结果一起上报，不需要额外探针。
4. **请求-响应式背压**：Aegis 发一帧、等结果、再发下一帧；技能慢就自动丢帧，**永远用最新帧**。

> **注意**：JSONL + JPEG 文件适合边缘和第三方插件，不适合我们 1000 帧/秒的内部主链路。我们应该抄**契约字段**，传输换成 gRPC/共享内存；只在“第三方算法接入/边缘盒子”场景保留 JSONL 适配器。

### 4.3 Frame Governor

- 前端/后端统一按 FPS 预设取帧：0.2 / 0.5 / 1 / 3 / 5 / 15。
- 检测与 VLM 分析并行，检测不被大模型阻塞。
- 只保留最新帧，慢消费者不会造成延迟累积。

> **对我们的直接启示**：这正是我们 P1 要做的“帧新鲜度 + 背压”。可以把它产品化为“每路分析档位”，而不是暴露一个难以理解的 `analysisTargetFps` 数字。

### 4.4 HardwareEnv：一次编写，多后端运行

`skills/lib/env_config.py` 定义 `BACKEND_SPECS`：

| 后端 | 导出格式 | 运行时 |
|---|---|---|
| NVIDIA | TensorRT `.engine` | CUDA |
| AMD | PyTorch `.pt` | ROCm |
| Apple | ONNX / CoreML | CoreML EP（GPU/ANE） |
| Intel | OpenVINO IR | OpenVINO |
| CPU | ONNX | ONNX Runtime |

能力：

- `HardwareEnv.detect()` 自动探测 CUDA / ROCm / MPS / Intel / CPU。
- `load_optimized()` 优先加载已缓存的优化产物，失败回退 PyTorch。
- 导出产物按模型名缓存，避免每次启动重新转换。
- 明确记录“模型实际加载在哪个设备”，用于统计和排障。

> **对我们的直接启示**：我们的模型部署是“每个环境手工装依赖、手工选 engine”。应建立**模型产物流水线**：ONNX 为中间格式，按目标硬件构建 TensorRT/CoreML/OpenVINO/RKNN 产物，带 hash、版本、设备要求，推理服务只按 manifest 加载。

### 4.5 技能商店与安装

- `skills.json` 是目录；Aegis 的 Skill Store 按分类浏览、安装、配置。
- 安装不是脆弱的 shell 脚本，而是“LLM 读 SKILL.md → 探测硬件 → 装依赖 → smoke test → 确定启动命令”。
- `deploy.sh` 用 JSONL 输出安装进度，UI 可实时展示。
- 平台注入 `AEGIS_SKILL_PARAMS`、`AEGIS_GATEWAY_URL`、`AEGIS_VLM_URL` 等环境变量，技能不接触密钥。

> **对我们的直接启示**：如果我们要做“算法市场/行业算法包”，这套 manifest + registry + 安装/验活流程可以直接借鉴；但安装器不必用 LLM，确定性脚本 + 健康检查更适合生产。

### 4.6 功能面

| 类别 | 能力 | 对我们的价值 |
|---|---|---|
| 检测 | YOLO 2026、Coral TPU、OpenVINO | 多硬件、多模型 |
| 分析 | VLM 场景理解（Qwen/DeepSeek/SmolVLM/LLaVA） | 复杂场景语义报警 |
| 识别 | 人脸、ReID、车牌 | 行业功能 |
| 行为 | 跌倒、停车、入侵 | 垂直场景 |
| 隐私 | 深度图匿名化、模糊/像素化 | 合规差异化 |
| 分割 | SAM2 交互式分割 | 标注/精细规则 |
| 标注/训练 | 自动标注、YOLO 微调、导出部署 | 数据闭环 |
| 接入 | 多品牌摄像头、go2rtc、RTSP | 接入生态 |
| 通知 | Telegram/Discord/Slack、MQTT/Webhook/HA | 通知通道 |

---

## 5. DeepCamera 可借鉴清单

| 编号 | 借鉴点 | 我们现状 | 落地方式 | 收益 | 优先级 | 工作量 |
|---|---|---|---|---|---|---|
| D1 | 算法即技能（manifest + params + capabilities + version） | `AlgorithmModel` 字段 + 硬编码引擎 | `algorithm.yaml` + 参数 schema + 能力声明 + 版本 | 新增算法不改核心 | P1/P4 | 3~4 周 |
| D2 | 统一推理契约（frame_id/camera_id/timestamp/objects/perf_stats/retriable） | 自定义 dict，字段不统一 | 定义 proto/JSON Schema，内部 gRPC，边缘保留 JSONL | 可观测、可替换、可超时 | P1 | 1~2 周 |
| D3 | 硬件自动适配 + 模型产物缓存 | 手工装依赖、手工选 engine | 模型注册中心 + ONNX→TensorRT/CoreML/OpenVINO/RKNN 构建 | 一套模型多端部署 | P4 | 4~6 周 |
| D4 | Frame Governor + 最新帧语义 | 队列满阻塞/丢弃无策略 | 每路档位 + 只保留最新帧 + drop_reason | 延迟不累积 | P1 | 1 周 |
| D5 | 技能注册表/版本/健康/性能统计 | 无 | `algorithm_registry` + 心跳 + p50/p95/p99 | 灰度、回滚、容量规划 | P4 | 3 周 |
| D6 | 边缘-云分层 | 单机 Web + 分析 | Edge Cell 本地闭环，云侧只做控制/汇总 | 弱网可用、隐私合规 | P5 | 持续 |
| D7 | 隐私变换（深度图匿名化） | 无 | 独立 transform 技能，按策略挂到直播/录像 | 合规差异化 | 产品线 | 4 周 |
| D8 | 标注-训练-部署闭环 | 无 | 事件截图 → 标注 → 微调 → 发布模型 | 行业模型迭代 | 产品线 | 6~8 周 |
| D9 | 多品牌接入 + 消息通道 | ONVIF/GB28181/RTSP | 摄像头 provider 适配 + Webhook/MQTT/企微/钉钉 | 接入与通知生态 | P3/P6 | 2~4 周 |

---

## 6. 两者对比

| 维度 | Frigate | DeepCamera | 我们的目标 |
|---|---|---|---|
| 定位 | 单机本地 NVR | 边缘 AI 技能平台 | 多租户视频 AI 平台 |
| 部署 | 单容器/单机 | Docker/CLI/桌面 | Cell + K8s |
| 进程模型 | 每路 capture+tracker，检测器共享 | 每技能子进程 | 采集/解码/推理/规则/报警分层 |
| 帧传输 | 共享内存 + 只传 ID | JPEG 文件 + JSONL | 共享内存/gRPC，帧不进总线 |
| 推理调度 | 运动门控 + 单检测器串行 | 请求-响应 + 最新帧 | 动态批处理 + deadline + 背压 |
| 事件模型 | tracked object + review item（alert/detection） | 仅检测结果 | 报警事件 + 合并事件 + 复核 |
| 录像 | 分层保留 + 子码流 + 导出 | 无 | 媒体节点统一录制 + 分层保留 |
| 配置 | Pydantic schema + 热更新 | SKILL.md/config.yaml | schema + 版本 + 灰度 |
| 扩展方式 | 检测器插件 | 技能包 | 协议驱动 + 算法技能 |
| 硬件 | 多加速器插件 | 自动探测 + 多后端导出 | 模型产物流水线 |
| 多租户 | 无 | 无 | 必须原生支持 |
| 国标 | 无 | 无 | 必须原生支持 |
| 数据库 | SQLite | 无/轻量 | PostgreSQL + ClickHouse |

---

## 7. 融合后的目标形态

```mermaid
flowchart TB
    subgraph Edge[接入 / 媒体 Cell]
        CAM[摄像头] --> ING[Stream Ingest]
        ING --> SHM[(共享内存帧环)]
        SHM --> GOV[Frame Governor<br/>档位 + 最新帧]
        ING --> REC[统一录制<br/>all/motion/active_objects]
        ING --> RESTREAM[重流 RTSP/WebRTC/MSE]
    end

    subgraph AI[分析面]
        GOV --> REGION[运动门控 + 区域裁剪]
        REGION --> SCH[分析调度器<br/>deadline + 租约]
        SCH --> BATCH[动态批处理]
        BATCH --> TRT[Triton / Detector 插件]
        TRT --> RULE[规则引擎]
    end

    subgraph Skill[算法技能面]
        MANIFEST[SKILL.md / algorithm.yaml] --> REG[技能注册表]
        REG --> SCH
        ART[模型产物<br/>TensorRT/CoreML/OpenVINO] --> TRT
    end

    subgraph Event[事件面]
        RULE --> OB[(Outbox)]
        OB --> ALARM[报警服务<br/>severity/cutoff/zones]
        OB --> REVIEW[复核聚合<br/>同路不重叠]
        ALARM --> NOTIFY[通知/SSE/Webhook]
        REVIEW --> UI[时间线/检索]
    end

    subgraph Control[控制面]
        API[Control API] --> PG[(PostgreSQL)]
        API --> LEASE[(租约)]
    end
```

一句话：**帧走共享内存，算走技能契约，事走 Outbox；三层都不要互相穿透。**

---

## 8. 对整改计划的具体修订

### 8.1 P0 增补

- 增加 F1 的 spike：先在一路摄像头上验证“共享内存帧 + 只传 `frame_id`”，对比 JPEG 路径的 CPU 和延迟。
- 增加 F2：帧队列固定 2 格，满则丢最旧，记录 `drop_reason`。
- 增加 F7：报警写入改为“内存态 diff + upsert”，去掉每条报警的 `StreamModel.get()`。
- 增加 F10：每路 watchdog + 重启 grace + 丢弃告警。

工期从 3 周调整为 **4 周**。

### 8.2 P1 增补

- 增加 F3：运动框聚类 + region 裁剪，替代整帧推理。
- 增加 F4：静止目标降频复检。
- 增加 F5 的接口层：`DetectorPlugin` 抽象先落地，具体后端可以后补。
- 增加 D1 的 MVP：`algorithm.yaml` manifest + 参数 schema，先覆盖现有 YOLO/ONNX/D-FINE。
- 增加 D2：统一推理契约（`frame_id/camera_id/timestamp/objects/perf_stats/retriable`）。
- 增加 D4：每路 Frame Governor + 最新帧语义。

工期从 5 周调整为 **6 周**。

### 8.3 P2 增补

- 增加 F6：`severity`（alert/detection）、`cutoff_time`、`required_zones`、同摄像头 review item 不重叠。
- 增加 F7 的读侧：事件时间线 + diff 持久化。
- 报警 schema 增加 `model_version/frame_id/rule_version`，保证可追溯。

工期从 5 周调整为 **6 周**。

### 8.4 P3 增补

- 增加 F8：录像分层保留（all/motion/active_objects）、pre/post capture、子码流。
- 增加 F9：配置 schema + 热更新 + 版本号。
- 增加 F11：媒体节点统一重流，RTSP/WebRTC/MSE 多端共享。

### 8.5 P4 增补

- 增加 D3：模型产物流水线（ONNX 中间格式 → 目标硬件产物 + hash + 设备要求）。
- 增加 D5：技能注册表、版本、健康检查、性能统计。
- 明确“技能是部署单元，不是每路进程”：一个技能进程服务多路，按 batch/并发扩展。

### 8.6 P5 增补

- 增加 D6：Edge Cell 本地闭环（断网可分析、可报警、可缓存），云侧只做控制与汇总。
- 容量模型增加“每 Cell 的硬件矩阵”：GPU 型号、支持的模型产物、最大 batch、最大流数。

---

## 9. 不建议照搬的点

| 不建议 | 原因 |
|---|---|
| **Frigate 的 per-camera 进程模型** | 它的每路进程只做轻量跟踪；我们的每路进程做解码+推理+编码+写库，照搬会把重活重新分散 |
| **Frigate 的单检测器串行** | 它靠运动门控把 QPS 压低；我们 1000 帧/秒必须动态批处理 |
| **Frigate 的 SQLite** | 单机可以，多实例/多租户不行；我们用 PostgreSQL |
| **DeepCamera 的 JSONL + JPEG 文件传输** | 适合边缘/第三方插件；1000 fps 主链路必须共享内存/gRPC |
| **DeepCamera 的 Celery 遗留架构** | 老架构，不适合实时视频 |
| **把 MQTT 当内部总线** | Frigate 的 MQTT 主要用于对接 Home Assistant；内部用 ZMQ/共享内存。我们用 Outbox/gRPC |
| **每个技能每路一个进程** | 技能是部署单元，一个技能进程应服务多路，靠 batch/并发扩展 |
| **为了“技能化”引入 LLM 安装器** | 生产环境要确定性；manifest + 脚本 + 健康检查足够 |

---

## 10. 30 / 60 / 90 天落地建议

| 阶段 | 目标 | 具体动作 | 验收 |
|---|---|---|---|
| **30 天** | 止血 + 契约 | P0 全部；F1 spike；F2/F7/F10；D2 契约草稿；D4 档位设计 | 推理吞吐 ≥ 5 倍基线；200 路 1 fps 无积压；丢弃有原因 |
| **60 天** | 调度 + 技能 MVP | P1；F3/F4/F5 接口；D1 manifest MVP；region 检测上线 | T1（200 路分析）24 h 稳定；P95 端到端 < 3 s |
| **90 天** | 报警 + 产物 | P2；F6/F8；D3 产物流水线 MVP；D5 注册表 | 报警零丢失/零重复；100 条/秒持续 30 min；模型可灰度回滚 |

---

## 11. 关键文件索引

### Frigate

| 主题 | 文件 |
|---|---|
| 帧采集/共享内存/看门狗 | `frigate/video/ffmpeg.py` |
| 运动门控/区域/跟踪循环 | `frigate/video/detect.py` |
| 检测器抽象/插件 | `frigate/detectors/detection_api.py`、`frigate/detectors/plugins/` |
| 检测进程/共享内存/信号 | `frigate/object_detection/base.py`、`frigate/comms/object_detector_signaler.py` |
| 事件生命周期/写库 diff | `frigate/events/maintainer.py` |
| 复核聚合/severity | `frigate/review/maintainer.py`、`frigate/review/types.py` |
| 录像保留 | `frigate/record/maintainer.py`、`frigate/config/camera/record.py` |
| 复核配置 | `frigate/config/camera/review.py` |
| 配置热更新 | `frigate/config/camera/updater.py` |
| 内部通信 | `frigate/comms/dispatcher.py`、`frigate/comms/zmq_proxy.py` |
| 进程启动 | `frigate/app.py` |

### DeepCamera

| 主题 | 文件 |
|---|---|
| 技能清单规范 | `docs/skill-development.md`、`SKILL.md` |
| 推理协议 | `docs/detection-protocol.md` |
| 平台参数注入 | `docs/skill-params.md` |
| 硬件自动适配 | `skills/lib/env_config.py` |
| 技能注册表 | `skills.json` |
| 流水线说明 | `docs/pipeline.md` |
| 功能清单 | `docs/DeepCamera_Features.md` |

---

## 12. 最终判断

Frigate 证明了一件事：**在单机范围内，把帧路径做对，比堆模型和堆进程更重要。** 它用共享内存、2 格队列、运动门控和区域检测，把“每路 25 fps 全帧推理”变成了“每路每秒几次小区域推理”。

DeepCamera 证明了另一件事：**算法接入的瓶颈不在模型，而在契约。** 只要 manifest、参数、能力、硬件后端、健康与性能统计都标准化，新增算法就可以像装插件一样完成。

我们的整改计划应该吸收这两点：

1. **先把帧路径从“JPEG + 队列 + 单转发线程”改成“共享内存 + 区域 + 异步批处理”**，这是数量级的收益。
2. **再把算法从“数据库字段 + if-else”改成“技能 manifest + 统一契约”**，这是工程效率和生态的收益。
3. **最后把报警从“单线程写库”改成“review 语义 + outbox + 幂等消费”**，这是正确性和可运营性的收益。

三者都做完，才谈得上“大并发、高效率”。
