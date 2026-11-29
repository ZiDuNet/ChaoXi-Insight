# 潮汐·明鉴高并发生产级系统设计与整改策略

> 版本：1.0  
> 日期：2026-11-21  
> 适用范围：视频接入、媒体分发、多模型实时分析、报警、录像、检索与运营管理  
> 设计前提：以最优生产结果为目标，不以现有技术栈、既有代码复用成本或单机硬件配置作为约束。本文件不讨论具体服务器数量，但系统必须在任意有限容量下具备明确的背压、降级和故障隔离能力。

## 1. 执行摘要

现系统适合单机开发和中小规模验证，但不应在现有 Django 单体、SQLite、单 ZLM 进程、每摄像头独立分析进程和同步多模型推理的结构上线性增加摄像头数量。

高并发生产系统应采用“控制面与媒体面、数据面分离”的单元化架构：

1. **控制面使用 Go**，负责租户、摄像头、媒体节点、分析计划、模型版本、任务调度、权限和审计。控制面必须无状态并可水平扩展。
2. **媒体面独立成集群**，以媒体节点 Cell 为单位管理 RTSP、RTMP、WebRTC、SRT、HLS 和 RTP 接入。每个摄像头源只拉取一次，再由媒体节点扇出，不能让每个分析任务重复回源。
3. **GB28181 SIP 信令独立成服务**，按设备 ID 稳定分片，不再与 Web 应用进程绑定。
4. **推理面使用独立的模型服务池**。首选 Triton Inference Server，承载 TensorRT、ONNX Runtime 和必要的 PyTorch 模型，提供动态批处理、并发模型执行、版本路由与指标。
5. **业务规则引擎与模型推理分离**。检测结果进入无状态规则引擎；跨摄像头、时间窗口和复杂关联事件由有状态流处理服务完成。
6. **事件总线使用 Kafka 或 Redpanda**，传输检测、报警候选、状态变更和审计事件。原始视频帧不经过 Kafka，帧在媒体/推理节点内部通过 gRPC、共享内存或节点内零拷贝通道传输。
7. **主事务数据库使用 PostgreSQL 集群**，按时间或租户分区；图片、录像和模型文件进入 S3 兼容对象存储；索引、报警统计和审计检索进入 ClickHouse。
8. **Redis 只承担短期缓存、分布式租约和速率限制**，不承担永久状态或唯一事实来源。
9. **所有服务通过 OpenTelemetry 统一观测**，以端到端时延、队列年龄、帧新鲜度、丢弃原因、模型版本和业务正确性为核心指标。
10. **采用 Cell 单元化部署**。一个 Cell 内完成接入、媒体、推理、事件和本地降级；跨 Cell 只通过控制面和事件总线协调，避免全局共享状态。

## 2. 现系统审计

| 当前结构 | 生产风险 | 目标状态 |
|---|---|---|
| Django 单体同时承担 UI、API、SIP、调度、报警和媒体管理 | 故障域过大，无法独立扩容，发布互相影响 | 控制面、媒体面、推理面、事件面、数据面拆分 |
| `runserver` 承载生产流量，应用可自行重启 | 不能使用编排器健康检查、优雅摘流和滚动发布 | Kubernetes/进程编排器托管，服务自身不重启宿主机进程 |
| SQLite 作为唯一数据库 | 单写者、全局锁、备份和扩容受限，持续报警时读写竞争 | PostgreSQL HA、分区、读写分离 |
| 所有模型记录都使用全局 `g_dbLock` | 数据库读写被进程内全局锁串行化 | 数据库层事务与连接池，业务层禁止全局锁 |
| 每路摄像头一个分析子进程 | 进程数随摄像头线性增长，升级、迁移和资源配额困难 | 分析任务租约制，由媒体节点或推理节点按容量调度 |
| 每帧在多个模型之间同步调用 | 一个慢模型阻塞整条分析链 | 有序 DAG、截止时间、并行模型调用、动态批处理 |
| 每个检测器分别 JPEG 编码同一帧 | CPU 重复编码、进程间拷贝和内存放大 | 一帧只解码和编码一次，节点内共享帧引用或共享内存 |
| 一个事件线程串行写报警 | 高报警率下积压，影响实时性 | 事件总线分区消费、幂等报警服务、批量落库 |
| ZLM/SIP/端口配置强绑定单机 | 无法按租户、区域或容量横向迁移 | 媒体节点注册、租约、路径编排和动态路由 |
| 本地文件和本地 SQLite 保存业务数据 | 节点故障即丢失，无法弹性迁移 | 对象存储、PostgreSQL、集中备份 |
| 前端通过轮询获取状态 | 用户和摄像头增加后形成无效请求放大 | WebSocket/SSE 推送、增量事件和快照恢复 |
| 模型、媒体和报警配置缺乏版本化 | 无法灰度、回滚和复现问题 | 模型注册中心、分析计划版本和配置审计 |
| 依赖本地预编译 ZLM 包 | 来源、漏洞、ABI 和供应链管理不足 | 构建流水线、SBOM、签名、漏洞扫描和制品仓 |

