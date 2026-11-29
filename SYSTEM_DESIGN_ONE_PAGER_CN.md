# 潮汐·明鉴 · 目标系统设计（一页版）

> 版本：1.1  
> 日期：2026-11-21  
> 产品：本地离线 AI 视频分析系统，直连摄像头，替代人看监控  
> 部署：单机起步，可横向扩展；不绑定 GPU 厂商、CPU 架构与整机型号  
> 目标：任意 N 路摄像头、任意组合检测项、任意可用硬件，编译成可控的物理推理计划  
> 关联：`GREENFIELD_ARCHITECTURE_CN.md`（详细版）、`FRIGATE_DEEPCAMERA_BENCHMARK_CN.md`（机制参考）、`VIBECAM_BASE_ASSESSMENT_CN.md`（领域资产）

---

## 0. 一句话设计

**用“一个控制面 + N 个计算节点 + 三条数据面 + 一个能力编译器”，把摄像头和任意检测项，编译成与硬件无关的逻辑计划，再落到具体节点上执行。**

单机部署时，控制面与计算节点合并到同一台机器，进程与接口不变；多机部署时，只是把节点角色拆开，不重写业务代码。

三条数据面：

1. **实时链路**：采样 → 计划 → 批处理 → 推理 → 跟踪 → 规则 → L3 → 报警。
2. **录像/回放链路**：媒体节点录制 → 分段索引 → 回放/导出。
3. **学习链路**：事件/样本 → 自动标注 → 人工校验 → 训练 → 评估 → 模型版本 → 计划重编。

---

## 1. 设计思路：四件事分离

不要把“摄像头、模型、检测项、报警”揉成一个 pipeline。拆成四个问题：

| 问题 | 抽象 | 职责 |
|---|---|---|
| **看什么** | `DetectionItem` + `CameraProfile` | 业务要检测什么、每路启用哪些项、区域/阈值/采样 |
| **谁能看** | `Model` + `ModelCapability` | 每个模型覆盖哪些检测项、输入/批/延迟/显存/版本 |
| **怎么看** | `InferencePlan` + Scheduler | 把 items 编译成最少的前向集合，按 deadline/优先级/批处理执行 |
| **看完怎么判断** | Tracker + Rules + L3 + Knowledge | 时序/区域规则、基线/标注/同期对比、知识库、VLM，确认后才报警 |

这四件事定清楚，**路数、模型数量、硬件都可以变**；系统不需要知道“5”这个数字。

---

## 2. 总体架构

```mermaid
flowchart TB
    subgraph Control[控制面]
        API[API / Web]
        REG[模型/能力注册表]
        ITEM[检测项目录]
        PLAN[计划编译器]
        PLACE[放置/调度器]
        NODE[节点注册表]
        PACK[能力包]
        DB[(控制库<br/>SQLite/PG)]
    end

    subgraph NodeA[计算节点 A（可多台）]
        AGENT[节点代理<br/>心跳/能力上报]
        ZLM[ZLM<br/>一路只拉一次]
        REC[录像/分段]
        SNAP[快照/低帧率采样]
        SAMPLER[采样器]
        SCHED[本地调度]
        BATCH[动态批处理]
        INFER[推理后端<br/>TensorRT/ORT/ROCm/OpenVINO/CPU]
        TRACK[跟踪器]
        RULE[规则引擎]
        VERIFY[L3 校验]
        KNOW[知识库]
        VLM[VLM 复核]
        OUTBOX[(本地 Outbox)]
        ALARM[报警/合并]
        NOTIFY[通知/SSE]
        REVIEW[复核/驳回]
    end

    CAM[摄像头] --> ZLM
    ZLM --> SNAP --> SAMPLER
    ZLM --> REC
    AGENT --> NODE
    NODE --> PLACE --> PLAN
    SAMPLER --> SCHED --> BATCH --> INFER
    INFER --> TRACK --> RULE --> VERIFY
    VERIFY --> KNOW
    VERIFY --> VLM
    VERIFY --> OUTBOX --> ALARM --> NOTIFY
    ALARM --> REVIEW
    ITEM --> PLAN
    REG --> PLAN
    PLAN --> SCHED
    PACK --> REG
    API --> DB
    ALARM --> DB
    REVIEW --> DB
```

