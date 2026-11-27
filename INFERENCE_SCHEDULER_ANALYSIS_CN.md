# 推理调度层分析：8 个模型 × 2 个 Worker 到底发生了什么

> 结论先行：当前 `SharedInferenceDispatcher` 是“共享进程池 + 全局 FIFO”，不是调度器。
> 8 个模型 + 2 个 worker 并不会变成 8 路并行，而是“2 个执行槽位 + 最多 16 份模型副本 + 无批处理 + 无模型亲和”。
> 真正缺的不是更多 worker，而是 **模型感知的调度层**。

---

## 0. 一句话回答

**8 个模型、2 个 worker 时：**

1. 每个 worker 按需加载模型，两个 worker 都可能把 8 个模型各加载一遍 → 最多 **16 份引擎实例**；
2. 同一时刻最多只有 **2 个推理在执行**，其余请求在全局 FIFO 队列里排队；
3. 每路摄像头的 5 个检测器是**串行**调用，单帧延迟 = 5 次排队 + 5 次推理；
4. 没有 batch，10 路摄像头同时请求同一个模型，也是 2 个 2 个地跑；
5. 队列满/超时后静默返回空结果，表现为“漏检”，而不是报错；
6. 模型加载发生在请求处理线程里，加载期间该 worker 完全阻塞，容易触发 30 秒超时。

所以：**2 个 worker 能不能扛住 8 个模型，不取决于模型数量，取决于“请求速率 × 单次推理耗时 × 模型副本内存”。** 但当前结构在 8 模型场景下一定不是最优，且很容易 OOM/超时。

---

## 1. 代码级真实行为

### 1.1 启动：一个全局队列 + N 个 worker

`SharedInferenceDispatcher.__init__` 创建：

- 一个共享 `req_queue`（默认 512）；
- 一个共享 `resp_queue`（默认 512）；
- 2 个 `_inference_worker_loop` 子进程。

所有摄像头子进程拿到的是**同一个** `req_queue`：

```python
# app/analysis/manager.py
proc = self._mp_ctx.Process(
    target=pipeline_process_main,
    args=(config, event_queue, cmd_queue, self._status_dict,
          self._dispatcher.req_queue if use_shared else None,
          stream_resp_q),
)
```

### 1.2 每路摄像头：N 个检测器共享同一个请求队列

`_build_detectors_in_process` 为每个算法创建一个 `RemoteDetector`，它们都指向同一个 `infer_req_q`：

```python
# app/analysis/process_worker.py
for spec in algorithm_specs:
    detectors.append({
        "algorithm_id": spec.get("id", 0),
        "algorithm_name": spec.get("name", ""),
        "engine": RemoteDetector(spec, infer_req_q, infer_resp_q, stream_id=stream_id),
    })
```

### 1.3 每帧：检测器串行执行

```python
# app/analysis/pipeline.py:327
for d in self._detectors:
    eng = d.get("engine")
    res = eng.detect(frame)
```

`RemoteDetector.detect` 是同步阻塞的：发请求 → 等响应 → 超时 30 秒返回空。

**所以一路摄像头挂 5 个模型，单帧耗时是 5 次串行之和，不是 5 次并发取最大值。**

### 1.4 每个检测器各自编码一次 JPEG

```python
# app/analysis/remote_detector.py:92
ok, buf = cv2.imencode(".jpg", send, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
```

同一帧被 5 个检测器各编码一次、各跨进程一次、worker 再各解码一次。

### 1.5 worker：谁空闲谁取，模型按需加载

```python
# app/analysis/inference_pool.py
msg = req_queue.get(timeout=1.0)          # 全局 FIFO，没有模型路由
key = (algo_id, engine, model_file, conf, iou, w, h, task, device)
eng = engines.get(key)
if eng is None:
    eng = EngineFactory.create(...)
    eng.load()                            # 同步加载，阻塞当前 worker
    engines[key] = eng                    # 永不淘汰
```

关键点：

- **没有模型亲和**：同一个模型可能被 worker0 和 worker1 各加载一次；
- **没有模型副本管理**：`engines` 只增不减；
- **key 包含阈值**：同一模型文件、不同 `conf/iou` 会被当成不同引擎，重复加载；
- **加载在请求路径上**：加载 2 秒，队列里其他请求就等 2 秒。

### 1.6 响应路由：按 stream_id 回各自的队列

这部分热修是对的：worker 回包带 `stream_id`，主进程 router 分发到每路独立响应队列，避免 50 路抢同一个队列。

