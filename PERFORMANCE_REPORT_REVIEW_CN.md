# 《rebucca 高性能 / 低占用 / 高并发整改方案 v1》评审

> 评审对象：用户提供的 332 行分析报告（下称“该报告”）
> 评审基准：当前 rebucca 代码 + 热修 #1 + 《INFERENCE_SCHEDULER_ANALYSIS_CN.md》
> 日期：2026-11-21

---

## 0. 总判定

**这是一份合格的 P0 性能止血方案，不是完整的底层架构方案。**

它比上一份“C++ 单进程重写”方案靠谱得多，因为它真正读了代码，抓到的瓶颈也基本准确：

- 解码方式错误；
- LLM 同步调用卡死 pipeline；
- 单帧单请求、无批处理、模型重复加载；
- 全局 DB 锁 + SQLite 默认日志模式；
- runserver 生产 + 前端轮询；
- IoU 跟踪器能力不足；
- L1/L2/L3 没有 QoS 隔离。

但它的可执行性有几处硬伤，其中 **gunicorn 4 worker** 会直接破坏当前 `AnalysisManager` 的单例模型，不能照抄。

### 0.1 评分

| 维度 | 分数（10） | 判断 |
|---|---:|---|
| 代码定位准确度 | 8 | 大部分坐标对得上，个别结论需要修正 |
| 瓶颈判断 | 9 | 解码、LLM、DB、批处理抓得准 |
| 方案可执行性 | 6 | gunicorn、ffmpeg、640×360 等需改造 |
| 架构完整性 | 4 | 缺模型调度、计划编译、多节点、事件可靠性 |
| 风险与回滚 | 7 | 有开关和回滚，但部分改动耦合较深 |
| **作为 P0 止血方案** | **7.5** | 可以采用，按修正后的顺序执行 |
| **作为底层架构方案** | **4.0** | 不足以支撑“任意 N 路、多硬件、多机” |

### 0.2 一句话

> **把该报告当作“未来 4 周的施工清单”，不要当作“新架构的总设计”。**

---

## 1. 它说对的部分

### 1.1 解码是第一瓶颈

该报告指出：

> OpenCV 的 `grab()` 只是“不转色彩空间”，H.264 解码照样发生；`frame_skip=4` 等于“解 5 帧扔 4 帧”。

这是对的。当前 `FrameSource.read()` 对每个交付帧执行 `frame_skip + 1` 次 `grab()`：

```python
# app/analysis/frames.py:98
for _ in range(self._frame_skip + 1):
    ok = self._cap.grab()
```

OpenCV 的 FFmpeg 后端下，`grab()` 通常已经完成解码，`retrieve()` 只是取回/转换。所以“降低分析帧率”并没有降低解码帧率，50 路 × 25fps 仍然接近 1250 次解码/秒。

**结论：这条判断正确，是当前最大的 CPU 浪费。**

### 1.2 LLM 同步调用在 pipeline 线程里

该报告定位到 `_llm_verify_track()` 和 `_check_llm_zones()`：

```python
# app/analysis/pipeline.py:487
result = utils.infer(biz_rule.get("llm_prompt", ""), buf.tobytes())
```

```python
# app/analysis/pipeline.py:550
result = utils.infer(rule.get("llm_prompt", ""), buf.tobytes())
```

LLM 超时默认 30 秒，直接跑在分析循环里。一次网络抖动，整路分析停 30 秒；更糟的是 `_llm_verify_track` 超时返回 `False`，会把本应产生的报警直接吞掉。

**结论：判断正确，而且比“卡顿”更严重的是“漏报”。**

### 1.3 单帧单请求、无批处理、模型重复加载

该报告指出 `inference_pool.py` 是“一帧一请求”，每个 worker 各自缓存引擎，模型在显存里存 N 份。

这与代码一致：

- worker 的 `engines` 是进程内字典，按 key 缓存；
- key 里包含 `algo_id / conf / iou / input_size`；
- 两个 worker 可能各自加载同一个模型；
- 没有 batch 接口，`detect(frame)` 一次只处理一张图。

**结论：判断正确。这是“8 模型 × 2 worker 最多 16 份引擎”的根源。**

### 1.4 全局 DB 锁 + SQLite 日志模式

该报告指出 `ThreadSafetyManager` 和 `Database` 用全局 `g_dbLock`，报警写入是单线程串行。

代码确实如此：

```python
# app/models.py:6
class ThreadSafetyManager(models.Manager):
    def get_queryset(self):
        with g_dbLock:
            ret = super(ThreadSafetyManager, self).get_queryset()
        return ret
```