## 3. 设计目标与 SLO

硬件不设上限，但系统仍必须定义可验证的软件边界。

### 3.1 可用性目标

- 核心控制 API 月度可用性：99.95%。
- 实时视频播放控制面：99.9%。
- 报警事件持久化：99.95%，已确认事件不得丢失。
- 单可用区故障时不丢失已提交业务数据。
- 区域级灾备目标：RPO ≤ 5 分钟，RTO ≤ 30 分钟，按业务等级可提高。

### 3.2 延迟目标

| 链路 | 目标 |
|---|---:|
| 控制 API | P95 < 200 ms，P99 < 500 ms |
| 视频首帧 | P95 < 2 s，局域网优先 < 1 s |
| 模型推理服务内部 | 按模型定义 deadline，禁止无限等待 |
| 帧到报警候选事件 | P95 < 1.5 s，具体受采样周期约束 |
| 报警持久化并推送 | P95 < 2 s |
| 跨摄像头关联事件 | P95 < 5 s |
| 配置变更生效 | P95 < 30 s |

### 3.3 正确性目标

- 同一摄像头、同一事件键的重复消息不得生成重复报警。
- 报警状态机必须可追踪：候选、确认、抑制、恢复、关闭。
- 事件消费者至少一次投递，业务侧使用幂等键实现有效一次处理。
- 每次分析输出必须带摄像头 ID、媒体会话 ID、分析计划版本、模型版本、帧时间戳和追踪链 ID。
- 任何降帧、丢帧、推理超时、模型降级都必须记录原因，不能静默丢失。

### 3.4 安全目标

- 控制面与管理 API 默认不暴露公网。
- 内部服务使用 mTLS 和工作负载身份。
- 用户身份使用 OIDC/OAuth 2.1，租户权限使用 RBAC 加 ABAC 策略。
- 视频地址使用短期签名 URL，不把长期凭据写入日志或 URL。
- 模型、容器镜像和配置具有签名、SBOM 与来源证明。
- 管理、播放、导出和模型变更全部进入不可篡改审计日志。

## 4. 目标总体架构

```mermaid
flowchart TB
    U[Web / Mobile / Open API] --> EG[Envoy Gateway / WAF / Rate Limit]
    EG --> BFF[API BFF]
    BFF --> CP[Go Control Plane]
    BFF --> RTC[Realtime Gateway WebSocket/SSE]

    CAM[IP Camera / NVR] --> ING[Camera & GB28181 Ingest]
    ING --> MF[Media Fabric Cells]
    MF --> FS[Frame Sampler / Preprocess]
    FS --> IS[Analysis Scheduler]
    IS --> GPU[Triton / TensorRT / ONNX GPU Pools]
    GPU --> RE[Rule Engine]
    RE --> FL[Flink Complex Event Processing]
    RE --> BUS[Kafka / Redpanda]
    FL --> BUS

    BUS --> AL[Alarm Service]
    BUS --> AUD[Audit / Analytics Consumer]
    AL --> PG[(PostgreSQL HA)]
    AUD --> CH[(ClickHouse)]
    AL --> OBJ[(S3 Object Storage)]
    CP --> PG
    CP --> RTC
    CP --> MR[Model Registry]
    MR --> GPU

    OTEL[OpenTelemetry] -.-> EG
    OTEL -.-> CP
    OTEL -.-> MF
    OTEL -.-> IS
    OTEL -.-> GPU
    OTEL -.-> RE
    OTEL -.-> AL
```

## 5. 控制面设计

### 5.1 技术栈

- 语言：Go。
- 内部接口：Protocol Buffers + gRPC。
- 外部接口：ConnectRPC 或 HTTP/JSON API 网关。
- 事务数据库：PostgreSQL。
- 缓存和租约：Redis Cluster。
- 持久工作流：Temporal，用于摄像头接入、模型发布、录像归档和长事务编排。
- 策略：OPA 或同类策略引擎。
- 身份：OIDC 提供方，系统内映射租户、组织、角色和资源权限。

