# 基于现有项目的渐进式演进方案

> 版本：1.0  
> 日期：2026-11-21  
> 前提：**不换底座、不整体重写**。以当前 `视频AI.` 项目为运行时底座，先修数据面，再按优先级吸收开源项目的功能。  
> 关联：`ARCHITECTURE_REBUILD_PLAN_CN.md`（目标架构）、`FRIGATE_DEEPCAMERA_BENCHMARK_CN.md`（机制对标）、`VIBECAM_BASE_ASSESSMENT_CN.md`（领域底座）
>
> **文档状态**：本文是“不允许颠覆、只能原地改”约束下的方案。若已确认可以推翻现有架构，请以 `GREENFIELD_ARCHITECTURE_CN.md` 为主决策文档；本文可作为“渐进式改造”的备选路径。

---

## 0. 确认理解

你的意思是：

1. **继续用现在这个项目**，不换框架、不换语言、不推倒重来。
2. **把底层性能修好**：50 路/台、每路最多 5 个检测项、多场景并存。
3. **功能从成熟开源项目借**：Frigate 的帧路径/事件/录像，DeepCamera 的算法技能化/硬件适配，EasyNVR 的接入/报警模型，vibecam 的隐患领域模型。
4. **最终目标是“AI 服务器直接接摄像头，替代人看监控”**，不是做一个通用 NVR。

这个理解是对的，而且比“选一个开源项目当底座”更现实。下面的方案按这个前提重写。

---

## 1. 三条原则

### 原则一：先修“脊柱”，再加“器官”

当前项目不是功能不够，而是数据面有五个结构性单点（单转发线程、单事件线程、SQLite 全局锁、每路一进程、单媒体/SIP 实例）。在这些单点上继续堆功能，只会让系统更慢、更难维护。

**顺序必须是：推理调度 → 事件链路 → 数据模型 → 功能扩展。**

### 原则二：能原地改的，不新开服务

- Django 继续做控制面、UI、API、权限、配置。
- 分析/推理/报警先做成**同仓库的独立 worker 进程**，不急着拆微服务。
- 只有当某个模块的容量或故障域真的成为瓶颈时，才拆出去。

### 原则三：每个功能都要挂在“新契约”上

禁止继续往 `pipeline.py` 里堆 `if event_type == ...`。  
新增检测项、规则、模型，必须走统一的：

```
检测项定义 → 模型组 → 调度器 → 规则引擎 → 事件/报警
```

否则功能越多，单体越不可维护。

---

## 2. 现有资产的“保留 / 改造 / 新增”

### 2.1 保留（不动或小改）

| 资产 | 原因 |
|---|---|
| Django 控制面、用户/权限、模板/页面 | 低 QPS，重写收益低 |
| `/open/*`、`/inner/*` API | 兼容现有前端和第三方 |
| `StreamModel`（`av_stream`） | 继续作为摄像头/流的主表，后续加适配层 |
| `ZoneModel`（`av_zone`） | 区域/多边形规则可继续用 |
| `AlgorithmModel`（`av_algorithm`） | 扩展为“检测器插件元数据”，不重建 |
| `BizAlgorithmModel`（`av_biz_algorithm`） | 扩展为“业务规则/检测项绑定”，不重建 |
| GB28181/SIP/ZLM 接入代码 | 这是当前项目最值钱的部分 |

### 2.2 改造（保留接口，换内部实现）

