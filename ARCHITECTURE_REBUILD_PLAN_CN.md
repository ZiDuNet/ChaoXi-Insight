# 潮汐·明鉴底层架构整改计划

> 版本：1.0  
> 日期：2026-11-21  
> 定位：本文是**执行计划**，不是目标架构白皮书。目标架构与选型论证见 `HIGH_CONCURRENCY_PRODUCTION_ARCHITECTURE_CN.md`；本文负责回答“现在差在哪、先改什么、怎么改、怎么验收、怎么回滚”。  
> 结论口径：不考虑单机性能上限，只讨论软件结构造成的天花板。
>
> **文档状态**：本文是渐进式整改计划。若已确认可以推翻现有架构，请以 `GREENFIELD_ARCHITECTURE_CN.md` 为主决策文档；本文的 P3~P5 仅作为“达到容量/故障域阈值后再拆”的可选路径。
>
> **实施口径（2026-11-21 修订）**：以现有 `视频AI.` 项目为运行时底座，采用渐进式重构，不整体重写。P0~P2 均为原地改造；P3~P5 是“现有结构达到容量/故障域阈值后”的可选拆分，不是一次性迁移计划。具体落地顺序见 `CURRENT_PROJECT_EVOLUTION_PLAN_CN.md`。

---

## 0. 先回答三个问题

### 0.1 现在能承担大并发吗？

**不能，而且不是“加机器就能解决”的那种不能。**

当前系统存在五个**结构性单点**，它们把并发度锁死在个位数到几十，增加 CPU/GPU/带宽都不会线性提升：

| 编号 | 结构性单点 | 直接后果 | 代码位置 |
|---|---|---|---|
| C1 | 全局只有一个推理转发线程，且同步等待结果 | 全系统推理吞吐 ≈ 1 / 单次推理耗时 | `app/analysis/manager.py:251` |
| C2 | 报警由单线程消费，写入经过进程级全局锁 + SQLite | 报警吞吐被串行化，突发即积压、超时即丢 | `app/analysis/event_bridge.py:37`、`app/utils/Database.py:3` |
| C3 | `AnalysisManager` 是进程内单例，后台服务只在 `runserver` 的 reloader 子进程启动 | 无法多进程/多实例部署，无法水平扩容 | `app/analysis/manager.py:105`、`app/apps.py:70` |
| C4 | 媒体服务与 SIP 服务都是单实例、单机端口池 | 媒体与信令无法按容量扩展，故障即全站故障 | `app/utils/MediaServerManager.py`、`app/utils/GB28181SipServer.py:180` |
| C5 | 每路摄像头一个子进程 + 3 个线程，队列满就丢，没有帧新鲜度与背压 | 进程数随路数线性增长，调度开销和内存线性增长 | `app/analysis/manager.py:450`、`app/analysis/process_worker.py:133` |

**一句话：现在是“能跑几十路”的单机系统，不是“能扩到几千路”的分布式系统。**

### 0.2 为什么用了那么多 worker，却没有效果？

因为 worker 的数量和真正并行的工作不在同一条链路上。当前链路是：

```
N 个摄像头子进程
   └─ 各自 JPEG 编码后 put 到 _infer_req_q (maxsize=128)
        └─ 1 个 infer-forwarder 线程
             └─ 同步调用 pool.detect_jpeg(timeout=30)
                  └─ 推理池 _req_queue (maxsize=64)
                       └─ N 个 inference-worker 进程
```

转发线程每次只取**一个**请求，然后阻塞等待结果，再取下一个。因此无论 `analysisInferenceWorkers` 配成 2、10 还是 64，**同一时刻在飞的请求永远是 1 个**。worker 只是在排队等一个永远只发一颗子弹的投喂者。

正确的 worker 数量由利特尔法则决定，而不是由摄像头数量决定：

```
所需并发槽位 = 目标吞吐(帧/秒) × 单次推理耗时(秒)
所需 worker 数 = 并发槽位 / 单 worker 并发能力(动态批处理时 ≈ batch size)
```

例：目标 1000 帧/秒，单次推理 50 ms，则并发槽位 = 50；若动态批处理 batch=16，只需 3~4 个 GPU worker。  
当前系统真正需要的是**一个高效的调度器 + 少量高吞吐 worker**，而不是“每路一个进程、每路三个线程”。

### 0.3 EasyNVR 的 Docker 包里有源码吗？

**没有。** `easynvr_docker.zip` 内只有 `docker-compose.yaml` 和运行配置；Linux 发行包也是 Go 编译后的二进制（`easynvr`）与前端静态资源。可借鉴的是它的**数据模型、接口契约和报警语义**，不是它的实现代码。本文第 5、6 章把它拆成了可落地的设计。

---

## 1. 现状审计：五个硬上限的量化

### 1.1 推理吞吐上限

`_inference_forwarder_loop` 的循环体是“取一个 → 等一个 → 写回一个”。设单次推理端到端耗时 `L`（含 JPEG 解码、预处理、推理、后处理、IPC），则全系统上限为 `1/L`。

| 单次耗时 L | 理论上限 | 按 1 fps 采样可支撑 | 按 5 fps 采样可支撑 |
|---:|---:|---:|---:|
| 30 ms | 33 帧/秒 | 33 路 | 6 路 |
| 50 ms | 20 帧/秒 | 20 路 | 4 路 |
| 80 ms | 12.5 帧/秒 | 12 路 | 2 路 |

这还没有算“一路多模型”：`pipeline.py:327` 对同一帧串行调用每个检测器，模型数直接成倍放大 `L`。运动检测可以降低平均负载，但**容量规划不能建立在“画面一直没人”的假设上**。

### 1.2 报警吞吐上限

`AnalysisEventBridge._loop` 单线程轮询所有子进程队列，`write_alarm` 每条报警执行一次 `StreamModel.objects.get()` + 一次 `AlarmModel.objects.create()`，且模型 `save/delete` 外层还有 `g_dbLock`。