控制面只做“决策”，不碰视频帧；计算节点只做“执行”，不依赖控制面在线。控制面宕机时，节点按最后一次计划继续跑，事件先落本地 Outbox。

---

## 3. 核心抽象

### 3.1 检测项 `DetectionItem`

业务可判的一类隐患/事件，不是模型。

```yaml
item:
  id: PPE-001
  name: 未佩戴安全帽
  level: L2
  detect: [DET]
  model_group: MG-PPE
  camera_req: [人员通道近景, 作业面全景]
  verify: [none, labeled]
```

### 3.2 模型能力 `ModelCapability`

模型能覆盖哪些 item，以及在什么硬件上、什么成本。

```yaml
model:
  id: mg-ppe-v3
  type: multi_label          # multi_label / single_class / detector+head
  covers: [PPE-001, PPE-002, PPE-003]
  input: 640x640
  max_batch: 16
  latency_ms: 8
  memory_mb: 600
  backend: tensorrt
  version: 3.1.0
```

### 3.3 推理计划 `InferencePlan`

某路摄像头在“当前 items + 当前模型版本 + 当前硬件预算”下，实际执行什么。

```yaml
plan:
  camera_id: cam-001
  items: [PPE-001, PPE-002, FIRE-001, GEN-002, GEN-003]
  executions:
    - {model: mg-ppe-v3, covers: [PPE-001, PPE-002], batch_key: "mg-ppe-v3@640"}
    - {model: mg-fire-v2, covers: [FIRE-001], batch_key: "mg-fire-v2@640"}
    - {model: mg-gen-v1, covers: [GEN-002, GEN-003], batch_key: "mg-gen-v1@640"}
  forwards_per_frame: 3
  est_latency_ms: 24
  est_memory_mb: 1800
```

### 3.4 摄像头配置 `CameraProfile`

```yaml
camera_profile:
  camera_id: cam-001
  scene: SC-PIT
  ingest:
    stream: sub                 # main / sub / third
    source: rtsp                # rtsp / gb28181 / file
    decode: snapshot            # snapshot / stream
    expected_fps: 5
    keyframe_hint_ms: 1000      # 用于估算快照延迟，不是硬约束
    transcode: false
    analysis_bucket: 960x544    # 仅允许注册表中的桶
  items: [PIT-001, PIT-002, PIT-004, PPE-001, PPE-002, EDGE-001]
  sampling: {continuous_fps: 0.2, event_fps: 1.0}
  zones: [...]
  thresholds: {MG-PIT: 0.45, MG-PPE: 0.55}
  camera_check: {passed: true, min_pixels_per_object: 48}
```

### 3.5 接入与分辨率归一化

摄像头分辨率不统一是常态，不能假设“接入即 1080p”。处理原则是**接入、分析、模型三层解耦**：

| 层 | 关心什么 | 配置归属 |
|---|---|---|
| 接入 | 码流、协议、编码、GOP、原生分辨率、帧率 | `CameraProfile.ingest` |
| 分析 | 用哪个码流、多少 fps、缩放到哪个桶、ROI | `CameraProfile.sampling` / `zones` |
| 模型 | 固定输入尺寸、归一化方式、输出头 | `ModelCapability` |

四条硬规则：