| 模块 | 现状 | 改造方向 |
|---|---|---|
| `analysis/manager.py` | 单转发线程同步等待 | 有界并发提交 + deadline + 新鲜度 |
| `analysis/inference_pool.py` | 每模型一次请求、每请求解一次 JPEG | 每帧一次请求、一次解码、多模型共享 |
| `analysis/pipeline.py` | 整帧推理、每路全局节流 | 运动门控 + 区域裁剪 + 按检测项节流 |
| `analysis/event_bridge.py` | 单线程消费全部事件 | 多消费者/批量落库/背压 |
| `services/alarm_service.py` | 每条报警查一次、写一次 | 批量 + 幂等键 + 合并 |
| `utils/Database.py` | 进程级全局锁 | 去掉全局锁，改 WAL + 单写线程 |
| `recording/manager.py` | 每路一个 ffmpeg | 改用 ZLM 录制 + 分层保留 |
| `apps.py` | 只在 runserver 子进程启动 | 独立 worker 入口 |
| `settings.py` | DEBUG=True + SQLite | 生产配置 + WAL；后续可选 PG |

### 2.3 新增（按阶段加，不一次全上）

| 新增 | 作用 | 阶段 |
|---|---|---|
| `analysis/scheduler.py` | 任务租约、deadline、优先级、批处理 | P1 |
| `analysis/detector_registry.py` | 检测器插件注册与能力匹配 | P1 |
| `analysis/region.py` | 运动框聚类、区域裁剪、静止降频 | P1 |
| `events/` | 事件生产/消费/outbox/幂等 | P2 |
| `alarm_plan` / `alarm_merge` | 预案、合并、复核、严重级别 | P2 |
| `scene_preset` / `camera_profile` | 场景预设 + 每路覆盖项 | P3 |
| `hazard_item` | vibecam 137 项检测项元数据 | P3 |
| `capability_pack` | 能力包安装/回滚/许可 | P4 |
| `metrics/` | Prometheus 指标 + trace | P0 |

---

## 3. 功能借鉴矩阵

### 3.1 性能与数据面

| 能力 | 参考 | 落到现有模块 | 改动要点 | 优先级 |
|---|---|---|---|---|
| 单转发线程 → 并发调度 | Frigate | `analysis/manager.py:251` | 有界 `ThreadPoolExecutor` + future，不再同步等 | P0 |
| 每模型 JPEG → 每帧一次解码 | Frigate + 自身 | `inference_pool.py` | 请求带 `algo_ids`，worker 解码一次跑多个模型 | P0 |
| 帧队列丢旧保新 | Frigate `frame_queue maxsize=2` | `pipeline.py` 帧队列 | 满则丢最旧，记录 `drop_reason` | P0 |
| 运动门控 + 区域裁剪 | Frigate `video/detect.py` | `pipeline._process_frame` | 运动框聚类 → region → 裁剪缩放 | P1 |
| 静止目标降频 | Frigate `stationary` | `pipeline` | 静止 N 帧后隔帧复检 | P1 |
| 共享内存帧 | Frigate | `pipeline`/`inference_pool` | 先做“每帧一次编码”，再评估 shm | P1/P2 |
| 检测器插件 | Frigate `DetectionApi` + DeepCamera `HardwareEnv` | `analysis/engines/*` | 注册表 + 能力声明 + 运行时依赖 | P1/P2 |
| 模型组批处理 | Frigate + Triton | `inference_pool` | 按模型/分辨率合批，batch 8~16 | P1 |
| watchdog + 丢弃告警 | Frigate | `manager` + `metrics` | 每路状态、陈旧检测、重启 grace | P0 |

### 3.2 接入与媒体

| 能力 | 参考 | 落到现有模块 | 改动要点 | 优先级 |
|---|---|---|---|---|
| 设备/通道分层 | EasyNVR | 新增 `device`/`channel`，`av_stream` 做适配 | 只对 GB28181 多通道场景启用 | P3 |
| 媒体节点注册/路由 | EasyNVR | `MediaServerManager` | 节点表 + 心跳 + 路由 + 租约 | P3 |
| 短时拉流鉴权 | EasyNVR | 新增 `stream_auth` | token + 过期 + 最大会话 | P3 |
| 按需拉流 | EasyNVR | `MediaServerManager` | 无人看/无分析时停流，有订阅再拉 | P3 |
| 一路只拉一次 + 重流 | Frigate/go2rtc | ZLM | 预览/分析/录像共享会话 | P3 |
| 录像分层保留 | Frigate | `recording/manager` | all/motion/active_objects + pre/post | P2/P3 |
| 子码流分析 | Frigate | `pipeline` | 主码流录像，子码流检测 | P1 |