单条成本 3~10 ms（SQLite 写入 + fsync + GIL 竞争）时，上限约 100~300 条/秒；实际在多路并发、页面查询、快照落盘同时发生时，通常只有**每秒几十条**。而每路事件队列只有 256，子进程 `put(timeout=2)` 超时即丢弃，且丢弃没有计数、没有原因、没有补偿。

### 1.3 接入与信令上限

- RTP 端口池 `20002–30000`、每路占 2 个端口，理论上限约 5000 路，但端口分配是单机内存状态，进程重启即失配。
- SIP 线程池 50、Catalog 并发信号量 10，且与 Web 进程同生命周期；一次大规模 Catalog 刷新会挤占 API 线程。
- 单 ZLM 实例承载全部拉流、转发、录像；没有节点注册、没有路由表、没有故障迁移。

### 1.4 部署上限

`deploy/ubuntu/run.sh:34` 直接 `manage.py runserver`，`DEBUG=True`，`ALLOWED_HOSTS=["*"]`，后台任务靠 `RUN_MAIN=true` 判断启动。这带来两个死结：

1. 换 gunicorn/uwsgi 多 worker 后，`RUN_MAIN` 不成立，分析、SIP、媒体、录像**全部不会启动**；
2. 强行让每个 worker 都启动，则会重复拉起 ZLM、SIP、推理池，产生端口冲突和重复报警。

因此当前架构在“单进程”和“多进程”之间没有可用解，这是 C3 的本质。

### 1.5 报警语义缺陷

除了吞吐，报警的**业务正确性**也不足：

- `pipeline.py:395` 是“每路全局节流”，同一帧多目标、多规则命中时只报第一条，其余顺延甚至丢失；
- 报警没有生命周期，只有一条 `av_alarm` 记录，无法表达“开始/持续/结束/合并”；
- 没有去重键，摄像头重连、帧重复、消费者重试都会产生重复报警；
- 没有通知状态，SSE/Webhook 是否送达、失败是否重试都不可知；
- `metadata` 是自由 JSON，无法索引、无法按预案统计。

---

## 2. 容量模型与目标 SLO

### 2.1 三档容量目标

不以“无限”为目标，而是定义可验收的档位。建议以 **T2** 作为本次架构的设计基线，T3 作为单元化后的扩展验证。

| 档位 | 注册设备 | 并发在线 | 并发分析 | 采样 | 推理峰值 | 报警峰值 | 管理端并发 |
|---|---:|---:|---:|---:|---:|---:|---:|
| T1 单站 | 1,000 | 500 | 200 | 1 fps | 200 帧/秒 | 20 条/秒 | 50 |
| T2 区域 | 10,000 | 3,000 | 1,000 | 1 fps | 1,000 帧/秒 | 100 条/秒 | 300 |
| T3 多区域 | 50,000 | 10,000 | 5,000 | 1 fps | 5,000 帧/秒 | 500 条/秒 | 1,000 |

### 2.2 SLO

| 指标 | 目标 | 测量点 |
|---|---|---|
| 控制 API | P95 < 200 ms，P99 < 500 ms | 网关入口到响应 |
| 报警端到端时延 | P95 < 3 s，P99 < 8 s | 帧时间戳 → 报警可查询 |
| 报警持久化 | 已确认事件零丢失 | outbox/消费者对账 |
| 报警重复率 | < 0.1%，且可幂等收敛 | 幂等键唯一约束 |
| 视频首帧 | P95 < 2 s（局域网 < 1 s） | 播放请求到首帧 |
| 过载行为 | 150% 峰值下进入明确降级，不雪崩、不无界积压 | 压测 |
| 水平扩展线性度 | 扩容 2 倍，吞吐 ≥ 1.7 倍 | Cell 压测 |
| 单节点故障 | 受影响流 30 s 内迁移，其他租户 P95 波动 < 10% | 混沌测试 |

### 2.3 资源账本（软件视角）

不考虑机器贵不贵，只算“软件需要多少并行单元”：

| 环节 | 计算式 | T2 估算 | 结论 |
|---|---|---|---|
| 解码 | 分析路数 × 采样 fps × 单帧解码成本 | 1,000 × 1 fps | 只需解码 1,000 帧/秒，**不要按 25 fps 全量解码** |
| 推理 | 帧率 × 单次耗时 / batch | 1,000 × 50 ms / 16 | 约 4 个 GPU worker 槽位 |
| 规则 | 帧率 × 规则数 × 单帧规则成本 | 1,000 × 5 | 可水平分片，单核可跑数千帧/秒 |
| 报警 | 峰值条数 × 单条落库成本 | 100 × 5 ms | 0.5 个数据库写槽位，PG 轻松承载 |
| 推送 | 在线管理端 × 事件扇出 | 300 × 10 事件/秒 | 需要连接网关与背压，不能轮询 |

**关键结论：T2 的资源瓶颈根本不在机器，而在“有没有把 1,000 帧/秒组织成 4 个批”的能力。**

---

## 3. 整改原则（本项目的五条铁律）

1. **一路摄像头只拉一次流。** 预览、分析、录像共享同一媒体会话；分析不得自己再开 RTSP。
2. **帧不进数据库、不进通用消息队列。** 帧只在媒体/推理节点内以引用、共享内存或 gRPC 传递；总线只传事件。
3. **每个队列必须有容量、截止时间、优先级、丢弃策略和丢弃原因。** 没有这五项的不是队列，是内存泄漏。
4. **worker 数量由吞吐和时延推导，不由摄像头数量推导。** 禁止“一路一进程”。
5. **任何对外可见写操作必须幂等，任何状态必须可重建。** 进程重启后不得依赖内存里的 `_pipelines`、`_disabled_algos` 恢复业务。

---

## 4. 目标架构与现有代码的映射