1. **分析分辨率必须落到桶**，例如 `640x640`、`960x544`、`1280x736`。任意尺寸会让动态批处理退化成 batch=1，吞吐直接掉一个数量级。桶由模型输入和硬件预算共同决定，注册表管理，前端只能选不能填。
2. **几何变换用 letterbox**（等比缩放 + padding），不做拉伸。拉伸会让小目标变形，检测指标和像素阈值全部失真。
3. **ROI、越线、区域、像素阈值全部存归一化坐标 `0~1`**，并绑定原始帧坐标系。换分辨率、换码流、换模型桶时，区域不用重画，检测框反变换回原始坐标再算面积/速度/停留时间。
4. **接入自检不通过就不允许启用检测项**。核心指标是 `min_pixels_per_object`：按该路原生分辨率、目标典型尺寸、分析桶，算出目标在模型输入里还剩多少像素；低于阈值就自动升桶，或提示“这路必须用主码流/更高分辨率/更近的机位”。

录制与证据链不受分析分辨率影响：**原始分辨率录制，低分辨率分析，报警证据取原始帧裁剪 + 标注叠加**。自动标注和训练也基于原始帧裁剪，标签存原始帧归一化坐标，因此换推理桶不需要重标。

成本要按像素算，不能按“路”算：`1080p` 与 `4K` 差 4 倍。容量合同里应同时统计 `Σ(w×h×fps)` 和按桶聚合的前向数；混合分辨率场景下，把同一桶的请求合批，不同桶各自成批。

### 3.6 硬件能力 `HardwareProfile`

目标机器可能是 GB10、AI Max+395、x86 + 独显、ARM + NPU，甚至纯 CPU。系统不猜硬件，只读节点上报的能力清单：

```yaml
node:
  id: node-01
  arch: x86_64            # x86_64 / aarch64
  cpu_cores: 32
  ram_gb: 128
  accelerators:
    - vendor: nvidia
      kind: gpu
      model: GB10
      memory_gb: 128
      memory_type: unified
      bandwidth_gbps: 273
      codecs: [h264_decode, h265_decode, h264_encode]
      runtimes: [tensorrt-10, onnxruntime-cuda]
    - vendor: amd
      kind: igpu
      model: Radeon 8060S
      memory_gb: 96
      memory_type: unified
      bandwidth_gbps: 256
      runtimes: [onnxruntime-rocm, migraphx, vulkan]
  benchmarks:
    - {model: mg-ppe-v3, bucket: 960x544, backend: tensorrt, batch: 8, p95_ms: 11.2}
```

三条规则：

1. **能力清单里必须有实测数据**，不能只写型号。计划编译器按 `benchmarks.p95_ms` 和显存预算选后端，不按参数表猜。
2. **不同精度分开记**：FP16 / FP8 / INT8 的吞吐和精度损失都不同；同一模型在不同后端上可能差一个数量级。
3. **解码能力单独记**：`NVDEC/NVENC`、`VAAPI`、`V4L2`、`VideoToolbox` 的数量决定能同时解多少路，往往比算力更早成为瓶颈。

`RuntimeBackend` 统一接口：

```
capabilities() -> {precisions, dynamic_batch, max_batch, zero_copy, codecs}
load(model_artifact, precision, bucket) -> handle
infer(handle, tensors) -> outputs
release(handle)
```

控制面、规则、事件、UI 不得出现 `cuda`、`tensorrt`、`rocm` 这类词；它们只出现在后端插件和节点能力里。

---

## 4. 计划编译器：系统的“大脑”

### 4.1 输入/输出

```
输入：camera_profile.items + model registry + hardware budget
输出：InferencePlan（executions / forwards_per_frame / est_latency / est_memory）
```

### 4.2 编译步骤

1. 找到 `covers` 与 items 有交集的模型。
2. 做带权集合覆盖：优先“覆盖多、成本低、显存够”的模型。
3. 超集模型只保留需要的输出头。
4. 没有模型覆盖的 item → `unsupported`，前端明确提示。
5. 按 `(items, model_versions, budget)` 缓存计划；模型变更时失效重编。

### 4.3 同一组业务需求，成本可能差 5 倍