选择 Go 的原因是高并发网络服务、明确的内存模型、静态部署、低运行时资源占用和成熟的云原生生态。模型训练、数据处理和特殊 Python 推理逻辑仍可独立使用 Python，不要求 Python 推理代码迁移到 Go。

### 5.2 服务边界

| 服务 | 职责 |
|---|---|
| Tenant Service | 租户、组织、配额、区域和计费边界 |
| Identity Service | 用户、服务账号、角色、令牌和会话 |
| Camera Service | 摄像头、NVR、通道、凭据引用和生命周期 |
| Media Orchestrator | 媒体节点注册、流分配、路径路由、租约和迁移 |
| Analysis Service | 分析计划、DAG、版本、采样策略和资源预算 |
| Model Registry | 模型版本、制品、输入输出签名、灰度与回滚 |
| Alarm Service | 报警状态机、幂等、抑制、确认和通知 |
| Recording Service | 录像计划、对象存储索引和保留策略 |
| Audit Service | 管理操作、数据访问和安全事件审计 |
| Notification Service | WebSocket 推送、短信、邮件和第三方 Webhook |

控制面服务必须无状态，会话只保留在安全 Cookie 或集中会话服务中。任何节点都可接收请求，不能依赖本地文件、本地内存中的单实例失败状态。

### 5.3 控制面数据一致性

- 事务写 PostgreSQL，并在同一事务写入 Outbox。
- Outbox Relay 将事件可靠投递到 Kafka。
- 不使用双写数据库与消息总线，避免数据库成功而事件失败。
- 外部命令携带 `Idempotency-Key`，服务按租户保存处理结果。
- 配置发布采用版本号和乐观锁。
- 删除使用软删除加异步清理；在线设备引用存在时阻止强删。

## 6. 媒体面设计

### 6.1 媒体 Cell

将媒体系统划分为多个独立 Cell。一个 Cell 包含：

- 2 个以上接入代理。
- 一个媒体节点池。
- 一个 SIP 信令分片。
- 就近的帧采样和预处理服务。
- 本地短期缓存和故障降级通道。

每个 Camera/Stream 只属于一个主媒体 Cell，并通过租约、心跳和 Consistent Hashing 分配。禁止所有节点共享一个全局锁或同一个 Python 全局单例。

### 6.2 媒体服务选型

首选两类标准化能力：

1. **分发层**：MediaMTX 或等价媒体节点，提供 RTSP、RTMP、HLS、WebRTC/WHEP、SRT、RTP 等协议。
2. **信令层**：独立 GB28181 SIP Gateway，负责注册、心跳、目录、Invite、PTZ 和 RTP 端口协商。

媒体节点必须可替换，业务控制面通过抽象接口调用，不直接依赖 `/index/api/...` 等供应商接口。适配层至少覆盖：

- 创建和删除拉流源。
- 查询流健康、码率、编码、分辨率和在线状态。
- 创建和关闭 RTP 接收端口。
- 订阅推流、断流、无人观看、录制和鉴权 Hook。
- 生成播放地址和短期签名令牌。

### 6.3 流路径

建议的流路径：

```text
设备源 --RTSP/GB28181/SRT/RTMP--> Ingest
Ingest --一次回源--> Media Node
Media Node --RTSP/gRPC/shared frame--> Analysis Worker
Media Node --WebRTC/HLS/RTMP--> Viewer
Media Node --对象分段--> Recording Pipeline
```

媒体面必须区分主码流和子码流：

- 实时预览默认子码流。
- 轻量检测默认子码流。
- 报警确认、证据截图和高精度识别可按需切主码流。
- 不允许每个模型分别建立摄像头连接。

### 6.4 媒体节点故障处理

- 节点每 2 秒上报心跳，租约默认 10 秒。
- 节点失联后由 Media Orchestrator 将流迁移到新节点。
- 迁移前检查流是否在源设备或 NVR 上有连接上限。
- 对 GB28181 设备重新发起 Invite，并更新 RTP 端口映射。
- 客户端收到会话恢复事件后重新获取播放地址。
- 媒体迁移与推理服务解耦，推理器只消费带 `stream_session_id` 的帧。

## 7. 推理面设计

### 7.1 原则

“一路摄像头 × 五套识别”并不等于创建五个独立视频解码和推理流水线。系统应把它编译为有依赖关系的分析 DAG。

例如：