### 3.3 报警与复核

| 能力 | 参考 | 落到现有模块 | 改动要点 | 优先级 |
|---|---|---|---|---|
| 预案 + 通道绑定 | EasyNVR | 新增 `alarm_plan`/`alarm_plan_channel` | 一个预案绑多路，支持优先级/抓图/录像 | P2 |
| 去重键 + 合并窗口 | EasyNVR | `alarm_service` | `idempotency_key` + `merge_window` | P2 |
| alert/detection 严重级别 | Frigate review | `alarm` 表加 `severity` | 不是两种检测器，是同一事件的分级 | P2 |
| 同路事件不重叠 | Frigate review | `alarm_merge` | 聚合窗口，前端按 merge 展示 | P2 |
| 确认/降级/驳回 | vibecam L3 | `alarm` 加 `state`/`reason` | 驳回数据回流训练 | P2 |
| SSE/WebSocket 推送 | EasyNVR + Frigate | 新增 `notify` | 替换高频轮询 | P2 |
| 通知失败重试/死信 | 通用 | `notify_task` | 独立 worker + 退避 | P2 |

### 3.4 算法与领域

| 能力 | 参考 | 落到现有模块 | 改动要点 | 优先级 |
|---|---|---|---|---|
| 算法 manifest | DeepCamera `SKILL.md` | `AlgorithmModel` 加 `manifest_json` | 参数 schema、能力、硬件要求、版本 | P2 |
| 硬件自动适配 | DeepCamera `env_config.py` | `engines/*` | ONNX→TensorRT/OpenVINO/CoreML 产物 | P3 |
| 137 项检测项目录 | vibecam `hazard-items.yaml` | 新增 `hazard_item` | 与 `BizAlgorithmModel` 绑定 | P3 |
| 20 个共享模型组 | vibecam | `AlgorithmModel.model_group` | 一个组一个多标签模型 | P3 |
| 7 个场景预设 | vibecam | 新增 `scene_preset` | 预设 → 检测项集合 | P3 |
| 每路配置 | vibecam | 新增 `camera_profile` | 1 预设 + ≤5 覆盖项 + 阈值 | P3 |
| 机位体检 | vibecam | 新增 `camera_check` | `camera_req` + 最小目标像素 | P3 |
| 能力包 | vibecam | 新增 `capability_pack` | 安装/回滚/许可/依赖 | P4 |
| 语义搜索 | Frigate embeddings | 新增 `enrichment` | CLIP 嵌入 + 检索 | P4 |
| VLM 描述/研判 | Frigate GenAI + vibecam L3 | `LLMModel` 扩展 | 异步、限流、采样 | P3/P4 |

---

## 4. 底层性能改造路线（原地）

### P0：两周止血（不改表结构）

| # | 改动 | 预期 |
|---|---|---|
| 1 | 去掉单转发线程，改有界并发提交 | 推理吞吐从 1 路并发 → worker 数并发 |
| 2 | 推理请求改为“一帧多模型”，worker 解码一次 | 多模型场景吞吐提升 3~5 倍 |
| 3 | 帧队列固定 2 格，满则丢最旧 | 延迟不累积 |
| 4 | 报警批量插入 + 去掉逐条 `StreamModel.get` | 报警吞吐提升 3~10 倍 |
| 5 | SQLite 开 WAL + 单写线程 | 降低读写锁冲突 |
| 6 | `manage.py run_workers` 独立进程 | 不再依赖 `runserver` |
| 7 | 录像改用 ZLM 内置录制 | 去掉每路一个 ffmpeg |
| 8 | 指标 + 每路 watchdog | 丢弃/积压可定位 |

**验收：** 50 路 0.2 fps、单模型，稳定 24 h；推理 P95 < 300 ms；无静默丢弃。