| 模型供给 | 每帧前向 |
|---|---:|
| 1 个多标签模型覆盖 5 项 | 1 |
| 3 个混合模型 | 3 |
| 5 个单类模型 | 5 |

**所以容量规划看 `plan.forwards_per_frame`，不看“每路几项”。**

### 4.4 两级编译：逻辑计划 → 节点计划

多机与多硬件下，计划必须分两级，否则业务配置会被机器绑死：

| 级别 | 输入 | 输出 | 是否含硬件 |
|---|---|---|---|
| `LogicalPlan` | items + 模型能力注册表 | 需要跑哪些模型组、每帧几次前向、哪些 item 不支持 | 否 |
| `NodePlan` | LogicalPlan + 节点 `HardwareProfile` + 实测 benchmarks | 后端、精度、桶、batch、显存、P95 延迟 | 是 |

同一路配置在 GB10 上可能编译成 `TensorRT FP16 / batch 16 / 960x544`，在 AI Max+395 上编译成 `ONNX-ROCm FP16 / batch 4 / 640x640`；业务层完全不变，只是 `NodePlan` 不同。

重编触发条件：模型版本变化、摄像头 items 变化、节点 benchmarks/驱动变化、放置变更。缓存键分别是 `(items, model_versions)` 和 `(logical_plan_id, node_inventory_version)`。

放置器用 `LogicalPlan` 估算负载，用节点实测容量做装箱；编译失败（无后端、显存不够、超过延迟预算）必须返回明确原因，不能静默降级。

---

## 5. 拓扑：节点角色化，单机可折叠

**同一套二进制，按角色启动。** 单机部署时所有角色同机运行；多机部署时把角色拆开，代码路径不变。

| 角色 | 职责 | 数量 | 关键约束 |
|---|---|---:|---|
| `control` | API、注册表、计划编译、放置、查询、UI | 1（HA 时 2） | 不碰视频帧 |
| `compute` | 媒体、采样、推理、跟踪、规则、L3 | N | 按摄像头分片 |
| `train` | 自动标注、训练、评估 | 0~1 | 离线，可与 compute 分时复用 |

`compute` 节点内的进程：

| 进程 | 职责 | 数量 | 关键约束 |
|---|---|---:|---|
| `agent` | 心跳、能力上报、计划接收、健康检查 | 1 | 控制面失联时继续跑 |
| `media` | ZLM 拉流/重流/录像/快照 | 1 | 一路只拉一次 |
| `sampler` | 采样、帧治理、事件 burst | 2~4 | 每进程 10~25 路 |
| `inference` | 模型加载、批处理、前向 | 1/加速器 | 后端插件化，batch 8~16 |
| `rules` | 跟踪、区域/时序规则 | 2~4 | 按摄像头分片 |
| `review` | L3 校验、VLM、知识库 | 1~2 | 低优先级、限流 |
| `events` | Outbox、报警、通知 | 1 写 + 1 通知 | 节点内单写者 |

| 场景 | 部署形态 | 数据库 |
|---|---|---|
| 单机 | control + compute 同机 | SQLite WAL |
| 2~3 台 | 1 control + N compute | 控制库 PostgreSQL，节点本地 SQLite 缓冲 |
| 更多 | control 主备 + N compute | PostgreSQL + 对象存储（可选） |

多机六条硬规则：

1. **摄像头只归属一个媒体节点**，保证一路只拉一次；分析与媒体同节点优先，跨节点只传压缩后的 ROI/低帧率证据，不传原始流。
2. **放置按实测容量做装箱**：像素吞吐、显存、已加载模型、网络带宽四个维度；优先“模型已驻留”的节点，避免频繁换模。
3. **模型副本按节点算，不按摄像头算**：一个节点加载一份权重，服务该节点所有摄像头。
4. **节点故障以租约判定**：心跳 3 s、租约 10 s；失联后重新放置摄像头；事件至少一次投递 + `idempotency_key` 去重。
5. **控制面可离线**：节点按最后一次计划继续执行，事件先落本地 Outbox，恢复后补传。
6. **不假设共享文件系统**：录像/证据留本地，归档可选 S3/MinIO；跨节点只同步元数据。