```text
Sample 3 FPS
  -> Decode once
  -> Shared base detector
       -> Person/Vehicle/Object results
       -> Five business rules
       -> Specialized face / PPE / ReID only for relevant crops
       -> LLM verification only for alarm candidates
```

### 7.2 服务拆分

| 服务 | 职责 |
|---|---|
| Frame Router | 根据摄像头、租户、区域和亲和性选择帧处理节点 |
| Preprocess Pool | 解码、缩放、颜色转换、ROI 裁切和批处理准备 |
| Inference Scheduler | 按模型池、优先级、deadline 和资源预算分发推理 |
| Model Server | Triton/TensorRT/ONNX Runtime 模型执行 |
| Rule Engine | 区域、越线、方向、滞留、密度、离岗等规则 |
| Tracker | 单摄像头多目标追踪和轨迹状态 |
| Cross Camera CEP | 跨摄像头关联、去重和时序规则 |
| LLM Verifier | 仅处理报警候选，不进入高频帧处理主链路 |

### 7.3 分析计划格式

分析计划必须版本化并作为声明式资源保存：

```yaml
name: site-a-vehicle-and-safety
version: 17
input:
  sample_fps: 3
  preferred_stream: substream
  max_frame_age_ms: 800
tasks:
  - id: base-objects
    model: yolo-object-v12:stable
    batchable: true
    priority: realtime
  - id: ppe
    depends_on: base-objects
    input: person_crops
    model: ppe-v7:stable
    trigger: person_detected
  - id: plate
    depends_on: base-objects
    input: vehicle_crops
    model: plate-v4:stable
    trigger: vehicle_detected
rules:
  - line_crossing
  - zone_intrusion
  - wrong_direction
overload_policy:
  keep:
    - intrusion
    - line_crossing
  shed:
    - analytics_quality
    - noncritical_classification
```

调度器负责去重、依赖检查、模型版本解析和预算校验。相同模型版本在同一帧上的结果只能计算一次。

### 7.4 Triton 模型池

模型服务按能力分池：

- 高频小模型池：目标检测、分类、分割。
- 中等频率池：ReID、OCR、人脸和姿态。
- 长尾模型池：行业专用模型。
- LLM 池：vLLM 或专用大模型服务。

每个池配置：

- 动态 batching，等待时间通常 2 到 10 毫秒。
- 最大批次和最大排队时间。
- 模型实例并发数。
- 模型版本灰度比例。
- 输入尺寸和颜色空间签名。
- P50/P95/P99 推理指标。

训练代码可以使用 Python/PyTorch；生产推理优先导出 ONNX 或 TensorRT。Triton Model Repository 由 Model Registry 自动发布，不在运行节点手工复制文件。

### 7.5 一帧一次采样

帧采样器负责：

1. 读取最新帧，禁止积压过期帧。
2. 统一解码和颜色转换。
3. 使用 GPU 解码、共享内存或节点内零拷贝传递。
4. 一次生成模型所需张量，不在每个模型前重复 JPEG 编码。
5. 为帧打上单调时间和媒体时间戳。
6. 只保留每个摄像头最新的 N 帧，超过新鲜度阈值直接丢弃并记录原因。

### 7.6 推理请求协议

内部推理请求应包含：

- `tenant_id`
- `camera_id`
- `stream_session_id`
- `analysis_plan_id`
- `analysis_plan_version`
- `frame_id`
- `capture_ts_ns`
- `enqueue_ts_ns`
- `deadline_ts_ns`
- `priority`
- `model_alias`
- `model_version`
- `roi`
- `shared_frame_ref`

响应必须包含服务耗时、模型耗时、批次大小、模型版本和设备标识。禁止只返回目标数组而缺少可追踪信息。

### 7.7 背压与丢弃策略

系统不允许无界队列。每一级都必须声明：

- 最大条数。
- 最大字节数。
- 最大排队时间。
- 丢弃策略。
- 业务告警。

建议策略：

- 实时视频帧队列满时丢弃最旧帧。
- 火灾、入侵等最高优先级任务保留最新帧。
- 低优先级质量分析可以降低采样率或暂停。
- 已确认报警的证据保存任务不能静默丢弃，应进入持久队列。
- 推理超时必须取消或标记 deadline，不允许 30 秒同步等待阻断整路 Pipeline。

## 8. 事件与业务处理

### 8.1 事件分类