```python
# app/utils/Database.py:3
g_dbLock = threading.Lock()
```

同时 `write_alarm()` 在单事件线程里逐条 `AlarmModel.objects.create()`，报警洪峰会把这个线程和全局锁一起拖住。

**结论：方向正确。WAL + 单写者 + 批量写是正确解法。**

### 1.5 runserver 生产 + 前端轮询

`deploy/ubuntu/run.sh:34` 确实是：

```bash
exec .venv/bin/python manage.py runserver "${BIND:-0.0.0.0:10001}"
```

50 路 × 多客户端 × 每秒轮询会产生大量请求，`runserver` 扛不住。

**结论：判断正确。但替换方式有硬伤，见 2.1。**

### 1.6 IoU 跟踪器不足

当前 `IoUTracker` 只有贪心 IoU 匹配，没有运动模型/外观特征。越线、方向、计数、滞留这类时序规则会系统性出错。

**结论：正确。ByteTrack 是合理升级方向，但要注意许可证，见 2.9。**

### 1.7 L1/L2/L3 没有 QoS 隔离

当前 L2 实时检测、L3 LLM 复核、未来的 L1 批跑共用同一套推理资源，没有优先级、配额、抢占。

**结论：正确。这是“白天一开批跑，实时就崩”的根源。**

### 1.8 自适应抽帧、ROI、运动门控

报告提出的三级状态（idle 1fps / active 5fps / hot 10fps）和 480p 灰度门控是合理方向。

**结论：可以采用，但要补坐标反变换和最小目标像素校验，见 2.5。**

### 1.9 压测方法与故障注入

50 路 mediamtx 合成流、10/25/50 阶梯、RTSP 断流、LLM 挂起、磁盘限速，这套压测设计是合格的。

**结论：直接采用。建议再加“模型加载失败、GPU OOM、worker 崩溃”三类故障。**

---

## 2. 必须修正的硬伤

### 2.1 gunicorn `-w 4` 会破坏 AnalysisManager 单例

报告建议：

```bash
gunicorn framework.wsgi:application -k gthread -w 4 --threads 8
```

**这条不能直接执行。**

当前 `AnalysisManager` 是进程内单例：

```python
# app/analysis/manager.py:89
class AnalysisManager(object):
    _instance = None
```

每个 gunicorn worker 是独立进程，会各自创建一个 `AnalysisManager`、各自的 `_status_dict`、各自的 pipeline 集合。后果：

1. 用户在 UI 点“启动分析”，请求落到 worker A，只有 A 启动 pipeline；
2. 状态查询落到 worker B，看到 0 路；
3. 停止分析落到 worker C，停不掉 A 的 pipeline；
4. 如果以后改成自动启动，4 个 worker 会启动 4 套 pipeline，抢同一批摄像头/队列。

更严重的是 `app/apps.py` 只在 `RUN_MAIN=true` 时执行 bootstrap：

```python
is_main_worker = os.environ.get("RUN_MAIN") == "true"
...
if not is_main_worker:
    return
```

gunicorn 不设置 `RUN_MAIN`，所以：

- ZLM 不会自动启动；
- schema upgrade / seed 不会执行；
- 后台服务不会 bootstrap。

**正确做法（二选一）：**

| 方案 | 做法 | 适用 |
|---|---|---|
| 过渡 | `gunicorn -w 1 --threads 16` | 保持单进程单例，先解决 runserver 性能 |
| 目标 | 把 AnalysisManager / ZLM 控制 / 推理服务拆成独立进程或 systemd 服务，Web 只做 API/BFF | 真正多 worker、多机 |

**在拆分之前，绝对不要 `-w 4`。**

### 2.2 “全库无 PRAGMA”是事实错误

报告说：

> `framework/settings.py:91-99` 注释声称有 PRAGMA，实际全库无 `journal_mode` / `synchronous` 设置。

实际上 `app/apps.py` 里有 `connection_created` 信号：

```python
cur.execute('PRAGMA journal_mode=DELETE;')
cur.execute('PRAGMA busy_timeout=5000;')
cur.execute('PRAGMA cache_size=-65536;')
cur.execute('PRAGMA temp_store=MEMORY;')
```

所以不是“没有 PRAGMA”，而是：

- 用了 `journal_mode=DELETE`，不是 WAL；
- 没有 `synchronous=NORMAL`；
- 没有 `mmap_size` / `wal_autocheckpoint`；
- 信号在 `app/apps.py`，不在 `settings.py`。