通信：

- 节点内：Unix socket + 共享内存（burst 零拷贝）。
- 节点间：控制与事件用 HTTP/JSON，高频可选 gRPC；帧只在必要时跨节点，且必须限帧率、限分辨率。
- 时间：强制 NTP/chrony，事件存 UTC + `node_id`；跨节点排序不依赖本地时钟。
- **仍不引入 Kafka/Redis/K8s。** 多机靠“控制面 + 节点代理 + Outbox”，不靠重型中间件。

### 5.1 外部接口策略

外部接口可以重写，因此不再背历史包袱：**API 先行，资源化，版本化**。

- 统一前缀 `/api/v1`，OpenAPI 自动生成，前端和第三方都按契约开发。
- 资源：`cameras`、`streams`、`items`、`models`、`plans`、`nodes`、`events`、`alarms`、`reviews`、`recordings`、`datasets`、`training-runs`。
- 写接口支持 `Idempotency-Key`；列表用游标分页；实时通知用 SSE，第三方回调用 webhook。
- 旧 `/open/*` 如仍需保留，只做一层无状态适配器，映射到新 API；确认无调用方后直接删除。
- 版本策略：`/api/v1` 内只做向后兼容的新增；破坏性变更升 `/api/v2`，旧版本至少保留一个发布周期。

---

## 6. 数据模型

### 6.1 配置域

| 表 | 关键字段 |
|---|---|
| `node` | id, role, arch, state, last_heartbeat, control_endpoint |
| `node_inventory` | node_id, cpu, ram, accelerators_json, codecs_json, runtimes_json, benchmarks_json |
| `camera_assignment` | camera_id, media_node_id, compute_node_id, state, lease_until |
| `model_replica` | model_id, node_id, precision, state, loaded_at, memory_mb |
| `placement` | camera_id, node_id, score, pixel_budget, reason, decided_at |
| `camera` | id, name, source_url, protocol, state, media_node |
| `camera_profile` | camera_id, scene_id, items_json, zones_json, sampling_json, thresholds_json |
| `scene_preset` | id, name, items_json, camera_req |
| `detection_item` | id, name, level, detect_types, model_group, camera_req, verify |
| `model` | id, name, backend, model_file, input, batch, memory, version |
| `model_capability` | model_id, item_id, output_head, priority |
| `inference_plan` | camera_id, plan_json, forwards_per_frame, est_latency, model_versions, compiled_at |
| `capability_pack` | id, version, items, models, knowledge, scenes, requires, license, signature |

### 6.2 运行域

| 表 | 关键字段 |
|---|---|
| `alarm` | id, camera_id, item_id, severity, state, occurred_at, bbox, snapshot, model_version, idempotency_key |
| `alarm_merge` | id, camera_id, item_ids, start_time, last_trigger, end_time, count |
| `event_outbox` | id, topic, partition_key, payload, published_at, attempts |
| `review` | alarm_id, decision, reason, reviewer, reviewed_at |
| `sample` | id, camera_id, item_id, frame_uri, bbox, source_domain, evidence |
| `annotation` | sample_id, label, bbox, agreed_by, status |
| `training_run` | id, model_id, dataset_version, metrics, status |

### 6.3 存储

- 单机：SQLite WAL + 单写进程；几十路、每天几千报警足够。
- 多机：控制库 PostgreSQL；每个 compute 节点保留本地 SQLite 作为断网缓冲和事件 Outbox。
- `EventStore` 与 `NodeStore` 都走接口；业务代码不区分 SQLite/PG。
- 图片/录像/模型：节点本地 NVMe，按日期/摄像头分层；归档可接 S3/MinIO，不要求共享盘。
- 事件幂等：`(node_id, camera_id, item_id, dedupe_key, occurred_at)` 唯一约束，跨节点重放不重复报警。