| 事件 | 传输 |
|---|---|
| 原始视频帧 | 节点内 gRPC/共享内存，不进 Kafka |
| 模型检测结果 | 节点内短链路，必要时按摘要进入 Kafka |
| 报警候选 | Kafka 持久主题 |
| 确认报警 | Kafka + PostgreSQL + 对象存储 |
| 设备状态 | Kafka 压缩主题或状态服务 |
| 管理审计 | 独立不可变审计主题 |
| 指标与 Trace | OpenTelemetry Collector |

### 8.2 Kafka 主题和分区

推荐主题：

```text
camera.health.v1
stream.session.v1
analysis.frame_summary.v1
analysis.candidate.v1
alarm.lifecycle.v1
recording.segment.v1
audit.control_plane.v1
notification.outbox.v1
```

分区键：

- 单摄像头事件：`tenant_id + camera_id`。
- 跨摄像头事件：`tenant_id + site_id + event_key`。
- 报警状态：`tenant_id + alarm_id`。
- 审计：`tenant_id + actor_id`。

高吞吐主题保留时间可以短；报警、审计和生命周期主题必须满足业务留存与灾备要求。

### 8.3 报警服务

报警服务必须实现状态机：

```text
candidate -> confirmed -> active -> resolved
                    \-> suppressed
                    \-> rejected
```

幂等键建议：

```text
tenant_id + camera_id + rule_version + object_identity + event_bucket
```

报警处理步骤：

1. 消费候选事件。
2. 校验租户、摄像头、规则和模型版本。
3. 写入对象存储证据或引用已有分段。
4. 在 PostgreSQL 事务中写报警和 outbox。
5. 投递报警生命周期事件。
6. WebSocket/SSE 推送。
7. 触发通知渠道。

证据上传使用“对象存储先成功、数据库再提交”的顺序。数据库只保存对象键、校验和、时间和保留策略。

## 9. 数据层设计

### 9.1 PostgreSQL

PostgreSQL 是控制面和报警事务的唯一事实来源。

核心表：

```text
tenant
user_account
role_binding
camera
camera_channel
stream_session
media_node
analysis_plan
analysis_plan_version
model
model_version
analysis_run
alarm
alarm_transition
recording_segment
outbox_event
audit_log
```

设计要求：

- `alarm` 按月或周分区。
- 查询索引至少覆盖 `tenant_id + occurred_at`、`tenant_id + camera_id + occurred_at`、`tenant_id + status + severity`。
- 在线业务库只保存元数据，不保存图片、视频和大数组。
- 大批历史查询路由到 ClickHouse。
- 主库、同步备库、只读副本和跨区域灾备库分离。
- 迁移使用 Expand/Contract 模式，任何版本都不能要求多个服务同时停止。

### 9.2 ClickHouse

ClickHouse 保存：

- 报警统计分析。
- 检测结果摘要。
- 模型耗时和质量指标。
- 设备健康历史。
- 操作和访问审计的检索副本。

写入端从 Kafka 直接消费，避免加重 PostgreSQL。

### 9.3 对象存储

S3 兼容对象存储保存：

- 报警截图。
- 手动导出。
- 录像分段。
- 模型制品。
- 日志归档。

对象键示例：

```text
tenant/{tenant_id}/alarm/{yyyy}/{mm}/{dd}/{alarm_id}/{evidence_id}.jpg
tenant/{tenant_id}/recording/{camera_id}/{yyyy}/{mm}/{dd}/{segment_id}.mp4
```

启用生命周期：

- 标准存储到低频存储。
- 低频存储到归档存储。
- 按租户和法律策略删除。
- 所有删除先写审计事件。

### 9.4 缓存和状态

Redis Cluster 可用于：

- 短期媒体路由缓存。
- 分布式租约。
- 滑动窗口速率限制。
- WebSocket 在线路由。
- 会话与一次性签名。

禁止将报警、模型版本或用户权限的唯一副本放在 Redis。

## 10. API 与实时通信

### 10.1 API 规范

- API 使用 `/api/v1` 版本前缀。
- 所有资源由 `tenant_id` 隔离，不允许客户端任意覆盖。
- 使用 cursor pagination，禁止深层 offset 查询。
- 写操作使用 `Idempotency-Key`。
- 长任务返回 `operation_id`，通过事件或状态接口查询。
- 模型和分析计划引用不可变版本号。
- 错误返回稳定错误码、可观测 trace ID 和可安全展示的信息。

### 10.2 内部接口

- 控制面内部使用 gRPC 和 Protobuf。
- 媒体 Hook 使用 mTLS 和 HMAC 双重认证。
- 推理请求使用 gRPC，携带 deadline、trace 和资源预算。
- 服务发现和路由由编排器、服务网格或控制面完成。