目标架构细节见既有文档第 4~12 章，这里只给“改哪个模块”的映射，避免两张皮。

> 外部对标（Frigate / DeepCamera）的机制拆解、逐项借鉴清单和对本计划的修订见 `FRIGATE_DEEPCAMERA_BENCHMARK_CN.md`。本章只保留“目标组件 → 现有代码”的映射。

```mermaid
flowchart LR
    subgraph Access[接入层]
        CAM[摄像头/GB28181] --> SIP[SIP Gateway]
        CAM --> ING[Stream Ingest]
    end
    subgraph Media[媒体面 Cell]
        ING --> ZLM[媒体节点池]
        ZLM --> REC[集中录像]
        ZLM --> SNAP[抽帧/截图]
    end
    subgraph Analysis[分析面]
        SNAP --> SCH[分析调度器]
        SCH --> DEC[解码/采样池]
        DEC --> INF[推理服务池]
        INF --> RULE[规则引擎]
    end
    subgraph Event[事件面]
        RULE --> BUS[(事件总线/Outbox)]
        BUS --> ALARM[报警服务]
        BUS --> NOTIFY[通知服务]
        BUS --> STAT[统计/检索]
    end
    subgraph Control[控制面]
        API[Control API] --> PG[(PostgreSQL)]
        API --> LEASE[(租约/缓存)]
    end
    SCH -.读取计划.-> API
    ALARM --> PG
    STAT --> CH[(ClickHouse)]
```

| 目标组件 | 现在由谁承担 | 整改动作 |
|---|---|---|
| Control API | Django `app/views/*` | 先服务化拆分，保留 `/open/*` 兼容层；是否改 Go 见决策 D1 |
| Stream Ingest | `MediaServerManager` + ZLM + `StreamModel` | 抽出设备/通道模型、协议驱动、媒体节点注册与路由 |
| SIP Gateway | `GB28181SipServer` 内嵌 Web 进程 | 独立进程，按设备 ID 分片，独立扩缩容 |
| 媒体节点池 | 单 ZLM | 节点注册、心跳、租约、路径编排；先适配 ZLM，后续可换 MediaMTX |
| 分析调度器 | `AnalysisManager` 内存单例 | 变为无状态调度器 + 数据库租约，按容量分配任务 |
| 解码/采样 | 每路一个 pipeline 子进程 | 共享解码池，按需解码，只产出采样帧 |
| 推理服务池 | `InferenceProcessPool` + 单转发线程 | 异步并发提交、动态批处理、deadline、过期丢弃 |
| 规则引擎 | `pipeline._check_zones` / `biz_rules` | 抽为纯函数规则引擎，输入检测结果，输出去重后的事件 |
| 事件总线 | `AnalysisEventBridge` 内存队列 | PostgreSQL Outbox 起步，跨 Cell 再上 Kafka/Redpanda |
| 报警服务 | `alarm_service.write_alarm` | 独立消费者、幂等键、状态机、批量落库、通知 outbox |
| 录像 | 每路一个 ffmpeg | 媒体节点统一录制，按需回放 |
| 实时推送 | 前端轮询 | SSE/WebSocket 网关，按租户/主题订阅 |

---

## 5. 接入域专项：向 EasyNVR 学什么

EasyNVR 最值得借鉴的不是功能，而是**把“设备”和“通道”分开、把“协议”做成驱动、把“拉流”做成可调度资源**。

### 5.1 数据模型：设备与通道分离

现状 `av_stream` 一个表同时存设备信息、通道信息、GB28181 注册信息、分析配置和录像开关，导致：

- 一个 NVR 下多个通道会重复存设备字段；
- 设备离线无法表达“设备离线但通道配置保留”；
- 协议差异全塞进 `pull_stream_type` 的魔法数字；
- 分析计划、录像策略无法独立于通道绑定。

目标模型（PostgreSQL）：

```sql
CREATE TABLE device (
  id              BIGSERIAL PRIMARY KEY,
  tenant_id       BIGINT NOT NULL,
  device_no       TEXT NOT NULL,              -- 国标设备 ID / 序列号
  name            TEXT NOT NULL,
  protocol        TEXT NOT NULL,              -- rtsp / onvif / gb28181 / push
  manufacturer    TEXT,
  model           TEXT,
  ip              INET,
  port            INT,
  username        TEXT,
  password_ref    TEXT,                       -- 只存密钥引用
  state           TEXT NOT NULL,              -- registered/online/offline/disabled
  last_seen_at    TIMESTAMPTZ,
  registered_at   TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, device_no)
);

CREATE TABLE channel (
  id              BIGSERIAL PRIMARY KEY,
  tenant_id       BIGINT NOT NULL,
  device_id       BIGINT NOT NULL REFERENCES device(id),
  channel_no      TEXT NOT NULL,
  name            TEXT NOT NULL,
  source_url      TEXT,                       -- 手动接入时的源地址
  source_type     TEXT NOT NULL,              -- rtsp/rtmp/hls/gb28181/push
  transport       TEXT,                       -- udp/tcp_passive/tcp_active
  media_node_id   BIGINT,                     -- 当前承载节点
  stream_key      TEXT,                       -- 媒体节点内唯一键
  state           TEXT NOT NULL,              -- idle/pulling/online/error
  last_error      TEXT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (device_id, channel_no)
);

CREATE TABLE media_node (
  id              BIGSERIAL PRIMARY KEY,
  cell_id         TEXT NOT NULL,
  endpoint        TEXT NOT NULL,
  capacity        INT NOT NULL,
  used            INT NOT NULL DEFAULT 0,
  state           TEXT NOT NULL,              -- ready/draining/down
  last_heartbeat  TIMESTAMPTZ NOT NULL,
  labels          JSONB NOT NULL DEFAULT '{}'
);

CREATE TABLE stream_route (
  id              BIGSERIAL PRIMARY KEY,
  channel_id      BIGINT NOT NULL REFERENCES channel(id),
  media_node_id   BIGINT NOT NULL REFERENCES media_node(id),
  app             TEXT NOT NULL,
  stream          TEXT NOT NULL,
  protocol        TEXT NOT NULL,
  expires_at      TIMESTAMPTZ,
  UNIQUE (channel_id, protocol)
);

CREATE TABLE stream_auth (
  id              BIGSERIAL PRIMARY KEY,
  channel_id      BIGINT NOT NULL REFERENCES channel(id),
  token_hash      TEXT NOT NULL,
  expires_at      TIMESTAMPTZ NOT NULL,
  max_sessions    INT NOT NULL DEFAULT 1
);
```