---

## 7. 三条链路

### 7.1 实时链路

```
ZLM 快照/子码流
  → sampler（0.2~0.5 fps）
  → plan（forwards_per_frame）
  → scheduler（deadline/优先级）
  → batcher（按 model + resolution）
  → inference（当前节点选中的 RuntimeBackend）
  → tracker（ByteTrack/BoT-SORT）
  → rules（区域/线/滞留/计数/离岗）
  → L3（基线/标注/同期/知识库/VLM）
  → alarm
```

目标：P95 帧到报警 < 3 s；过载时丢帧不丢事件。

### 7.2 录像/回放链路

```
ZLM 主码流 → 分段录制 → 索引（camera/time）→ 回放/导出
```

保留策略：

- 主码流 7~30 天；
- 子码流长保留；
- 报警片段单独保留；
- 支持按 review item 导出。

### 7.3 学习链路

```
事件/样本 → L1 自动标注（grounding + 多模型交叉）
  → 人工校验（高置信/争议/低置信分流）
  → bbox 数据集（atlas/site 分域）
  → YOLO 训练
  → 回归评估（每项最低召回 + 最高日误报）
  → 模型版本
  → 计划重编/灰度
```

**驳回数据必须回流；没有驳回，误报率不会收敛。**

训练面是独立服务，不跑在 Web/推理进程里；数据集、任务、产物、评估、灰度的完整设计见 `CODEBASE_AUDIT_AND_TRAINING_PLAN_CN.md`。PaddleDetection 只作为可选训练后端，产物导出 ONNX 后进入统一模型注册表，不作为生产运行时依赖。

---

## 8. 容量合同

### 8.1 公式

```
N = 摄像头数
I = 每路检测项数（可变）
g = 每路计划执行数（由 plan 编译决定）
S = 采样率（fps）
R = L2→L3 触发率
q = L3 中送 VLM 的比例
T = VLM 单次耗时（秒）

F = N × g × S                  # 物理前向/秒
P = Σ(w×h×fps)                 # 解码/缩放像素吞吐，按桶分别统计
E = F × 86400 × R              # L3 事件/天
V = E × q × T / 3600           # VLM GPU·小时/天
```

`F` 决定 GPU 推理负载，`P` 决定解码与缩放负载；两者都不能只看摄像头数量。

### 8.2 参考机型

| 机型 | 计算 | 内存/带宽 | 解码 | 定位 |
|---|---|---|---|---|
| NVIDIA GB10 | 约 1 PFLOPS FP4（稀疏），20 Arm 核 | 128 GB 统一，273 GB/s | NVENC/NVDEC，数量按整机 | 50 路级首选 |
| AMD AI Max+395 | 16 Zen 5 / 40 CU RDNA 3.5 / 50 TOPS NPU | 最高 128 GB 统一，约 256 GB/s | VCN 硬编解码 | 20~30 路级；VLM 带宽不吃亏，CNN 算力明显低 |
| x86 + RTX 4090/5090 | 独显 | 24/32 GB 显存，约 1~1.8 TB/s | NVDEC/NVENC | 中等路数，显存决定模型组数量 |
| ARM + NPU（Jetson 类） | 低功耗 SoC | 共享内存 | 硬编解码 | 边缘 4~16 路 |

**注意负载类型不同，机器排序会变**：CNN 检测是算力受限，GB10 明显强于 AI Max+395；VLM/LLM 解码是带宽受限，两者带宽接近，差距会小很多。所以不能用“跑分”直接换算路数，必须用目标模型的实测 `benchmarks`。

下表以 GB10 级算力估算；AI Max+395 同负载通常要下调到约一半或更低，最终以 P0 实测为准。

