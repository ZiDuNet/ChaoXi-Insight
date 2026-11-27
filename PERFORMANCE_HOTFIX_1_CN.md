# 性能热修 #1：拆掉单推理转发线程与抢响应队列

> 日期：2026-11-21  
> 范围：`app/analysis/manager.py`、`inference_pool.py`、`process_worker.py`、`remote_detector.py`  
> 目标：先把“并发在途请求数”从 1 提到 worker 数，并修掉多摄像头进程抢同一个响应队列导致的随机超时。

---

## 1. 改了什么

### 1.1 旧结构

```text
50 个摄像头子进程
  → 共享 _infer_req_q
  → 1 个 infer-forwarder 线程
  → InferenceProcessPool.detect_jpeg() 同步等待
  → 共享 _infer_resp_q
  → 50 个摄像头子进程抢同一个响应队列
```

两个硬伤：

1. **单转发线程**：即使 `analysisInferenceWorkers=2`，同一时刻也只有 1 个请求在途；吞吐上限是 `1 / 单次推理延迟`。
2. **共享响应队列**：每个摄像头进程都启动了一个 drainer 读同一个 `_infer_resp_q`，会互相抢走别人的响应，抢到不匹配的 `req_id` 就丢弃，表现为随机超时、偶发不报警。

### 1.2 新结构

```text
50 个摄像头子进程
  → 共享 request queue
  → N 个 shared inference worker（直接消费，无转发线程）
  → 共享 response queue
  → 主进程 router 按 stream_id 分发
  → 每路自己的 response queue
```

关键点：

- worker 直接消费请求，在途请求数 = worker 数；
- 每路一个响应队列，彻底消除跨进程抢响应；
- router 只做 `stream_id -> queue` 的转发，不做推理，不会成为吞吐瓶颈；
- 摄像头退出/消费过慢时，router 丢最旧响应，绝不阻塞其他摄像头；
- 禁用算法集合改为 `Manager.dict()` 共享，worker 直接跳过，不需要主进程拦截；
- 旧 `InferenceProcessPool` 保留，供兼容/回退使用；共享推理默认走新调度器。

### 1.3 配置

`config.json`：

```json
{
  "analysisSharedInference": true,
  "analysisInferenceWorkers": 2
}
```

- `analysisSharedInference=true`：使用新的共享推理调度器；
- `analysisInferenceWorkers`：在途请求上限，也是 worker 进程数；
- 每个 worker 会各自加载一份模型，GPU 显存要按 `worker 数 × 单模型占用` 预留；
- 回退：设 `analysisSharedInference=false`，每路在子进程内本地推理（内存更高，但不经过共享调度器）。

---

## 2. 压测结果

测试条件：

- 机器：当前开发机，CPU 推理；
- 模型：`static/upload/weight/20260705205352_yolo11n.onnx`；
- 输入：`static/images/720p.jpg`；
- 采样：8 路虚拟 stream，40 个请求；
- 进程启动：`spawn`，与生产一致；
- 命令：`python bench_inference_dispatcher.py --ctx spawn --workers N --requests 40 --streams 8`。

| workers | 吞吐（req/s） | P50（ms） | P95（ms） | 说明 |
|---:|---:|---:|---:|---|
| 1 | 7.77 | 4530 | 5116 | 单 worker，等价旧结构的上限 |
| 2 | 9.93 | 2467 | 4011 | 在途请求变 2，P50 约减半 |

CPU 推理受核数和内存带宽限制，2 worker 只有约 28% 吞吐提升；换到 GPU 后，单次推理释放 GIL/CPU，worker 并发的收益会明显更大。  
这个测试的目的不是证明 CPU 很快，而是证明**旧结构的天花板被拆掉了**，并且 spawn 模式下路由/并发是可用的。

---

## 3. 改动文件

| 文件 | 改动 |
|---|---|
| `app/analysis/inference_pool.py` | 新增 `SharedInferenceDispatcher`；worker 响应带 `stream_id`；支持共享禁用集合 |
| `app/analysis/manager.py` | 删除单转发线程；启动/重启共享调度器；每路注册独立响应队列；状态接口 |
| `app/analysis/process_worker.py` | 传递 `stream_id` 和每路响应队列 |
| `app/analysis/remote_detector.py` | 请求带 `stream_id` |
| `app/views/ControlView.py` | 状态页改用 `AnalysisManager.inference_status()` |
| `app/tests.py` | 增加 router 路由/丢包单测 |
| `bench_inference_dispatcher.py` | 新增 spawn/fork 压测脚本 |

---

## 4. 验证

```bash
# 单测
.venv/bin/python manage.py test app.tests -v 2

# 语法检查
.venv/bin/python -m compileall -q app

# 压测（spawn，与生产一致）
.venv/bin/python bench_inference_dispatcher.py --ctx spawn --workers 1 --requests 40
.venv/bin/python bench_inference_dispatcher.py --ctx spawn --workers 2 --requests 40
```

验收：

- 两个 router 单测通过；
- 压测无 `dropped`、无超时；
- 状态页能看到 `workers/workers_alive/streams/routed/dropped`；
- 停流/重启分析后，`streams` 数量能回落，无残留。

---

## 5. 还没解决什么

这次只拆了“单转发线程 + 抢响应”两个单点，以下仍然是下一阶段重点：

| 问题 | 现状 | 下一步 |
|---|---|---|
| 真正的 GPU 批处理 | 每个请求单帧前向 | 按 `(model, bucket)` 聚合 batch 8~16 |
| 每路 OpenCV 解码 | 50 路 = 50 个解码器 | 共享 sampler + ZLM 快照/子码流 |
| 每路一进程 | 50 路 = 50 个 Python 进程 | 采样/规则按节点分片，不再一路一进程 |
| 报警全局节流 | 同帧多目标只报一条 | 改为 per-track/per-rule 去重 + 令牌桶 |
| 单事件线程写库 | 报警高峰排队 | 批量写 + Outbox + 单写者 |
| 推理 worker 各加载一份模型 | 显存随 worker 数增加 | 单进程多 session/共享权重，或按显存预算限 worker |

---

## 6. 建议的下一步顺序

1. **先观察**：现场跑 10 路，确认 `dropped=0`、无随机超时、P95 下降；
2. **再批处理**：在 dispatcher 里按模型聚合请求，做 batch 8~16；
3. **再解耦解码**：把每路 OpenCV 解码换成 ZLM 快照/子码流采样；
4. **最后拆进程**：按目标架构把 `sampler/inference/rules` 做成节点角色。

不要一次把 2/3/4 全上，先把这次热修的现场数据拿到，否则无法判断下一刀砍在哪里。