### 5.2 协议驱动接口

不要用 `if pull_stream_type == 21` 扩散到全代码。定义统一驱动：

```python
class ProtocolDriver(Protocol):
    def probe(self, device: Device) -> ProbeResult: ...
    def resolve_stream(self, channel: Channel) -> StreamSpec: ...
    def on_register(self, device: Device, payload: dict) -> None: ...
    def on_keepalive(self, device: Device, payload: dict) -> None: ...
    def on_catalog(self, device: Device, channels: list[ChannelSpec]) -> None: ...
    def on_alarm(self, device: Device, payload: dict) -> AlarmSignal: ...
    def on_bye(self, device: Device) -> None: ...
```

驱动注册表按 `protocol` 查找，新增协议不改核心。GB28181 的 `REGISTER / MESSAGE / INVITE / BYE` 全部落到驱动方法，SIP 层只负责事务与重传。

### 5.3 拉流编排：节点、路由、鉴权、按需

借鉴 EasyNVR 的四件套，但补上分布式一致性：

1. **节点注册与心跳**：媒体节点启动后写 `media_node`，每 5 s 心跳；控制面按 `capacity - used` 选节点。
2. **路由表**：`(channel_id, protocol) → (node, app, stream)`，播放端只拿路由，不直连源。
3. **拉流鉴权**：`stream_auth` 发短时 token，媒体节点回调控制面校验，防止 URL 被复制盗播。
4. **按需拉流**：无人观看且无分析任务时，`idle_ttl` 到期后停止拉流；首个订阅者到来时重新拉起。
5. **失败迁移**：节点心跳丢失 → 标记 `down` → 其路由重新分配到健康节点 → 重新 INVITE/拉流。
6. **容量租约**：节点分配用租约而非静态配置，避免两个调度器同时把同一路派到两台机器。

### 5.4 接入状态机

```
registered → online → pulling → streaming → idle → pulling
     ↑           ↓         ↓          ↓
     └──── offline ←──── error ←──────┘
```

每次状态变化写一条 `channel_state_event`，既用于前端展示，也用于故障复盘。不要再用一个 `state` 整数表达所有含义。

---

## 6. 报警域专项：向 EasyNVR 学什么

EasyNVR 的报警设计可以概括为“**预案 → 通道绑定 → 报警实例 → 合并事件 → 推送**”，并且有明确的去重、合并、清理和并发保护。这正是当前系统缺的。

### 6.1 三层数据模型

```sql
CREATE TABLE alarm_plan (
  id              BIGSERIAL PRIMARY KEY,
  tenant_id       BIGINT NOT NULL,
  name            TEXT NOT NULL,
  priority        SMALLINT NOT NULL DEFAULT 5,
  method          TEXT NOT NULL,              -- 报警方式
  type            TEXT NOT NULL,              -- 报警类型
  event_type      TEXT NOT NULL,
  snap_interval   INT NOT NULL DEFAULT 10,    -- 抓图间隔（秒）
  record_duration INT NOT NULL DEFAULT 30,    -- 录像时长（秒）
  merge_window    INT NOT NULL DEFAULT 60,    -- 合并窗口（秒）
  enabled         BOOLEAN NOT NULL DEFAULT true,
  version         INT NOT NULL DEFAULT 1,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE alarm_plan_channel (
  plan_id         BIGINT NOT NULL REFERENCES alarm_plan(id),
  channel_id      BIGINT NOT NULL REFERENCES channel(id),
  zone_id         BIGINT,
  rule_overrides  JSONB NOT NULL DEFAULT '{}',
  PRIMARY KEY (plan_id, channel_id)
);

CREATE TABLE alarm_event (
  id              BIGSERIAL PRIMARY KEY,
  tenant_id       BIGINT NOT NULL,
  plan_id         BIGINT REFERENCES alarm_plan(id),
  device_id       BIGINT,
  channel_id      BIGINT NOT NULL,
  priority        SMALLINT NOT NULL,
  alarm_type      TEXT NOT NULL,
  event_type      TEXT NOT NULL,
  occurred_at     TIMESTAMPTZ NOT NULL,
  received_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  description     TEXT,
  longitude       DOUBLE PRECISION,
  latitude        DOUBLE PRECISION,
  snapshot_keys   TEXT[] NOT NULL DEFAULT '{}',
  video_key       TEXT,
  payload         JSONB NOT NULL DEFAULT '{}',
  idempotency_key TEXT NOT NULL,
  state           TEXT NOT NULL DEFAULT 'open', -- open/merged/closed
  merged_into     BIGINT,
  notify_state    TEXT NOT NULL DEFAULT 'pending',
  UNIQUE (tenant_id, idempotency_key)
);

CREATE TABLE alarm_event_merge (
  id              BIGSERIAL PRIMARY KEY,
  tenant_id       BIGINT NOT NULL,
  channel_id      BIGINT NOT NULL,
  alarm_type      TEXT NOT NULL,
  event_type      TEXT NOT NULL,
  start_time      TIMESTAMPTZ NOT NULL,
  last_trigger_at TIMESTAMPTZ NOT NULL,
  end_time        TIMESTAMPTZ,
  trigger_count   INT NOT NULL DEFAULT 1,
  snapshot_key    TEXT
);
```