| N | I（示例） | g | S | F | 判断 |
|---:|---:|---:|---:|---:|---|
| 25 | 5 | 4 | 0.5 | 50 | 轻松 |
| 50 | 5 | 4 | 0.5 | 100 | GB10 可行 |
| 100 | 5 | 4 | 0.5 | 200 | 需降采样/减组/多机 |
| 200 | 5 | 4 | 0.5 | 400 | 单节点不现实，需多机 |

L3：`R=1%, q=10%, T=3~9s` 时，50 路约 8.6 万事件/天、7.2~21.6 GPU·小时/天，可行。  
如果 `q=50%`，就是 36~108 GPU·小时/天，单卡不可行。

### 8.3 解码

- 不做 50 路 1080p25 全量解码。
- 首选 ZLM 快照或 720p/5fps 子码流，把解码降到 10~250 帧/秒。
- 事件 burst 只对候选摄像头短时解码 5~10 秒。

### 8.4 单节点内存预算（以 128 GB 统一内存为例）

| 用途 | 预算 |
|---|---:|
| OS + 服务 | 20 GB |
| 活跃模型权重（8~12 组） | 20~30 GB |
| VLM（7B~14B，FP8/INT8） | 8~16 GB |
| 帧缓冲/缓存 | 20 GB |
| 余量 | 30~40 GB |

**VLM 并发 1~2 路；L2 检测优先，L3 低优先级可中断。** 显存/统一内存更小的机器（如 32~64 GB）按同一张表等比缩减，先减模型组和 VLM，不先减采样率。

---

## 9. 技术选型

| 层 | 选择 | 说明 |
|---|---|---|
| 控制 API | FastAPI + Pydantic | 契约清晰；现有 UI 可继续用，Django 只做 BFF |
| 前端 | 现有 UI 或 React/Vue | 只依赖 `/api/v1`，前端可替换 |
| 媒体 | ZLM | 保留 GB28181/RTSP/录像/重流能力 |
| 推理 | 后端插件：TensorRT / ONNX Runtime（CUDA/ROCm/CPU）/ MIGraphX / OpenVINO / CANN | 统一 `RuntimeBackend` 接口；先自研批处理，Triton 后置 |
| 训练 | D-FINE（默认）/ YOLO（许可评估后）/ PaddleDetection（可选） | 独立训练镜像；PaddleDet 导出 ONNX 后统一走 RuntimeBackend |
| 跟踪 | ByteTrack / BoT-SORT | 时序规则的基础 |
| 数据库 | 单机 SQLite WAL；多机 PostgreSQL | `EventStore`/`NodeStore` 抽象 |
| 队列 | 节点本地队列 + Outbox | 跨节点不引入 Kafka/Redis |
| 构建 | 多架构镜像 `linux/amd64` + `linux/arm64` | 镜像不绑定 CUDA；驱动与运行时走挂载/插件 |
| 部署 | 每节点 Docker Compose + systemd；控制面可单机合并 | 一套编排，两种形态 |
| 观测 | Prometheus + 结构化日志 | 队列年龄/丢弃原因/前向延迟 |
| 测试 | pytest + 合成 RTSP + 50 路长稳 + 多节点故障注入 | 先测数据面，再测 UI |

后端选择顺序：**节点上有什么、实测哪个快，就用哪个**。同一模型允许在不同节点使用不同后端；计划里记录 `backend` 和 `model_artifact`，不记录厂商假设。

ARM 约束：不要依赖 x86 专用 wheel；ONNX Runtime 在 ARM 上走 CPU/XNNPACK 或厂商 EP；Jetson 走 TensorRT；无 GPU 的 ARM 盒子只承诺低路数，并在接入时明确标注。

---

## 10. 阶段计划