### P1：四周调度重构

- 新增 `scheduler.py`：任务租约、deadline、优先级、重试。
- 新增 `region.py`：运动框聚类 + 区域裁剪 + 静止降频。
- 推理池改为“按模型组合批”，batch 8~16。
- `DetectorPlugin` 注册表：模型格式、设备、输入尺寸、batch 能力。
- 子码流分析：主码流只录像，子码流做检测。

**验收：** 50 路 0.2~0.5 fps、每路 3~5 个模型组，24 h 稳定；端到端 P95 < 3 s。

### P2：四周事件与报警

- 新增 `alarm_plan`、`alarm_merge`、`event_outbox`。
- `alarm` 加 `severity/state/idempotency_key/merged_into`。
- 双写旧 `av_alarm`，读路径按开关切新。
- 报警消费者多实例，批量 upsert。
- SSE 推送替换轮询；通知独立 worker。

**验收：** 100 条/秒持续 30 min；重启/重放不丢不重；确认/驳回可追溯。

### P3：四周领域与接入

- 导入 vibecam `hazard-items.yaml` → `hazard_item`。
- 新增 `scene_preset`、`camera_profile`、`camera_check`。
- `AlgorithmModel` 加 `model_group`、`manifest_json`；`BizAlgorithmModel` 绑定 `hazard_item`。
- 设备/通道/媒体节点/路由/鉴权（仅 GB28181 多通道需要）。
- 录像分层保留 + 按需拉流。

**验收：** 50 路、7 个场景预设、20 个模型组可按需加载；杀掉媒体节点 30 s 内恢复。

### P4：四周规模化

- 50 路长稳 + 混沌测试。
- 可选 PostgreSQL/ClickHouse（当单机 SQLite 真的成为瓶颈）。
- 可选 Triton（当 GPU 利用率/批处理成为瓶颈）。
- 可选多实例/Cell（当单机 50 路不够）。
- 语义搜索、VLM 描述、能力包、端侧样本回流。

---

## 5. 50 路容量与配置

### 5.1 推荐默认值

| 项 | 建议 |
|---|---|
| 分析取流 | 子码流 720p，NVDEC/硬件解码 |
| 连续采样 | 0.2~0.5 fps |
| 事件 burst | 1~2 fps，5~10 秒 |
| 每路模型组 | 3~5 个 |
| 批处理 | batch 8~16，按模型/分辨率聚合 |
| L3 | 规则优先，VLM ≤0.5% 事件 |
| 报警 | 批量落库 + 合并窗口 30~60 s |

### 5.2 算力账

| 采样率 | 50 路 × 4 组 | 评价 |
|---:|---:|---|
| 0.2 fps | 40 次/秒 | 单卡轻松 |
| 0.5 fps | 100 次/秒 | 单卡可行 |
| 1.0 fps | 200 次/秒 | 单卡可行，但 L3 压力大 |

真正要控制的是 L3：

| 采样率 | 1% 触发事件/天 | VLM GPU·h/天 |
|---:|---:|---:|
| 0.2 fps | 8,640 | 7.2~21.6 |
| 0.5 fps | 21,600 | 18~54 |
| 1.0 fps | 43,200 | 36~108 |

**结论：50 路默认 0.2~0.5 fps，VLM 只处理疑难事件；1 fps 只用于事件 burst，不做全天常态。**

---

## 6. vibecam 137 项怎么落到现有模型

不要新建一套并行体系，做“扩展字段 + 新表”：

### 6.1 新增 `hazard_item`

```text
id, name, group_code, detect_types, level, enabled_by_default,
verify_policy, data_dep, model_group, camera_req, scene_codes,
source_volume, knowledge_ref, locatability, notes
```

### 6.2 扩展 `AlgorithmModel`

```text
+ model_group      # 20 个共享模型组
+ manifest_json    # 参数 schema / 能力 / 硬件要求 / 版本
+ backend          # onnx / tensorrt / openvino / torch
+ max_batch
```