### 6.2 去重键设计

EasyNVR 用 `debounceKey` 做短时去重。我们需要更严格，因为消费者会重试、摄像头会重连、同一帧可能被多规则命中。

推荐幂等键：

```
sha256(tenant_id | channel_id | plan_id | zone_id | event_type | track_id | floor(occurred_at / debounce_window))
```

- `track_id` 存在时用轨迹 ID，保证同一目标持续命中只算一个事件；
- 无 `track_id` 时退化为 `(channel, zone, type, 时间窗)`；
- `debounce_window` 由预案配置，默认 3 s；
- 数据库唯一约束是最后一道防线，消费端仍需本地去重缓存。

### 6.3 状态机与合并

单条报警不够表达业务。需要“事件实例 + 合并事件”两层：

```
open ──(同键再次触发)──> open (trigger_count++, last_trigger_at 更新)
  │
  ├─(超过 merge_window 无触发)──> merged ──> closed
  └─(人工确认/处置)──────────────> closed
```

- **合并**：同 `(channel, zone, type)` 在窗口内只保留一个 `alarm_event_merge`，原始 `alarm_event` 仍逐条落库用于取证，但前端列表按 merge 聚合。
- **清理**：`closed` 且超过保留期的事件归档到 ClickHouse/对象存储，主库只保留热数据。
- **锁**：合并更新用 `SELECT ... FOR UPDATE` 或 Redis 租约，禁止用进程内 `threading.Lock`。

### 6.4 写入链路：Outbox + 幂等消费者

不要从分析进程直接写 `alarm_event`。改成：

```
规则引擎 ──> 本地 outbox 表（与分析结果同事务）
                 └─ relay ──> 事件总线 / PG 通知
                                   └─ 报警消费者（分区键 = channel_id）
                                        └─ 幂等 upsert + 批量提交
```

阶段 2 先不上 Kafka，用 PostgreSQL 做 outbox 与队列即可：

```sql
CREATE TABLE event_outbox (
  id              BIGSERIAL PRIMARY KEY,
  topic           TEXT NOT NULL,
  partition_key   TEXT NOT NULL,
  payload         JSONB NOT NULL,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  published_at    TIMESTAMPTZ,
  attempts        INT NOT NULL DEFAULT 0,
  last_error      TEXT
);
CREATE INDEX ON event_outbox (published_at, id) WHERE published_at IS NULL;
```

消费者用 `FOR UPDATE SKIP LOCKED` 批量取，天然支持多实例并行。报警量超过 5,000 条/秒或需要跨 Cell 回放时，再把 relay 的下游换成 Kafka/Redpanda，**业务代码不变**。

### 6.5 通知与实时推送

- 通知从报警主链路剥离：`notify_task` 表 + 独立 worker，失败指数退避，死信可查。
- 前端从轮询改为 SSE：`/api/v2/alarms/stream`，按租户和主题订阅；断线用 `Last-Event-ID` 续传。
- 每次推送带 `alarm_id + state + version`，客户端按版本去重，避免乱序覆盖。

### 6.6 报警正确性验收

| 场景 | 期望 |
|---|---|
| 同一目标持续在区域内 60 s | 1 个合并事件，原始报警按 `snap_interval` 采样，不刷屏 |
| 同一帧 5 个目标同时越线 | 5 条独立报警，不因“每路节流”丢 4 条 |
| 消费者重启/重放 3 次 | 数据库仍只有 1 条（幂等键） |
| 摄像头重连后 1 s 内重复上报 | 落入同一去重窗口，不产生新事件 |
| 通知服务宕机 10 min | 报警不丢，恢复后补发，顺序可接受 |
| 数据库主备切换 | 已提交报警不丢，未提交的重试成功 |

---

## 7. 分阶段整改路线图

假设团队 5~6 人（2 后端、2 算法/媒体、1 前端、1 SRE/QA），按双周迭代。工期是**串行关键路径**，并行 tracks 可压缩总时长。

### 阶段总览

| 阶段 | 主题 | 工期 | 关键产出 | 退出标准 |
|---|---|---:|---|---|
| P0 | 基线与止血 | 4 周 | 压测环境、指标、8 项快速修复、共享内存 spike | 有可信基线，推理吞吐提升 ≥ 5 倍 |
| P1 | 采集与推理重构 | 6 周 | 共享解码、区域检测、异步调度、动态批处理 | T1 容量达标，P95 时延达标 |
| P2 | 事件与报警重构 | 6 周 | PG、Outbox、幂等报警、复核语义、SSE | 报警零丢失、零重复，语义验收通过 |
| P3 | 接入域重构 | 5 周 | device/channel、协议驱动、媒体节点/路由 | 接入 1,000 路，故障可迁移 |
| P4 | 服务拆分 | 5 周 | 8 个独立服务、独立进程模型 | 单服务重启不影响其他域 |
| P5 | 单元化与水平扩展 | 6 周 | Cell、租约、分片、故障转移 | T2 容量达标，扩展线性度 ≥ 0.8 |
| P6 | 生产化收尾 | 3 周 | K8s、CI/CD、灰度、灾备演练 | 通过 72 h 长稳与混沌验收 |

**关键路径约 35 周；P1/P2 可并行，P3 依赖 P2 的通道模型，P4 依赖 P1~P3 的接口稳定。**

**对标增补（Frigate / DeepCamera）**

| 阶段 | 增补项 | 来源 |
|---|---|---|
| P0 | 共享内存帧 spike、帧队列 2 格丢旧保新、报警 diff 写入、每路 watchdog | Frigate F1/F2/F7/F10 |
| P1 | 运动框聚类 + 区域裁剪、静止目标降频、`DetectorPlugin` 接口、算法 manifest、统一推理契约 | Frigate F3/F4/F5、DeepCamera D1/D2/D4 |
| P2 | 报警 `severity`、`cutoff_time`、`required_zones`、同摄像头复核事件不重叠 | Frigate F6 |
| P3 | 录像分层保留、配置 schema 与热更新、媒体节点统一重流 | Frigate F8/F9/F11 |
| P4 | 模型产物流水线、技能注册表与健康检查 | DeepCamera D3/D5 |
| P5 | Edge Cell 本地闭环与硬件矩阵 | DeepCamera D6 |