### 10.3 实时推送

- 浏览器报警、设备状态和任务进度使用 WebSocket 或 SSE。
- 初次连接支持断点序号和状态快照。
- 客户端重连后从最后事件序号恢复。
- 只推送增量事件，不重复推送完整报警列表。

## 11. 多租户与隔离

每个租户至少具有：

- CPU/GPU 推理配额。
- 摄像头并发配额。
- 帧率和模型并发上限。
- 报警写入配额。
- 存储配额和保留期。
- 速率限制。
- 密钥和 KMS 加密上下文。

高价值租户可以使用独立 Cell 或独立数据库分片。热点租户不能让全局公平队列饿死其他租户。调度器必须使用分层公平调度：

```text
priority -> tenant fair share -> camera fair share -> model deadline
```

## 12. 故障隔离与降级

### 12.1 故障隔离

- 每个外部依赖设置独立连接池、超时、熔断和最大并发。
- 单个摄像头异常不能耗尽全局连接。
- 单个模型异常不能阻塞其他模型池。
- 单个租户过载不能影响其他租户。
- 单个媒体 Cell 故障不能触发全系统重连风暴。
- Kafka 消费者组按分区并行，损坏消息进入 DLT，不阻塞分区。

### 12.2 四级降级

| 等级 | 行为 |
|---|---|
| L0 正常 | 全部模型、预览和录像按计划运行 |
| L1 资源紧张 | 降低非关键模型 FPS，减少非关键分析，缩短历史查询缓存 |
| L2 过载 | 暂停质量增强、OCR、ReID、跨摄像头低优先级关联；保留入侵报警 |
| L3 灾难模式 | 仅保留实时预览、关键报警、证据写盘和审计，停止历史分析 |

降级由中央策略控制器发出，但每个服务仍需有本地保护阈值，防止控制面故障导致失控。

### 12.3 恢复

- 队列积压恢复期间继续丢弃过期帧，不补算普通视频帧。
- 已确认报警和录像索引任务可以补处理。
- 模型恢复后执行小比例 shadow 校验，再恢复到全量。
- 媒体节点恢复后按租户和站点分批重新分配流，避免源设备连接风暴。

## 13. 可观测性

### 13.1 指标

每个摄像机至少采集：

- 源在线状态。
- 首帧延迟。
- 输入码率、帧率和分辨率。
- 媒体节点、会话 ID 和重连次数。
- 采样 FPS 和实际处理 FPS。
- 丢帧数及原因。
- 每个模型排队时间、推理时间和 batch size。
- 规则处理时间和报警候选数。
- 报警持久化延迟。
- 端到端帧到报警延迟。

每个服务至少采集：

- 请求率、错误率、P50/P95/P99 延迟。
- 队列深度、队列年龄和丢弃率。
- 数据库事务失败、锁等待、连接池和复制延迟。
- Kafka lag、重试和 DLT。
- GPU 使用率、显存、温度、时钟、批量和模型并发。
- 对象存储上传延迟和失败率。

### 13.2 Trace

以下链路必须完整串联：

```text
用户分析计划发布
  -> 控制面
  -> 媒体节点配置
  -> 帧采样
  -> 模型推理
  -> 规则命中
  -> 报警持久化
  -> WebSocket 推送
```

帧 ID、trace ID、报警 ID 必须贯穿日志和事件。

### 13.3 日志

- 使用结构化日志和统一字段。
- 凭据、Cookie、视频签名 URL、模型密钥和人物图片不得进入普通日志。
- 每个服务输出到 stdout，由平台统一采集。
- 安全审计写入独立 Append-only 通道。

## 14. 部署、扩缩容与发布

### 14.1 编排

生产环境使用 Kubernetes 或具备同等能力的编排平台：

- 控制面按请求量扩缩。
- 推理服务按队列年龄、GPU 队列和吞吐扩缩，不能只按 CPU 扩缩。
- 媒体节点按在线流、带宽和每节点连接容量扩缩。
- Kafka 消费者按 lag 扩缩。
- Stateful 数据服务使用专用节点池和本地高性能存储。

### 14.2 GPU 服务

- GPU 节点按模型池隔离。
- Triton 使用 GPU Operator、设备插件和指标导出。
- 模型存储通过只读缓存或对象存储下载器分发。
- 推理服务启动时预热模型，健康检查通过后才能进入流量。
- 驱逐和缩容前先停止接收新请求，等待 deadline 内请求结束。