**正确做法：修改现有 `app/apps.py` 的信号，删掉 `journal_mode=DELETE`，换成 WAL 那一组。不要新增第二个重复信号。**

### 2.3 `ffmpeg -vf fps=5` 仍然解码全部源帧

报告的核心命令：

```bash
ffmpeg -i "$RTSP_URL" -vf "fps=5,scale=640:360" -f image2pipe -vcodec mjpeg pipe:1
```

`fps` 是**解码后的滤镜**。它只降低输出帧率，不会让 H.264 解码器少解码。25fps 源仍然是 25fps 解码，只是丢掉 20 帧。

所以报告说的“解码 CPU 降 80～90%”**只在以下条件成立**：

1. 摄像头/NVR 的子码流本身就降到 5～10fps；或
2. 使用 `-skip_frame nokey` 只解关键帧（但输出不是 5fps，而是 GOP 频率）；或
3. 使用硬件解码，把成本从 CPU 移走。

**正确做法：**

- 把“源侧降帧”作为第一优先级，摄像头子码流固定 720p / ≤10fps / GOP ≤2s；
- ffmpeg 命令加 `-skip_frame nokey` 做关键帧快照模式；
- 需要 5fps 非关键帧时，接受解码成本，或使用 NVDEC/VAAPI；
- 不要用 `fps` 滤镜宣称“省解码”。

### 2.4 固定 640×360 会伤害小目标

报告默认 `decodeOutputSize: [640, 360]`。这对大场景、远距离安全帽/边缘/火焰检测可能不够：

- 640×360 下，远处 20×40 像素的人会变成 10×20；
- letterbox 到 640×640 后有效像素更少；
- 小目标召回率会明显下降。

**正确做法：**

- 用分辨率桶，不用单一固定值；
- 至少 640×640、960×544、1280×736 三档；
- 接入时做 `min_pixels_per_object` 自检；
- 几何变换用 letterbox，ROI 存归一化坐标，检测框反变换回原始帧。

### 2.5 ROI 裁剪缺少坐标反变换

报告建议“按 zone 并集裁剪后再进推理”。这能省算力，但必须补：

- 裁剪框在原图中的偏移；
- 检测框从 crop 坐标反变换回原图；
- 跟踪 ID 在裁剪变化时保持稳定；
- 多块不连续 zone 的并集可能很大，裁剪收益有限。

否则越线、区域、滞留规则会全部算错。

### 2.6 NVDEC 并发会话的结论过度泛化

报告说：

> 消费级 GeForce 的 NVDEC 有并发会话上限（历史上 2～5 路），50 路会撞墙。

这个说法对部分 GeForce 型号成立，但不能直接套到本项目的目标机器：

- NVIDIA GB10 是数据中心/一体机形态，不是 GeForce；
- AMD AI Max+395 用的是 VCN，不是 NVDEC；
- ARM/NPU 机器又是另一套；
- 驱动版本、编解码格式、分辨率都会影响会话数。

**正确做法：把“解码会话数”作为 `HardwareProfile` 的实测项，不写死结论。**

### 2.7 复用分析 JPEG 当报警证据会丢清晰度

报告建议：

> 复用解码时已生成的 JPEG 字节，不二次 `cv2.imencode`。

这能省 CPU，但如果分析流是 640×360，报警证据就只有 640×360，无法看清人脸/安全帽/边缘细节。

**正确做法：**

- 分析帧可以低分辨率；
- 报警证据必须取 ZLM 原始码流快照，或保留原始分辨率关键帧环形缓冲；
- 只在证据图上做一次缩放/标注/编码；
- 不要把“分析 JPEG”和“证据 JPEG”混为一谈。

### 2.8 动态 batch 不是所有模型都支持

报告假设 TensorRT/OpenVINO 可以动态 batch。当前仓库里的 ONNX 模型可能是静态 shape/batch=1，尤其是 D-FINE 和部分 YOLO 导出。

**正确做法：**

- 模型注册表增加 `max_batch`、`dynamic_batch`、`input_buckets`；
- 静态模型按固定 batch 编译多个 engine，或退化为 batch=1；
- 不能动态 batch 的模型，不要进“统一 batch 调度器”；
- 训练/导出阶段做 ONNX 动态性检查。

### 2.9 ByteTrack 的许可证要确认

报告建议用 `ultralytics` 自带 tracker 或 `boxmot`。

- `ultralytics` 是 AGPL-3.0，与本项目闭源商用目标冲突；
- `boxmot` 的许可证也需要确认（不同版本可能不同）；
- 原始 ByteTrack 是 MIT，可以单独集成。