---

### P0：基线与止血（4 周）

**目标：先证明问题、先拿回 5~10 倍吞吐，再谈重构。**

交付物：

1. **压测环境**：合成 RTSP 源生成器（ffmpeg/GStreamer 循环推流），支持 10/50/200/1000 路；可注入抖动、丢包、断流。
2. **指标**：每路 `decode_fps / analyze_fps / infer_latency / queue_age / drop_reason`；全局 `inflight_requests / batch_size / alarm_lag`；用 Prometheus 格式暴露。
3. **Trace**：一次报警从帧时间戳到落库的 span 链，至少包含 `capture → sample → infer → rule → persist`。
4. **数据字典**：现有 9 张表、`/open/*` 接口、报警事件类型全部登记，作为迁移契约。
5. **8 项快速修复**（见下表）。

| # | 修复 | 改动点 | 预期收益 |
|---|---|---|---|
| 1 | 去掉单转发线程，改为有界并发提交 | `manager.py:251` | 推理吞吐从 1 路并发提升到 worker 数并发 |
| 2 | 请求带 deadline 与帧时间戳，过期直接丢弃 | 推理协议 | 消除“排队 10 s 后报旧警” |
| 3 | 队列满时丢最旧帧，保留最新帧 | pipeline 帧队列 | 实时性优先，避免延迟累积 |
| 4 | 报警写入批量提交，去掉每条 `StreamModel.get` | `alarm_service.py:40` | 报警吞吐提升 3~10 倍 |
| 5 | 开启 SQLite WAL + busy_timeout，写操作集中在单写线程 | `settings.py:98` | 降低读写锁冲突 |
| 6 | 后台服务从 Web 进程剥离为独立进程 | `apps.py:70` | 为 P4 铺路，先解决 runserver 死结 |
| 7 | 录像改用 ZLM 内置录制 | `recording/manager.py:80` | 去掉每路一个 ffmpeg |
| 8 | `DEBUG=False`、收敛 `ALLOWED_HOSTS`、补健康检查 | `settings.py:31` | 生产可用性底线 |

退出标准：

- 同一硬件下，推理吞吐相对基线提升 ≥ 5 倍；
- 200 路 1 fps 压测时，`queue_age` P95 < 2 s；
- 报警突发 100 条/秒持续 5 min，无丢弃、无超时；
- 所有丢弃都能在指标里按原因区分。

回滚：8 项修复均用配置开关控制，可逐项关闭；不改表结构。

---

### P1：采集与推理重构（6 周）

**目标：把“每路一进程”改成“共享采集 + 按需解码 + 异步批处理”。**

改造内容：

1. **采集层**
   - 引入 `StreamSession`：一路一个会话，由媒体节点持有，分析/预览/录像共享。
   - 分析不再自己拉 RTSP；从媒体节点订阅低帧率采样流或调用抽帧接口。
   - 无人观看、无分析任务时按 `idle_ttl` 停流。
2. **解码层**
   - 独立 `DecodePool`，按 CPU/GPU 解码能力分片；输入是流会话，输出是带 `pts` 的帧引用。
   - 只解码到目标采样率，禁止“25 fps 全解再抽 1 fps”。
   - 帧引用带 `frame_id`、`capture_ts`、`sequence`，下游按 `frame_id` 去重。
3. **调度器**
   - `AnalysisScheduler` 无状态化：从数据库读取分析计划，按 Cell 容量领取租约。
   - 每个任务有 `deadline = capture_ts + max_latency`；过期帧不进入推理。
   - 队列按优先级：实时报警 > 常规分析 > 回灌/补算。
4. **推理服务**
   - 异步提交：`submit(frame_ref) -> Future`，调度器维护 `inflight` 上限。
   - 动态批处理：同模型、同分辨率、同 deadline 窗口的请求合批；batch 大小自适应。
   - 一帧多模型编译为 DAG：无依赖的模型并行，有依赖的串行；同一帧同一模型只算一次。
   - 结果带回 `frame_id / model_version / batch_id`，便于对账。
5. **背压**
   - 三级水位：`normal / soft / hard`；soft 降采样，hard 只保留报警相关模型。
   - 每个丢弃点记录 `reason`（队列满、过期、模型过载、节点 draining）。

退出标准：

- T1（200 路分析、200 帧/秒）稳定运行 24 h；
- 推理 P95 < 150 ms（不含排队），端到端 P95 < 3 s；
- 150% 过载时自动降级，恢复后 10 min 内回到稳态；
- 单路故障不影响其他路，进程数不随路数线性增长。

回滚：新旧调度器双栈并行，按 `stream_id` 灰度切换；旧 pipeline 保留一个版本周期。

---

### P2：事件与报警重构（6 周）

**目标：报警从“单线程写 SQLite”变成“可回放、幂等、有生命周期”的事件链路。**

改造内容：

1. **数据库**：PostgreSQL 上线；`av_stream` 先不动，新增 `channel/alarm_plan/alarm_event/event_outbox`。
2. **事件生产**：规则引擎输出标准化事件，写本地 outbox（与业务状态同事务）。
3. **事件消费**：`alarm-worker` 多实例，`FOR UPDATE SKIP LOCKED` 批量取，按 `channel_id` 保序。
4. **报警语义**：去重键、合并窗口、状态机、人工处置、保留策略。
5. **通知**：`notify_task` + 独立 worker + 死信；SSE 网关替换轮询。
6. **查询**：报警列表走 PG 分区表；统计与全文检索后续接 ClickHouse。