但它只解决了“回包不串路”，没有解决“请求怎么排、模型怎么放、批怎么攒”。

---

## 2. 8 模型 × 2 Worker 的四种典型结果

### 2.1 8 个小模型、低帧率

- 请求速率：50 路 × 5 模型 × 0.5 fps = 125 req/s；
- 单次推理 10 ms，2 worker 理论上限 200 req/s；
- 看起来能扛，但两个 worker 可能各加载 8 个模型 → 16 份权重；
- 一旦有模型加载/换模，worker 阻塞，P95 抖动。

**结论：能跑，但内存浪费一倍，延迟不稳定。**

### 2.2 8 个中等模型、5 模型/路

- 单次推理 20 ms，2 worker 上限 100 req/s；
- 需求 125 req/s，已经超过上限；
- 队列持续增长，30 秒后开始超时，`RemoteDetector` 返回空；
- 表现出来是“某些摄像头一段时间完全没有检测结果”。

**结论：过载，且是静默漏检。**

### 2.3 1 个重模型 + 7 个轻模型

- 重模型 200 ms，轻模型 10 ms；
- 两个 worker 中任意一个取到重模型，就被占用 200 ms；
- 如果两个 worker 同时取到重模型，7 个轻模型全部排队；
- 典型队头阻塞（head-of-line blocking）。

**结论：FIFO 没有优先级，重模型会拖垮全局。**

### 2.4 同一模型、不同阈值

- 8 个模型文件，但 50 路摄像头各有不同 `conf_threshold`；
- 当前 key 把阈值算进去；
- 每个 worker 可能为同一个模型加载多份引擎；
- 极端情况：8 模型 × 5 种阈值 × 2 worker = **80 份引擎**。

**结论：阈值应该属于后处理，不属于模型实例。**

---

## 3. 当前缺的到底是什么

当前只有两层：

```
摄像头子进程 → 全局 FIFO → worker（谁空谁取）
```

缺的是中间这一整层：

| 层 | 职责 | 当前状态 |
|---|---|---|
| L0 模型注册表 | model_id、产物、后端、精度、输入桶、显存、版本 | 无，靠 algo dict 临时传 |
| L1 放置/副本管理 | 哪个模型放在哪个 worker、几份副本、何时加载/淘汰 | 无，谁取到谁加载 |
| L2 请求路由 | 按 model_id 路由到持有该模型的 worker | 无，全局 FIFO |
| L3 队列/攒批 | 每模型队列、shape 桶、batch 窗口、优先级 | 无，单请求单帧 |
| L4 执行器 | TensorRT/ORT/OpenVINO、CUDA stream、并发度 | 只有同步单帧 `detect` |
| L5 生命周期/健康 | 预加载、预热、热切换、失败隔离、重启 | 只有整体 `restart()` |
| L6 策略/SLO | 截止时间、丢弃策略、公平性、配额 | 无，30 秒硬超时 |
| L7 可观测性 | 每模型队列深度、batch、P95、OOM、丢帧 | 只有全局 backlog |

**一句话：现在是“进程池”，不是“调度器”。**

进程池只回答“谁有空谁干”；调度器要回答：

1. 这个请求属于哪个模型？
2. 哪个 worker 持有这个模型？
3. 能不能和别的请求凑一个 batch？
4. 已经过期了吗？还值得算吗？
5. 显存/内存够不够？要不要淘汰别的模型？
6. 哪个摄像头应该优先？
7. 过载时丢谁、保谁？

---

## 4. 目标架构：模型感知的推理调度层

### 4.1 结构

```
摄像头 pipeline
  │  一帧只产生一个 FrameRef（共享内存/JPEG 一次）
  ▼
FrameGroup(camera_id, frame_id, ts, [model_ids], deadline)
  │
  ▼
ModelRouter ── model_id → ModelReplicaSet
  │               ├─ replica(worker0, state=ready)
  │               └─ replica(worker1, state=loading)
  ▼
Per-Model Queue（有界，按 camera 公平）
  │
  ▼
MicroBatcher（model_id + shape_bucket + max_batch + max_wait）
  │
  ▼
BackendExecutor（TensorRT / ORT / OpenVINO）
  │
  ▼
ResultJoiner（frame_id 聚合多模型结果）
  │
  ▼
摄像头 pipeline（跟踪/规则/报警）
```

### 4.2 核心数据结构