### 14.3 发布

- 控制面使用滚动发布和向后兼容 API。
- 模型、分析计划和规则单独灰度。
- 新模型先 shadow 运行，不影响生产报警。
- 比较新旧模型的检测数量、误报率、耗时和类别分布。
- 按租户或摄像头百分比灰度。
- 任一指标越界立即按版本回滚。

## 15. 安全体系

- 外部入口：WAF、DDoS 防护、限流、TLS 终止。
- 身份：OIDC/OAuth 2.1，短期 access token，刷新令牌轮换。
- 服务身份：SPIFFE 或工作负载证书，内部 mTLS。
- 授权：RBAC + ABAC，数据访问在服务端强制执行。
- 密钥：Vault/KMS 管理，定期轮换，不写入 `config.json` 和源码。
- 摄像头凭据：只保存加密引用；执行任务的节点按需短期解密。
- 播放：短期签名 URL，绑定租户、摄像头、协议、过期时间和客户端策略。
- 审计：管理操作、视频查看、导出、删除、模型发布和权限变更全部记录。
- 供应链：镜像签名、SBOM、漏洞扫描、许可证检查、可重复构建。
- 网络：控制面、媒体面、GPU 面、数据库和对象存储使用独立网络策略。

## 16. 备份与灾难恢复

- PostgreSQL：连续归档、每日全量、跨区域备份、定期恢复演练。
- Kafka：多副本和跨区域复制，关键主题单独定义保留期。
- 对象存储：版本控制、跨区域复制和 WORM/保留策略。
- 模型制品：内容寻址、不可变版本和异地副本。
- 配置：GitOps 管理，生产变更可审计、可回滚。
- 密钥：备份加密和恢复流程独立演练。

灾备恢复必须验证：

1. 控制面可启动。
2. 租户、摄像头、分析计划和模型版本可恢复。
3. 已确认报警与证据可关联。
4. 摄像头能够重新注册和分配媒体节点。
5. 模型服务可从制品仓恢复。

## 17. 测试与验收

### 17.1 正确性

- 相同输入和模型版本产生可复现结果。
- 报警幂等键在消息重复、消费者重启和网络重试下不产生重复记录。
- 模型灰度期间，旧版本结果不受新版本影响。
- 摄像头迁移后，报警中的摄像头和媒体会话能够追溯。

### 17.2 负载

- 阶梯负载：从目标峰值的 25%、50%、100%、150% 逐步增加。
- 长稳测试：至少 72 小时。
- 热点租户测试：单租户占用大量资源时验证公平调度。
- 大文件和多模型并发测试：模型上传、发布、推理并行。
- 页面与事件推送混合测试：不能只压测 API。

### 17.3 混沌

- 杀死任意控制面 Pod。
- 杀死媒体节点。
- 停止一个推理 worker。
- 注入 GPU OOM。
- 主数据库切换。
- Kafka Broker 故障和消费者 lag。
- 对象存储短时不可用。
- Redis 全量重启。
- 摄像头网络抖动、静默丢帧和连续重连。
- 单可用区和跨区域网络故障。

### 17.4 验收指标

- 在目标峰值 100% 下，报警零丢失、无重复。
- 150% 过载时，系统进入 L2/L3 降级且不崩溃、不无界积压。
- 过载恢复后，队列和内存在 10 分钟内回到稳定区间。
- 单节点故障时，受影响的流自动迁移，未受影响租户不出现平均延迟明显上升。
- 所有丢弃和降级均可通过指标、日志和 UI 解释原因。

## 18. 分阶段迁移策略

即使允许全量重写，也不应采用一次性停机替换。建议使用绞杀者模式并行构建新系统。

### 阶段 0：建立事实和契约

- 对每路视频、模型、规则和报警建立数据字典。
- 固化当前外部接口和分析计划语义。
- 为现有系统增加端到端 trace 和基线指标。
- 建立海量合成摄像头与模型负载测试环境。

### 阶段 1：先替换数据与媒体基础

- PostgreSQL 成为主事务库。
- 本地图片和录像迁移对象存储。
- ZLM 通过媒体适配接口接入媒体 Orchestrator。
- SIP 从 Django 进程提取为独立服务。

### 阶段 2：拆分推理面

- 原有 Python 模型导出到 Triton 兼容格式。
- 建立共享帧采样、动态批处理和模型池。
- 新旧推理通过 shadow 模式并行比较。
- 建立模型注册和版本灰度。

### 阶段 3：事件驱动报警