### 6.3 扩展 `BizAlgorithmModel`

```text
+ hazard_item_id   # 绑定 137 项之一
+ severity         # L1/L2/L3
+ cutoff_time      # 合并/切段窗口
+ required_zones   # 必须进入的区域
+ review_policy    # none/baseline/labeled/concurrent
```

### 6.4 新增 `scene_preset` / `camera_profile`

```text
scene_preset: id, name, item_ids, camera_req
camera_profile: stream_id, scene_preset_id, extra_item_ids,
                zones_json, sampling_json, thresholds_json, camera_check_json
```

### 6.5 编译关系

```
camera_profile
  → active_item_ids（预设 + 覆盖，去重）
  → active_model_groups（通常 3~5 个）
  → 采样计划
  → 批处理队列
```

这样 137 项只是“标签/规则”，不会变成 137 个模型。

---

## 7. 不做什么

| 不做 | 原因 |
|---|---|
| 不用 Go 重写 Django | 控制面低 QPS，重写风险高、收益低 |
| 不引入 Kafka/K8s/Triton 作为第一步 | 先用现有进程内队列 + PG/SQLite 跑到瓶颈，再换 |
| 不一次性替换 `av_stream` | 用适配层/新增表，保证 `/open/*` 兼容 |
| 不建 137 个模型 | 20 个共享模型组 |
| 不让每个功能都加 `if` 到 `pipeline.py` | 统一走检测项/规则/插件接口 |
| 不把 L1/L2/L3 放同一个进程/GPU | 三条独立队列 + 独立配额 |
| 不追求“全自动标注” | 自动标注 + 人工校验 + 驳回回流 |
| 不为了“技能化”每路起一个技能进程 | 技能是部署单元，一个进程服务多路 |

---

## 8. 未来两周任务清单

| # | 任务 | 产出 |
|---|---|---|
| 1 | 50 路合成流测试床 | 可注入断流/抖动/丢包 |
| 2 | 推理协议改为“一帧多模型” | 吞吐对比报告 |
| 3 | 去掉单转发线程 | 并发提交补丁 |
| 4 | 报警批量写 + WAL | 报警压测报告 |
| 5 | `run_workers` 独立进程 | 启动脚本 |
| 6 | ZLM 录制替换每路 ffmpeg | 录制验证 |
| 7 | 指标 + watchdog | Prometheus 面板 |
| 8 | `hazard_item` schema 定稿 | 迁移草案 |
| 9 | 3 个模型组 MVP（PPE/EDGE/FIRE） | 模型清单 + 评估集 |
| 10 | 50 路 24 h 基线 | 容量报告 |

---

## 9. 验收口径

| 指标 | P0 | P1 | P2 | P3 |
|---|---|---|---|---|
| 路数 | 50 × 0.2 fps | 50 × 0.2~0.5 fps | 同左 | 同左 |
| 每路模型组 | 1 | 3~5 | 3~5 | 3~5 |
| 推理 P95 | < 300 ms | < 200 ms | < 200 ms | < 200 ms |
| 端到端报警 P95 | — | < 3 s | < 3 s | < 3 s |
| 报警丢失 | 0 | 0 | 0 | 0 |
| 报警重复 | — | — | < 0.1% | < 0.1% |
| 静默丢弃 | 0 | 0 | 0 | 0 |
| 单路故障影响 | 仅本路 | 仅本路 | 仅本路 | 仅本路/可迁移 |

---

## 10. 一句话

**现有项目是“能长肉”的骨架，不是“该换掉”的旧房。先花两周把单转发线程、单事件线程、SQLite 全局锁和每路 ffmpeg 这四个血栓通掉，再按 P1~P3 把 Frigate/DeepCamera/EasyNVR/vibecam 的能力接进来。50 路不需要重写，需要的是把“每路一进程 + 单线程”换成“共享调度 + 批处理 + 事件链路”。**