```python
ModelSpec = {
    "model_id": "ppe-v3",
    "artifact": "/models/ppe-v3.onnx",
    "backend": "tensorrt",          # 由 NodePlan 决定
    "precision": "fp16",
    "input_buckets": [(640, 640), (960, 544)],
    "max_batch": 8,
    "mem_mb": 620,
    "version": "2026-11-01",
}

InferenceRequest = {
    "req_id": "...",
    "frame_ref": FrameRef(...),     # 不是 JPEG bytes
    "camera_id": 12,
    "model_id": "ppe-v3",
    "shape_bucket": (960, 544),
    "priority": 1,                  # 0=报警 burst, 1=常规, 2=回填
    "deadline_ms": 2000,
    "postprocess": {"conf": 0.45, "iou": 0.5},  # 阈值不进模型 key
}
```

### 4.3 路由策略

三种策略，按模型大小选择：

| 策略 | 适用 | 行为 |
|---|---|---|
| 模型亲和（推荐） | 中大模型、显存敏感 | `model_id` 固定到某个 worker，避免重复加载 |
| 全副本 + 最少队列 | 小模型、内存充足 | 每个 worker 都加载，按队列长度选副本 |
| 专用 worker | 重模型 | 一个模型独占一个 worker/GPU，避免队头阻塞 |

8 模型 × 2 worker 的推荐初始放置：

```
worker0: model1, model2, model3, model4
worker1: model5, model6, model7, model8
```

每路摄像头的请求按 `model_id` 路由，不再“谁空谁取”。这样：

- 每个模型只加载 1 份；
- 每个 worker 只承担自己那 4 个模型；
- 如果 worker0 过载，可以把 model3 迁到 worker1（按实测负载再平衡）。

### 4.4 攒批策略

每个 `(model_id, shape_bucket)` 一个队列：

```
if queue.len >= max_batch:
    dispatch(max_batch)
elif oldest_request.age >= max_wait_ms:
    dispatch(queue.pop_all())
else:
    wait
```

- GPU：`max_batch` 8～16，`max_wait` 5～10 ms；
- CPU：`max_batch` 1～4，`max_wait` 10～20 ms；
- 同一 batch 必须同 shape、同 backend、同 precision；
- 不同 shape 走不同桶，不能混批。

**这一步才是吞吐的数量级提升。** 8 个模型、2 个 worker，如果不攒批，永远只有 2 路并发；攒批后，一个 worker 一次可以吃掉 8 路同模型请求。

### 4.5 优先级、截止时间、背压

- `priority=0`：报警触发后的 burst、人工预览；
- `priority=1`：常规周期分析；
- `priority=2`：回填、补算。

每条请求带 `deadline_ms`。worker 取到请求后先检查：

```
if now > deadline: drop, 记录 expired
```

绝不能把 10 秒前的帧送进 GPU。

每个摄像头有独立配额（token bucket），防止一路 8 模型把全局队列占满。队列满时：

- 丢该摄像头最旧的帧，不丢其他摄像头；
- `drop_oldest` 计数；
- 不阻塞解码线程。

### 4.6 Worker 数量策略

**worker 数量不是拍脑袋的 2，也不是越多越好。**

| 硬件 | 推荐 |
|---|---|
| 单 GPU | **1 个推理进程/GPU** + 多 CUDA stream + 攒批；不要 2 个进程各建一套 CUDA context |
| 多 GPU | 每 GPU 1 个进程；模型按显存放置 |
| CPU | worker 数 ≈ 物理核数 / 单次推理占用核数；模型亲和，避免每 worker 全量加载 |
| NPU | 每设备 1 个进程，按厂商 runtime 的并发能力定 |

GPU 上 2 个 worker 的常见后果：

- 两份 CUDA context；
- 两份 TensorRT engine 权重；
- 两个进程的 kernel 在 GPU 上交错，不能共享 batch；
- 显存翻倍，吞吐不一定提升。

**GPU 上更优的是 1 个进程 + 多 stream + 每模型 batcher；CPU 上才是多进程。**

---

## 5. 容量算账：2 个 worker 到底能扛多少

### 5.1 公式

```
需求 R = N × M × S
  N = 摄像头数
  M = 每路平均模型数
  S = 分析帧率

供给 C = W / T
  W = worker 数
  T = 单次推理平均耗时（秒）

利用率 ρ = R / C
```

`ρ < 0.7` 才比较稳；`ρ > 0.9` 时排队延迟会急剧上升。

### 5.2 2 个 worker 的供给

| 单次推理耗时 | 2 worker 理论上限 |
|---:|---:|
| 10 ms | 200 req/s |
| 20 ms | 100 req/s |
| 50 ms | 40 req/s |
| 100 ms | 20 req/s |