- 引入 Kafka/Redpanda。
- 报警写入改为幂等消费者。
- WebSocket/SSE 取代高频列表轮询。
- 建立 ClickHouse 分析与审计检索。

### 阶段 4：控制面替换

- 新 Go 控制面通过 API 兼容层逐步接管摄像头、分析计划、模型和报警管理。
- 旧 Django 只保留未迁移页面。
- 新旧系统共享 PostgreSQL，迁移期间使用 Outbox 和状态校对任务。

### 阶段 5：租户迁移与单元化

- 按租户或站点迁移到新 Cell。
- 逐批切换媒体和报警流量。
- 每次切换保留回滚开关。
- 观察至少一个完整业务周期后废旧实例。

### 阶段 6：最终退役

- 删除旧接口和旧表。
- 停止 SQLite、本地文件和单机进程管理。
- 完成灾备与长期容量报告。

## 19. 推荐技术选型

| 领域 | 推荐 | 说明 |
|---|---|---|
| 控制面 | Go + gRPC/Protobuf | 高并发、低开销、易云原生部署 |
| 外部 API | ConnectRPC 或 REST/JSON Gateway | 契约清晰，支持 Web 与开放平台 |
| 前端 | React/TypeScript + BFF | 独立发布、增量推送、组件化 |
| 持久工作流 | Temporal | 摄像头接入、模型发布、录像归档可恢复 |
| 媒体分发 | MediaMTX 集群或等价标准媒体节点 | RTSP/RTMP/SRT/WebRTC/HLS/RTP 覆盖广 |
| GB28181 | 独立 Go/C++ SIP Gateway | 按设备 ID 分片，独立扩容 |
| 推理服务 | Triton + TensorRT/ONNX Runtime | 动态批处理、多模型并发和模型版本 |
| 大模型 | vLLM 或等价推理服务 | 与高频视觉模型隔离资源池 |
| 事件总线 | Kafka 或 Redpanda | 持久、可回放、分区并行 |
| 流处理 | Flink | 跨摄像头、时间窗口和复杂事件 |
| 事务数据库 | PostgreSQL HA | 强事务、分区和成熟运维 |
| 分析数据库 | ClickHouse | 高吞吐统计、审计和时序分析 |
| 缓存与租约 | Redis Cluster | 仅用于短期状态和协调 |
| 对象存储 | S3 兼容存储 | 图片、录像、模型和归档 |
| 编排 | Kubernetes | 自动恢复、滚动发布和弹性扩容 |
| 服务网格 | Envoy + mTLS 方案 | 统一流量、重试、熔断和可观测性 |
| 身份与策略 | OIDC + OPA | 标准身份和细粒度授权 |
| 密钥 | Vault/KMS | 凭据引用、轮换和审计 |
| 观测 | OpenTelemetry + Prometheus + Grafana + Loki | 指标、日志和端到端 trace 统一 |

## 20. 必须遵守的架构原则

1. 视频帧不得进入事务数据库或通用消息总线。
2. 摄像头源只拉取一次，分析、预览和录像共享媒体会话。
3. 一路多模型不是多路解码器，应编译为共享采样的分析 DAG。
4. 每个队列都有容量、超时、优先级和丢弃策略。
5. 推理请求必须带 deadline，过期结果不得进入报警主链路。
6. 同一帧的相同模型版本只推理一次。
7. 任何对外可见操作都必须幂等。
8. 任何状态都必须能在实例重启后恢复。
9. 任何数据库记录都必须有租户边界和保留策略。
10. 任何容量扩展都必须通过增加无状态单元完成，不能依赖修改全局单例。
11. 降级必须保留最高业务价值的能力，并明确告知用户。
12. 模型、规则和配置必须版本化、灰度化、可回滚。
13. 可观测性属于业务功能的一部分，不是上线后的附加项。
14. 生产发布不得依赖开发服务器、手工复制文件或进程自我重启。
15. 备份只有经过恢复演练后才算有效。

## 21. 最终建议

最优方案不是在原 Django 单体外再包一层负载均衡，也不是简单把 SQLite 换掉。应建立以媒体 Cell、模型服务池、持久事件总线和多租户控制面为核心的新平台。

实施时必须先建立统一的数据契约和端到端观测，再拆分媒体、推理和报警链路。推理面是最关键的容量与延迟中心，应优先完成共享采样、动态批处理、模型服务化和过期帧丢弃。控制面可以完全重写为 Go，但应与推理面彻底解耦，让模型技术变化不影响设备、权限、报警和运营业务。