退出标准：

- 第 6.6 节 6 个场景全部通过；
- 100 条/秒持续 30 min，P95 落库 < 500 ms；
- 消费者 kill -9 后重启，无丢失、无重复；
- 前端不再有高频报警轮询（用抓包/网关指标证明）。

回滚：双写旧 `av_alarm` 与新表，读路径按开关切换；对账任务比对两边条数与关键字段。

---

### P3：接入域重构（5 周）

**目标：设备/通道分离，协议驱动，媒体节点可注册、可路由、可迁移。**

改造内容：

1. `device` / `channel` / `media_node` / `stream_route` / `stream_auth` 建表与迁移。
2. `ProtocolDriver` 接口与 RTSP/ONVIF/GB28181/PUSH 四个实现。
3. 媒体节点注册、心跳、容量租约、draining。
4. 路由编排：播放、分析、录像统一走 `stream_route`。
5. 短时 token 鉴权与按需拉流。
6. 节点故障迁移与重新 INVITE。

退出标准：

- 1,000 路注册、500 路在线、200 路分析；
- 杀掉一个媒体节点，受影响流 30 s 内恢复；
- 端口/路由状态全部可从数据库重建，进程重启不丢配置；
- 新增一种接入协议只改驱动，不改核心。

回滚：旧 `av_stream` 作为视图/适配层保留；新旧接入按设备灰度。

---

### P4：服务拆分（5 周）

**目标：把 Django 单体拆成可独立部署、独立扩缩容的服务。**

建议边界（先进程级，后容器级）：

| 服务 | 职责 | 扩容维度 |
|---|---|---|
| `control-api` | 租户、设备、通道、计划、权限、审计 | 无状态，按 QPS |
| `media-orchestrator` | 节点注册、路由、租约、按需拉流 | 按流数 |
| `sip-gateway` | GB28181 注册、心跳、Catalog、INVITE | 按设备 ID 分片 |
| `stream-ingest` | 拉流、转发、录像、截图 | 按流数 |
| `analysis-scheduler` | 计划、租约、任务分发 | 按分析路数 |
| `inference-service` | 模型加载、批处理、推理 | 按 GPU/吞吐 |
| `alarm-worker` | 事件消费、去重、合并、落库 | 按分区数 |
| `notify-gateway` | SSE/WebSocket/Webhook | 按连接数 |

拆分顺序：先 `sip-gateway` 和 `analysis-scheduler`（耦合最低、收益最大），再 `alarm-worker`，最后 `control-api`。

退出标准：

- 任一服务重启不影响其他域；
- 每个服务有独立健康检查、指标、日志、配置；
- 发布可灰度、可回滚，不再依赖 `runserver`。

回滚：绞杀者模式，旧入口保留；网关按路径/租户分流。

---

### P5：单元化与水平扩展（6 周）

**目标：从“能拆”到“能扩”。**

改造内容：

1. **Cell 定义**：一个 Cell 含媒体节点、推理池、报警消费者、本地缓存；Cell 内闭环。
2. **分片**：`device_id` 哈希到 Cell；跨 Cell 只通过控制面与事件总线。
3. **租约**：分析任务、媒体路由、SIP 设备全部用带 TTL 的租约，实例故障自动回收。
4. **一致性**：控制面写 PG，Cell 本地只读缓存；缓存失效用版本号/通知，不靠轮询。
5. **容量调度**：按 `inflight / capacity` 打分，禁止静态绑定。
6. **故障转移**：节点 down → 路由重派 → 流重建 → 报警补采（可选）。

退出标准：

- T2（1,000 路分析、1,000 帧/秒）达标；
- Cell 数从 2 扩到 4，吞吐 ≥ 1.7 倍；
- 单 Cell 故障，其他 Cell P95 波动 < 10%；
- 所有状态可从 PG/对象存储重建。

回滚：Cell 灰度上线，控制面保留单 Cell 模式开关。

---

### P6：生产化收尾（3 周）

- Kubernetes/Compose 编排，资源配额与 HPA；
- CI/CD：镜像、SBOM、漏洞扫描、签名；
- 滚动发布、灰度、Feature Flag；
- 备份恢复演练、跨区灾备；
- 72 h 长稳 + 混沌测试；
- 容量报告与扩容手册。

---

## 8. 数据迁移策略

采用 **Expand → Migrate → Contract**，禁止一次性停机导表。

### 8.1 Expand

- 新表与旧表并存；新表只增不改。
- 旧代码继续写 `av_stream/av_alarm`。
- 新增同步器：旧表变更 → 新表（或反向），带版本号与更新时间。

### 8.2 Migrate

- 双写：业务写入同时落新旧；读路径按开关切新。
- 对账任务：按小时比对条数、关键字段、报警时间分布。
- 差异进入 `migration_diff` 表，人工/自动修复。

### 8.3 Contract

- 连续 7 天对账零差异后，读路径全切新。
- 旧表改为只读视图，保留一个版本周期。
- 最后删除旧表与兼容代码。

### 8.4 迁移风险控制

| 风险 | 控制 |
|---|---|
| 双写不一致 | 同事务写 outbox，异步补偿；对账告警 |
| 主键映射错乱 | 新表保留 `legacy_id` 唯一索引 |
| 时区/时间精度 | 统一 UTC 存储，接口层转本地时区 |
| 大表迁移锁表 | 按 `id` 分批，每批 1,000，低峰执行 |
| 回滚丢新数据 | 新表写入保留反向同步器 |

---

## 9. API 兼容与灰度

- 现有 `/open/*`、`/inner/*` **一个都不删**，由 `legacy-adapter` 转发到新服务。
- 新接口统一 `/api/v2/*`，OpenAPI 契约先行，前端按契约开发。
- 兼容层只做协议转换，不承载业务逻辑；每个映射有契约测试。
- 灰度维度：租户 → 站点 → 设备 → 通道，逐级放量。
- 每个灰度开关必须支持“一键回旧”，且回旧不丢已产生的报警。
- 弃用流程：标记 `Deprecated` → 双跑 ≥ 1 个版本 → 通知 → 下线。