### 5.3 50 路摄像头的需求

| 每路模型数 | 0.2 fps | 0.5 fps | 1 fps | 5 fps |
|---:|---:|---:|---:|---:|
| 1 | 10 | 25 | 50 | 250 |
| 3 | 30 | 75 | 150 | 750 |
| 5 | 50 | 125 | 250 | 1250 |
| 8 | 80 | 200 | 400 | 2000 |

对照 2 worker / 20 ms（供给 100 req/s）：

- 1 模型 × 0.5 fps：25 → 轻松；
- 3 模型 × 0.5 fps：75 → 接近上限；
- 5 模型 × 0.5 fps：125 → 已过载；
- 8 模型 × 0.5 fps：200 → 严重过载；
- 任意配置 × 5 fps：必须靠攒批或多 worker/多机。

**所以“8 个模型 + 2 个 worker”不是配置问题，是供给模型问题。** 如果不攒批，只能靠加 worker；加 worker 又带来模型副本和显存问题。

### 5.4 攒批后的变化

假设 batch=8，单批耗时是单帧的 1.5 倍：

```
单 worker 吞吐 ≈ 8 / (1.5 × T)
T=20ms → 266 req/s
```

一个 worker 的吞吐就超过 2 个不攒批 worker。**这就是为什么调度层的核心是 batch，而不是 worker 数。**

---

## 6. 对当前代码的整改顺序

### P0：一周内，先止血（不改协议）

1. **修 engine key**：从 `(algo_id, conf, iou, ...)` 改为 `(model_id, backend, precision, shape_bucket)`；阈值移到后处理。
2. **一帧只编码一次**：`RemoteDetector` 接收共享的 JPEG/FrameRef，不再每个检测器各编码一次。
3. **每模型队列**：把全局 `req_queue` 拆成 `{model_id: Queue}`，worker 按自己持有的模型取任务。
4. **模型亲和**：启动时把模型分配到 worker，路由按 `model_id` 走，禁止“谁空谁取”。
5. **每模型指标**：队列深度、加载次数、P95、超时、丢弃。

验收：

- 8 模型 × 2 worker，稳态下总引擎副本 = 8，不是 16；
- 同一模型不同阈值不再重复加载；
- 同一帧只编码 1 次。

### P1：两到三周，建立真正的调度器

1. `ModelRegistry` + `ModelReplica` + `ModelRouter`；
2. 每模型 `MicroBatcher`（shape 桶 + max_batch + max_wait）；
3. 预加载/预热/加载状态（loading/ready/failed），请求 parking；
4. 截止时间 + 过期丢弃 + 摄像头配额；
5. worker 健康检查与单 worker 重启；
6. GPU 改为 1 进程/GPU + 多 stream；CPU 按核数定 worker。

验收：

- 50 路 × 5 模型 × 0.5 fps，P95 < 3s，drop < 1%；
- 队列有界，过载时丢旧帧而不是 30 秒超时；
- 8 模型 × 2 worker 不再出现模型重复加载；
- 单模型故障不影响其他模型。

### P2：与计划编译器合流

1. `InferencePlan` 输出模型组、每帧前向数、shape 桶；
2. `NodePlan` 输出模型放置、副本数、backend、batch；
3. 模型热切换/灰度/回滚；
4. 多节点时把 `ModelRouter` 扩展到节点级。

---

## 7. 最终判断

你的直觉是对的：**缺的是调度层，不是 worker。**

当前 `SharedInferenceDispatcher` 解决的是“50 路不要各自加载模型、不要抢同一个响应队列”，这是阶段 2 的正确一步；但它仍然是**进程池语义**：

- 没有模型注册表；
- 没有模型放置；
- 没有模型亲和；
- 没有 batch；
- 没有优先级/截止时间；
- 没有模型级健康与淘汰。

8 个模型 + 2 个 worker 只是把这个缺陷放大：

- 最多 16 份模型副本；
- 最多 2 路并发；
- 每路 5 个模型串行；
- 全局 FIFO 队头阻塞；
- 过载时静默漏检。

正确的顺序是：

> **先做模型感知的调度层（注册、放置、路由、攒批、截止时间、背压），再根据实测决定 worker 数和是否上多进程/多机。**

如果只能先做一件事，做 **按 model_id 的每模型队列 + 模型亲和 + 攒批**；这三件事的收益，远大于把 worker 从 2 调到 8。