**正确做法：优先用 MIT 的 ByteTrack 实现，或自研轻量跟踪；不要把 AGPL 跟踪器带进主镜像。**

### 2.10 `torchvision.io.decode_jpeg(device='cuda')` 不能直接假设可用

当前 `requirements-linux.txt` 没有 `torchvision`，而且 GPU JPEG decode 依赖 CUDA 版 torchvision / nvJPEG，部署包会显著变大。

**正确做法：**

- 先验证目标机器上是否可用；
- 不可用时退回 CPU JPEG decode 或 ffmpeg 输出 raw；
- 不要把它写成 P0 必选项。

### 2.11 SQLite 没有“按天分区”

报告写“事件表按天分区（v1 SQLite，>80 路迁 PG）”。SQLite 不支持原生分区。

**正确做法：**

- 单表 + 时间索引 + 定期归档；
- 或按天建表/按天删表；
- >80 路或多机再迁 PostgreSQL；
- 迁移时保持 ORM/Repository 接口不变。

### 2.12 Redis Stream 不是单机必需

报告在事件层写“内存队列 / Redis Stream”。单机 50 路不需要 Redis：

- 进程内队列 + 单写线程 + SQLite WAL 足够；
- 需要可靠性就加 Outbox 表；
- Redis 只在多节点/多实例时考虑。

引入 Redis 会增加部署、内存、故障域，不符合“一体机简单部署”的目标。

### 2.13 8ms 攒批窗口在低帧率下几乎攒不到

50 路 × 5 模型 × 0.5fps = 125 req/s，平均 8ms 一个请求；按模型分组后，每个模型每 8ms 窗口平均不到 1 个请求。

**正确做法：自适应窗口：**

- 队列深、GPU 空闲 → 等 10～20ms；
- 队列浅、延迟敏感 → 立即发；
- 按 `(model_id, shape_bucket)` 分别攒；
- 不要固定 8ms 当成万能参数。

---

## 3. 它仍然缺的东西

### 3.1 模型感知的调度层

报告把 `InferencePool` 换成 `InferenceServer`，方向对，但只做到“一个 GPU 进程 + 攒批”，还缺：

- 模型注册表（model_id、artifact、backend、precision、bucket、max_batch、mem）；
- 模型放置（哪个模型在哪个 GPU/worker）；
- 模型亲和（避免每 worker 全量加载）；
- 每模型队列；
- 模型副本/驱逐/预热；
- 每模型 P95、队列深度、加载失败。

没有这些，8 个模型可以，20 个模型就会 LRU 抖动。

### 3.2 计划编译器

报告没有回答“50 路 × 5 情景如何从 250 次逻辑检测压到 50～100 次物理前向”。

这需要：

```
DetectionItem → ModelCapability → InferencePlan
```

否则“每路 5 个模型”永远等于“每帧 5 次前向”，只能靠加 GPU/降帧率硬扛。

### 3.3 多硬件与多节点

报告默认 NVIDIA + 单机。用户明确目标包括：

- GB10（ARM + 统一内存）；
- AMD AI Max+395（ROCm/MIGraphX/VCN）；
- x86 + 独显；
- ARM + NPU；
- 纯 CPU；
- 未来多机。

报告没有 `HardwareProfile`、`RuntimeBackend`、节点放置、故障重放置。

### 3.4 事件可靠性

报告有“事件队列 + 批量写”，但没有：

- Outbox；
- ACK；
- 幂等键；
- 断网续传；
- 崩溃恢复；
- 重复率指标。

报警是产品核心，不能只靠内存队列。

### 3.5 模型生命周期

报告没有：

- 模型版本/产物哈希；
- 热加载/热切换；
- 灰度/回滚；
- 模型与检测项兼容性；
- 模型加载失败隔离。

### 3.6 安全与生产化

报告没有提：

- `DEBUG=True`；
- 硬编码密钥；
- 默认密码；
- API 鉴权；
- 依赖漏洞。

这些不属于性能，但属于“能不能交付”。

---

## 4. 与调度层分析的合并