| 阶段 | 工期 | 目标 | 验收 |
|---|---:|---|---|
| P0 | 2 周 | 冻结 item/model/plan 契约；`HardwareProfile` + 节点代理骨架；50 路测试床；现状基线 | 三份 Schema + 两套硬件实测数据 |
| P1 | 4 周 | 单节点媒体/采样 + 推理服务 + 3 个模型组；接管 10 路 | 10 路 24h 稳定，P95 < 3s |
| P2 | 4 周 | 计划编译器 + 规则/L3 + 报警/复核；25 路 | 报警不丢不重，可确认/驳回 |
| P3 | 5 周 | 多节点控制面 + 放置 + 50 路 + 录像 + 场景预设 | 单机 50 路 24h；双机故障切换不掉流 |
| P4 | 4 周 | 自动标注/训练闭环 + VLM + 多硬件回归 | 每周一版模型；GB10/AI Max+395 指标可回归 |

**约 19 周交付 v1；摄像头级灰度，不停机。多机能力在 P3 落地，但接口和表结构从 P0 就按多机设计，避免二次迁移。**

---

## 11. 不做什么

| 不做 | 原因 |
|---|---|
| Go 重写全部后端 | 控制面低 QPS，不解决瓶颈 |
| Kafka / K8s / 服务网格 | 多机也不需要；控制面 + 节点代理 + Outbox 足够 |
| 绑定单一 GPU 厂商或整机型号 | 目标机器可能是 x86/ARM/NVIDIA/AMD/NPU |
| 假设共享文件系统或跨节点传原始流 | 带宽和故障域都会失控 |
| Triton 作为第一步 | 先用成熟后端插件 + 自研批处理 |
| 每路一个进程 | 50 路会变成 50 个进程 + 50 份模型上下文 |
| 每个 item 一个模型 | 用能力注册表 + 计划编译 |
| 每路一份权重 | 共享模型，camera-scoped 模型要过预算 |
| 全自动标注 | 自动标注 + 人工校验 + 驳回回流 |
| 50 路 1080p25 全量解码 | 用快照/子码流/事件 burst |
| 为兼容旧 `/open/*` 拖住新架构 | 需要就做薄适配器，不需要就删除 |
| 把 PaddleDetection 当生产运行时 | 官方 ONNX 导出是 batch=1、固定 shape，与高并发批处理冲突 |

---

## 12. 未来两周的 10 个任务

| # | 任务 | 产出 |
|---|---|---|
| 1 | 定 `DetectionItem` / `ModelCapability` / `InferencePlan` / `HardwareProfile` schema | 四份 JSON Schema |
| 2 | 导入 vibecam 137 项为 `detection_item` | 导入脚本 + 校验报告 |
| 3 | 建 3 个模型组（PPE/EDGE/FIRE）能力声明 | `model_capability` 初始数据 |
| 4 | 写计划编译器 MVP（带权集合覆盖） | `plan` 输出 + 单测 |
| 5 | 节点代理 + 硬件探测 + 基准测试 | 能力上报 + `benchmarks` |
| 6 | 50 路合成流测试床 | 可注入断流/抖动/丢包 |
| 7 | 采样器 MVP（ZLM 快照/子码流） | 0.2~0.5 fps 稳定采样 |
| 8 | 推理服务 MVP（batch 8~16，双后端） | 50 路 × 3 组压测报告 |
| 9 | 事件表 + Outbox + 幂等 | 报警不丢不重 |
| 10 | 10 路端到端 + 单机/双机对比 | 新旧对比 + 扩展报告 |

---

## 13. 最终判断

这个项目的设计难点不是“选 YOLO 还是 D-FINE”，也不是“Django 还是 FastAPI”，而是：

1. **把检测项和模型解耦**：items → capabilities → plan。
2. **把逻辑任务和物理前向解耦**：250 个任务可以编译成 1/3/5 次前向。
3. **把实时链路和学习链路解耦**：L2 低延迟，L1 离线，L3 限流。
4. **把物理拓扑做成可折叠**：单机就是多进程，多机就是多节点；同一套契约，不写两套系统。

这四件事做对，50 路只是第一个容量点，换机器只是换 `benchmarks`；做错，50 路就是天花板。