---

## 10. 测试与容量验收

### 10.1 测试金字塔

| 层级 | 内容 | 工具 |
|---|---|---|
| 单元 | 去重键、合并窗口、状态机、协议解析 | pytest |
| 契约 | `/open/*` 兼容、事件 schema、gRPC proto | schemathesis / pact |
| 集成 | 媒体节点 + 推理 + 报警 + PG | docker compose |
| 负载 | 合成摄像头、阶梯加压、长稳 | k6 + 自研流生成器 |
| 混沌 | 杀进程、断网、GPU OOM、PG 切换 | chaos-mesh / 脚本 |

### 10.2 负载场景

| 场景 | 负载 | 观察 |
|---|---|---|
| 稳态 | T1 100% | 延迟、吞吐、资源 |
| 阶梯 | 25/50/100/150% | 拐点、降级触发点 |
| 突发 | 报警 10 倍 30 s | 队列、丢弃、恢复 |
| 热点 | 单租户 50% 资源 | 公平性、隔离 |
| 长稳 | T1 72 h | 内存泄漏、句柄、时钟漂移 |
| 故障 | 随机杀实例 | 迁移时间、数据一致性 |

### 10.3 验收门槛

- 功能：第 6.6 节 + 第 5.4 节状态机全部通过；
- 性能：第 2.2 节 SLO 全部达标；
- 可靠性：72 h 无重启、无内存增长 > 10%、无未解释丢弃；
- 可运维：任一故障能在 5 min 内定位到服务与原因；
- 可回滚：任一阶段回滚演练成功，数据零丢失。

---

## 11. 风险登记

| # | 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|---|
| R1 | 推理框架绑定（YOLO/ONNX/D-FINE）导致服务化困难 | 高 | 高 | 先定义 `Detector` 抽象与张量契约，再接 Triton |
| R2 | 双写/迁移不一致 | 中 | 高 | outbox + 对账 + `legacy_id` + 反向同步 |
| R3 | SIP 兼容性回归（不同厂商） | 高 | 高 | 建立厂商设备回归池，信令抓包对比 |
| R4 | ZLM 单点与供应链 | 中 | 高 | 适配层隔离，节点池化，制品签名与 SBOM |
| R5 | 报警语义变化导致误报/漏报 | 中 | 高 | 影子模式并行比对，按预案灰度 |
| R6 | 团队 Go/分布式经验不足 | 中 | 中 | 控制面暂留 Python，Go 只用于 SIP/媒体热点 |
| R7 | 前端改造滞后 | 中 | 中 | SSE 先行，页面渐进替换 |
| R8 | 需求持续插入导致阶段失控 | 高 | 中 | 阶段冻结范围，变更走 ADR 与排期 |

---

## 12. 需要拍板的五个决策

| 决策 | 选项 | 建议 | 理由 |
|---|---|---|---|
| D1 控制面语言 | Django 服务化 / Go 重写 | **先 Django 服务化，Go 只写 SIP 与媒体编排** | 控制面是低 QPS，重写收益低、风险高；热点在媒体与推理 |
| D2 事件总线 | PG Outbox / Redis Stream / Kafka | **PG Outbox 起步，跨 Cell 再上 Kafka** | T2 报警量 PG 足够，少一套运维；接口抽象好可无痛替换 |
| D3 推理后端 | 自研 Python 池 / Triton | **Triton 承载 GPU 模型，Python 保留规则与预处理** | 动态批处理、多模型并发、版本管理成熟 |
| D4 媒体节点 | 继续 ZLM / 换 MediaMTX | **先适配 ZLM，节点池化；新 Cell 可评估 MediaMTX** | 保留 GB28181/RTP 能力，避免一次性替换 |
| D5 迁移方式 | 停机重写 / 绞杀者 | **绞杀者 + 双写 + 灰度** | 视频业务不能长时间停机，报警不能丢 |

---

## 13. 未来两周可立即执行的任务

| # | 任务 | 负责 | 产出 |
|---|---|---|---|
| 1 | 合成 RTSP 源生成器，支持 200 路 | 媒体 | `tools/streamgen` |
| 2 | 推理链路打点：排队、推理、回传耗时 | 算法 | Prometheus 指标 |
| 3 | 修复单转发线程为并发提交 | 后端 | P1 前置补丁 |
| 4 | 报警写入批量化 + 去掉逐条查询 | 后端 | P2 前置补丁 |
| 5 | 后台服务独立进程启动脚本 | SRE | `deploy/*/worker.sh` |
| 6 | PostgreSQL 本地/测试环境与迁移框架 | 后端 | `migrations/` |
| 7 | 报警去重键与合并窗口设计评审 | 架构 | ADR-001 |
| 8 | 设备/通道模型评审 | 架构 | ADR-002 |
| 9 | `/open/*` 契约清单与兼容测试 | 后端 | `contracts/` |
| 10 | 基线压测报告（现状 200 路） | QA | 报告 + 拐点图 |

---

## 14. 最终判断

这次整改的本质不是“换框架”，而是把三件事做对：

1. **把并行度从“摄像头数量”解耦出来**：共享采集、按需解码、异步批处理，让 worker 数量由吞吐决定。
2. **把报警从“顺手写库”升级为“事件链路”**：outbox、幂等、合并、状态机、通知分离，做到不丢不重。
3. **把接入从“一张表 + if-else”升级为“设备/通道/驱动/路由”**：媒体节点可注册、可调度、可迁移。

只要 P0 的止血和 P1 的调度重构完成，现有硬件就能获得一个数量级的提升；P2~P5 决定的是能不能从“几百路”走到“几千路”。建议先批准 P0，用两周拿到可信基线，再决定后续投入节奏。