| 该报告条目 | 判定 | 合并方式 |
|---|---|---|
| OpenCV grab 解码浪费 | 直接采纳 | 先改源帧率/关键帧，再换 ffmpeg |
| LLM 异步化 | 直接采纳 | 独立 L3Worker + 降级 unverified |
| 单帧单请求 → 批处理 | 改造后采纳 | 加模型注册表、shape 桶、自适应窗口 |
| 每 GPU 1 个常驻进程 | 直接采纳 | 但要有模型放置/驱逐/健康检查 |
| 全局 DB 锁 + WAL | 直接采纳 | 修改现有 apps.py 信号，不新增重复信号 |
| gunicorn 4×8 | 不采纳 | 先 `-w 1 --threads N`，再拆独立服务 |
| ffmpeg `fps=5` 降解码 | 改造后采纳 | 加源侧降帧/`-skip_frame nokey` |
| 固定 640×360 | 改造后采纳 | 改分辨率桶 + letterbox + 最小像素校验 |
| 复用分析 JPEG 作证据 | 不采纳 | 证据用 ZLM 原图快照/原始帧环 |
| NVDEC 2～5 路结论 | 改造后采纳 | 改成 HardwareProfile 实测项 |
| ByteTrack | 改造后采纳 | 用 MIT 实现，避开 AGPL |
| Redis Stream | 暂缓 | 单机用内存队列 + SQLite Outbox |
| SQLite 按天分区 | 改造后采纳 | 单表+索引+归档，或按天表 |
| IoU → ByteTrack | 直接采纳 | 接口不变，参数按帧率重算 |
| 自适应抽帧/ROI | 直接采纳 | 补坐标反变换和证据链 |
| 压测/故障注入 | 直接采纳 | 再加模型加载失败/GPU OOM/worker 崩溃 |

---

## 5. 建议执行顺序

### 第 0 步：先测量，不要先重写

1. 10 路现场基线：`decode_fps`、`analysis_fps`、CPU、GPU、P95、丢帧；
2. 50 路 mediamtx 合成流；
3. 记录每个模型的加载时间、显存、单帧耗时；
4. 确认源流是否支持 720p/10fps 子码流。

### 第 1 步：止血（1 周）

1. 修 `FrameSource`：源侧降帧或 `-skip_frame nokey`，去掉无效 `grab()` 跳帧；
2. LLM 移出 pipeline：独立 L3 队列 + 线程池 + 超时降级；
3. SQLite：`journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout`，删除 `journal_mode=DELETE`；
4. 报警/快照异步：事件队列 + 单写线程 + 批量写；证据快照独立线程；
5. 去掉 `ThreadSafetyManager` 的全局读锁，所有写走单写者。

### 第 2 步：推理服务（2～3 周）

1. `InferencePool` → `InferenceServer`，每 GPU 1 个进程；
2. 模型注册表 + 每模型队列 + shape 桶 + 自适应 batch；
3. 模型亲和/预加载/预热/驱逐；
4. 每模型指标：队列、batch、P95、加载失败、OOM；
5. 8 模型 × 2 worker 的引擎副本从 16 降到 8。

### 第 3 步：Web 与服务化（1 周）

1. 先 `gunicorn -w 1 --threads 16` 替换 runserver；
2. 把 ZLM 控制、AnalysisManager、bootstrap 移到独立 systemd 服务；
3. 再考虑多 worker / 多进程 Web；
4. 前端轮询改 SSE/WebSocket；
5. nginx 直供静态和 ZLM。

### 第 4 步：跟踪与规则（2 周）

1. IoU → ByteTrack（MIT）；
2. track 环形缓冲 5～10 秒；
3. 关键 ROI 用 BoT-SORT/ReID（可选）；
4. 越线/方向/计数/滞留回归测试。

### 第 5 步：架构层（并行）

1. `DetectionItem / ModelCapability / InferencePlan`；
2. `HardwareProfile / RuntimeBackend`；
3. Outbox/幂等/证据链；
4. 多节点放置与故障重放置。

---

## 6. 结论

该报告的最大价值，是把“性能问题”从架构口号拉回到可定位的代码：

- 解码方式；
- 同步 LLM；
- 无批处理；
- DB 锁；
- runserver；
- IoU 跟踪。

这六条都对，而且比“换 C++”更值得先做。

但它不是底层架构方案：

- 没有模型调度层；
- 没有计划编译器；
- 没有多硬件/多节点；
- 没有事件可靠性；
- 没有模型生命周期；
- 有几个会直接踩坑的实现细节（gunicorn 4 worker、ffmpeg fps 滤镜、640×360、证据 JPEG）。

**最终建议：**

> 把该报告作为“P0/P1 性能整改清单”，按本文修正后执行；
> 把《INFERENCE_SCHEDULER_ANALYSIS_CN.md》作为“推理调度层设计”；
> 把《SYSTEM_DESIGN_ONE_PAGER_CN.md》作为“系统总纲”。

三者合并，才是从当前项目走向高并发、多硬件、可扩展的完整路线。
