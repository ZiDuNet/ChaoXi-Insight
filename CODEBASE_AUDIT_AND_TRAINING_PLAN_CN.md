# 现有代码审计与训练 / PaddleDetection 集成整改计划

> 版本：1.0  
> 日期：2026-11-21  
> 范围：当前 `视频AI` 仓库、`yuturuishi/rebucca`、`yuturuishi/ytstudio`、`yuturuishi/ytlabel`  
> 结论：**保留领域资产，重写运行时；训练做成独立服务；PaddleDetection 只进训练面，不进生产运行时。**

---

## 0. 结论先行

| 问题 | 结论 |
|---|---|
| 现有代码还能不能继续堆功能 | 不能。业务规则可用，运行时骨架必须换 |
| 最该保留什么 | 摄像头/区域/报警模型、7 类后处理规则、ZLM/GB28181 接入、快照证据、算法测试页 |
| 最该扔掉什么 | 每路一进程、单推理转发线程、JPEG 跨进程、单事件线程、全局 DB 锁、`runserver` 生产 |
| 能不能集成 PaddleDetection | 能，但作为**训练后端 + ONNX 导出**；官方 ONNX 导出对 PP-YOLOE/PP-PicoDet 是 `batch=1`、固定 shape，不适合直接做高并发主链路 |
| 能不能在后台加训练 | 能，但必须是独立 `trainer` 服务 + 独立环境/容器 + 任务表 + 产物仓库，不能塞进 Django 视图 |
| 现有训练资产能不能直接用 | 不能直接当后台用。`ytstudio` 是可复用训练脚本，`ytlabel` 是可复用标注工具，缺任务、数据集版本、指标、产物、部署 |
| 总目标 | 运行时整改与训练工作流并行，约 18~20 周达到“50 路稳定 + 模型可持续迭代” |

一句话：**现在的代码是“能跑的原型”，不是“能承载 50 路和模型闭环的平台”。**

---

## 1. 审计方法与事实

### 1.1 仓库关系

- 当前目录 `/home/ubt-yolo/桌面/视频AI.` 的最新提交是 `98b8e4b`，与 `https://github.com/yuturuishi/rebucca` 的 HEAD 一致。
- 当前工作区多出来的是设计文档、部署脚本、数据库和少量本地改动；运行时代码与 `rebucca` 同源。
- 当前仓库没有配置 `git remote`，后续整改要先确定唯一上游，避免“本地改一套、GitHub 又一套”。
- `ytstudio` 是训练脚本集合，不是服务；`ytlabel` 是独立 Flask 标注工具，不是当前系统的一个模块。

### 1.2 基线检查

| 检查 | 结果 |
|---|---|
| `python -m compileall app framework` | 通过，说明没有明显语法错误 |
| `python manage.py check --deploy` | 6 个安全告警：`DEBUG=True`、无 HSTS、无 HTTPS 跳转、Cookie 非 Secure、CSRF Cookie 非 Secure、允许 iframe |
| 单元测试 | `app/tests.py` 只有 3 行，等于没有测试 |
| 数据库迁移 | 没有 `app/migrations/`，靠 `app/utils/schema_upgrade.py` 手工加列 |
| 生产启动 | `deploy/ubuntu/run.sh:34` 仍是 `manage.py runserver` |

### 1.3 总体评价

这套代码不是“完全垃圾”，它有三类真资产：

1. **业务资产**：摄像头、区域、算法、报警、7 类后处理规则，这些是花时间踩出来的。
2. **接入资产**：ZLM、GB28181/SIP、ONVIF、RTSP、录像、快照、播放器。
3. **模型资产**：YOLO/D-FINE/ONNX/OpenVINO 多引擎适配、模型探测、算法测试页。

但它的**运行时结构是原型级**：所有摄像头挤进一个 Django 进程树，靠“每路一进程 + 一个转发线程 + 一把数据库锁”维持，继续加功能只会把问题放大。

---

## 2. 结构性问题（按严重度）

### 2.1 P0：直接决定 50 路上不去

| # | 问题 | 代码证据 | 后果 |
|---|---|---|---|
| 1 | 全系统只有一个推理转发线程 | `app/analysis/manager.py:251` 的 `_inference_forwarder_loop`；`app/analysis/inference_pool.py` 的 `detect_jpeg` 同步等待 | 即使配置 2 个 worker，同一时刻也只有 1 个请求在途；吞吐上限是 `1 / 单次推理延迟`，不是 `worker 数 / 延迟` |
| 2 | 每路摄像头一个进程、一个解码线程、一个 OpenCV 抓帧器 | `app/analysis/manager.py:450`、`:472`；`app/analysis/pipeline.py:84`；`app/analysis/process_worker.py:133` | 50 路就是 50 个 Python 进程 + 50 个解码器 + 150 个线程；内存、句柄、调度、故障面全部线性膨胀 |
| 3 | 多检测器串行，且每个模型一次 JPEG 跨进程往返 | `app/analysis/pipeline.py:327`；`app/analysis/remote_detector.py` 的 `cv2.imencode`；`app/analysis/inference_pool.py:59` 的 `cv2.imdecode` | 一路 3 个模型就是 3 次编码、3 次 IPC、3 次解码、3 次同步等待；CPU 和延迟都被放大 |
| 4 | 单事件桥线程 + 全局数据库锁 + SQLite | `app/analysis/event_bridge.py:37`；`app/utils/Database.py:3`；`app/models.py:4`；`framework/settings.py:100` | 所有报警写库串行；报警高峰时队列堆积；多进程/多节点无法扩展 |
| 5 | 每路全局报警节流，同帧多目标/多规则只报第一条 | `app/analysis/pipeline.py:397` 的 `_stream_alarm_last_ts` | 真实场景中“同一帧两个人同时闯入”“同一人同时触发两个规则”会被吞掉，报警召回不可控 |
| 6 | 运行时是 Web 进程内的单例 | `app/analysis/manager.py:89`；`app/apps.py:70` 只在 `RUN_MAIN` 启动 | API、分析、推理、写库耦合在一个进程树；多 worker 部署会重复启动；无法独立扩缩容 |
| 7 | 模型文件按“未被引用就删除”清理 | `app/views/SmallModelView.py:578` 的 `_cleanup_unused_model_files` | 上传新模型时可能删掉训练产物、待评估模型、其他版本模型；没有不可变产物仓库 |
| 8 | 没有迁移、没有测试、没有契约 | 无 `app/migrations/`；`app/utils/schema_upgrade.py`；`app/tests.py:1` | 每次加表/加列靠手工 SQL；升级不可回滚；回归靠人眼 |

### 2.2 P1：会在真实项目里变成事故

| # | 问题 | 代码证据 | 后果 |
|---|---|---|---|
| 9 | 生产配置仍是开发配置 | `framework/settings.py:27` 硬编码 `SECRET_KEY`；`:31` `DEBUG=True`；`:33` `ALLOWED_HOSTS=["*"]`；`:137` `X_FRAME_OPTIONS='ALLOWALL'` | 调试页暴露、iframe 点击劫持、密钥泄露 |
| 10 | 默认账号和静态 Safe key | `README.md:76` 默认 `admin/admin888`；`config.json` 的 `safe`；`app/middleware.py` 的 `OPEN_API_SAFE_HEADER_PREFIXES` | 未改密码就是公开后门；Safe 头是长期共享密钥，无法审计和轮换 |
| 11 | 线程里大量裸 `except` | `app/analysis/*.py`、`app/analysis/engines/*.py` 中大量 `except Exception:` | 推理失败、解码失败、写库失败被静默吞掉；线上只能看到“没报警” |
| 12 | 算法测试在 Web 进程内开线程跑视频 | `app/services/algorithm_test_service.py:740` 的 `start_test` | 测试任务和实时分析抢 CPU/GPU；Web 进程被大视频拖死；任务状态只在内存 |
| 13 | 配置语义混乱 | `config.json` 的 `analysisTargetFps=5`，但 `ZoneModel.detect_interval_sec/detect_frames` 又会算出 0.1~10 fps | 现场无法判断“这一路到底几帧”；容量规划没有唯一口径 |
| 14 | 模型表是扁平表 | `app/models.py` 的 `AlgorithmModel` 只有 `model_file/labels/input/conf` | 没有模型能力、版本、产物哈希、评估指标、部署状态；计划编译器无从下手 |
| 15 | 依赖强耦合、不可多架构 | `requirements-linux.txt` 同时钉 `onnxruntime-gpu 1.30`、CUDA 13 库、`torch`、`openvino 2024.6` | x86/ARM、NVIDIA/AMD/NPU 无法共用一套镜像；升级一个包就互相打架 |

### 2.3 性能账（量级估算，P0 用实测校准）

设：

- `N=50` 路；
- 每路 `g=3` 个模型组；
- 采样 `S=0.5 fps`；
- 单次前向 `L=15 ms`。

则物理前向需求：

```
F = 50 × 3 × 0.5 = 75 次/秒
GPU 占用 ≈ 75 × 15 ms = 1.125 GPU
```

这已经超过单卡 100% 负载，且还没算解码、预处理、后处理、跟踪、写库。  
如果把 `S` 提到 5 fps（当前配置的默认目标），`F=750 次/秒`，约 11 张卡的推理量。

而当前单转发线程的理论上限是：

```
1 / 0.015s ≈ 66 次/秒
```

**所以当前架构不是“50 路慢一点”，而是“50 路在数学上就排不进去”。** 再加 worker 也没用，因为请求根本不会并发进入推理池。

---

## 3. 可保留与必须替换

### 3.1 保留

| 资产 | 位置 | 处理 |
|---|---|---|
| 摄像头/区域/算法/报警模型 | `app/models.py` | 保留语义，重写为明确契约；加版本、软删除、审计 |
| 7 类后处理规则 | `app/analysis/biz_rules.py` | 抽成纯函数规则引擎，输入/输出可单测 |
| ZLM/GB28181/ONVIF | `app/utils/ZLMediaKitApi.py`、`GB28181SipServer.py`、`services/onvif_discovery.py` | 保留接入能力，外面包 `MediaNode` 接口 |
| 报警快照/证据 | `app/analysis/pipeline.py` 的快照逻辑 | 改成“证据服务”，原图 + 裁剪 + 标注 + 哈希 |
| 算法测试页 | `SmallModelView` + `algorithm_test_service.py` | 改造成评测服务，不再跑在 Web 线程 |
| 多引擎适配 | `app/analysis/engines/*` | 保留为 `RuntimeBackend` 插件，补 TensorRT/ROCm/OpenVINO |
| 多语言 UI | `templates/`、`language-*.json` | 保留，前端逐步 API 化 |

### 3.2 替换

| 现状 | 替换为 |
|---|---|
| 每路一进程 | 共享 `sampler` + 集中 `inference` + 按摄像头分片的 `rules` |
| 单转发线程 | 异步批处理调度器，按 `(backend, model, bucket)` 合批 |
| JPEG 跨进程 | 节点内共享内存/零拷贝；跨节点只传低帧率压缩证据 |
| 单事件线程 | 每节点 Outbox + 幂等消费；控制面事件库 |
| 全局 DB 锁 | 单写者 + WAL（单机）或 PostgreSQL（多机） |
| Django 单例 | `control` / `compute` / `train` 角色化进程 |
| 手工 schema | 正式迁移框架 + 版本化 |
| 模型文件目录 | 内容寻址的 `artifact store` + 不可变 `model_version` |

---

## 4. 训练侧现状盘点

### 4.1 `rebucca`

- 当前运行时代码，没有训练、数据集、任务、产物、评估相关表或接口。
- 只有“上传模型文件 → 手工填 labels/输入尺寸 → 直接给分析用”这一条路。
- 没有模型版本概念，也没有“训练产出 → 评估 → 灰度 → 回滚”的链路。

### 4.2 `ytstudio`

| 模块 | 实际内容 | 可复用度 | 问题 |
|---|---|---|---|
| `Train_DFINE` | 完整 D-FINE 训练/评测/导出源码，COCO 数据集，动态 batch ONNX，OpenVINO/TensorRT 导出，`train_all_100.py` 批量编排 | 高 | 脚本硬编码 Windows 路径、固定输出目录、无任务状态、无 API |
| `Train_yolo8/11/26` | 主要是 README + 预训练权重，依赖 `ultralytics` CLI | 中 | 没有训练编排；Ultralytics 是 AGPL-3.0，商用闭源需单独评估 |
| `onnx2rknn` | ONNX → RKNN 转换脚本 | 中 | 面向瑞芯微，和主服务无契约 |
| `Train_PaddleOCR_Plate` | 已迁移独立仓库 | 低 | 车牌 OCR 可单独接，不属于检测主链路 |
| `old/Train_rk_yolo*` | 早期瑞芯微魔改 | 低 | 官方已不建议使用 |

`ytstudio` 的本质是**一组可复现的训练配方**，不是训练后台。它缺的是：

- 数据集版本与清单；
- 训练任务表、队列、租约、取消、重试；
- 日志/指标采集与可视化；
- 产物哈希、模型版本、评估报告；
- 部署/灰度/回滚；
- 多租户、权限、审计。

### 4.3 `ytlabel`

- Flask + SocketIO 的标注工具，支持图片/视频、矩形/多边形、LabelMe 导入、YOLO 导出、AI 自动标注。
- 自动标注通过 OpenAI 兼容 API（LMStudio/vLLM/ollama/阿里云等）完成，和当前 `LLMModel` 的方向一致。
- 没有登录、权限、多租户、任务队列；存储是本地 `uploads/`。
- 适合作为**独立标注服务**先接进来，或者把它的标注 UI/导出逻辑移植到主前端。

### 4.4 训练资产缺口

| 能力 | 现在 | 目标 |
|---|---|---|
| 数据集 | 手工目录 + `data.yaml`/COCO | 不可变 `dataset_version` + manifest + 标签映射 |
| 样本来源 | 手工收集 | 报警事件、误报、难例、负样本自动回流 |
| 标注 | ytlabel 独立工具 | 标注服务 + 审核队列 + AI 预标注 |
| 训练 | 命令行脚本 | 任务化、可取消、可续训、可复现 |
| 评估 | 看日志/mAP | 统一评测：mAP、分品类召回、误报/小时、目标机延迟 |
| 产物 | 手工拷贝文件 | 内容寻址、不可变、可追溯 |
| 部署 | 上传模型文件 | 模型版本 → 计划重编 → 灰度 → 回滚 |

---

## 5. PaddleDetection 集成评估

### 5.1 它能带来什么

PaddleDetection 是 Apache-2.0，模型族比较完整：

- **PP-YOLOE / PP-YOLOE+**：精度/速度平衡，适合 x86 GPU/CPU；
- **PP-PicoDet**：轻量，适合边缘/CPU；
- **RT-DETR**：端到端，适合高精度场景；
- **PP-HGNetV2**：骨干网络，D-FINE 本身也参考了它；
- **PaddleOCR**：车牌/文字识别，和检测是互补能力。

对你们的价值主要是：

1. 多一个**Apache-2.0 的商用友好模型池**，降低 Ultralytics AGPL 风险；
2. PP-PicoDet 在 CPU/低功耗设备上有优势；
3. PP-YOLOE+ 可以作为 D-FINE 之外的精度/速度对照；
4. PaddleOCR 可以独立接车牌、仪表、文字类检测项。

### 5.2 必须知道的硬限制

PaddleDetection 官方 `deploy/EXPORT_ONNX_MODEL.md`（release/2.9）明确写着：

| 模型 | ONNX 限制 |
|---|---|
| PP-YOLOE / PP-PicoDet / YOLOv3 / PP-YOLO 系列 | **仅支持 batch=1；导出需固定 shape；opset 11** |
| Faster/Mask R-CNN 系列 | 仅支持 batch=1；需要 `export_onnx=True`；opset 16 |

这意味着：

- **不能假设 PaddleDetection 导出的 ONNX 能直接进我们的动态批处理**；
- 50 路高并发主链路如果每路 batch=1，GPU 利用率会很低；
- 想要 batch>1，只能走 Paddle Inference/TensorRT 的 Paddle 运行时，或者自己改导出，二者都会破坏“硬件无关”；
- PP-YOLOE/PP-PicoDet 的 ONNX 输出布局、预处理（mean/std、letterbox）、NMS 位置和 YOLO/D-FINE 不同，必须新增 decoder 和 `preprocess/postprocess` 元数据。

### 5.3 环境冲突

| 组件 | 当前运行时 | PaddleDetection 2.9 | D-FINE 训练 |
|---|---|---|---|
| NumPy | 1.26.4 | `<2.0` | 2.5.3（ytstudio 实测） |
| OpenCV | 4.10 | `<=4.6.0` | 4.x/5.x 视模块 |
| 深度学习框架 | ONNX Runtime / OpenVINO / Torch | PaddlePaddle GPU | PyTorch + CUDA |
| CUDA/cuDNN | CUDA 13 库 | Paddle 对应 CUDA/cuDNN 版本 | CUDA 12.x |
| 典型安装方式 | 一个 venv | 独立 conda/venv/容器 | 独立 venv/容器 |

结论：**PaddleDetection 绝不能和当前运行时装进同一个环境。** 三个训练/推理栈要各自隔离。

### 5.4 推荐集成方式

**推荐：PaddleDetection 只做训练后端，产物统一导出 ONNX，运行时仍走现有 ONNX 引擎。**

```text
PaddleDetection 容器
  → 训练 PP-YOLOE+/PP-PicoDet
  → tools/export_model.py（固定 shape）
  → paddle2onnx（opset 11）
  → model.onnx + labels.json + preprocess.json + postprocess.json + metrics.json
  → Artifact Store
  → RuntimeBackend(ONNX Runtime)
```

运行时要新增：

- `algorithm_type`: `ppyoloe` / `picodet` / `rtdetr`；
- `PaddleDetPostprocess`：解析输出、NMS/阈值、坐标反变换；
- `preprocess.json`：输入尺寸、mean/std、letterbox 方式；
- `postprocess.json`：输出名、类别数、是否含 NMS、conf/iou；
- 评估基准：与 Paddle 原生输出做一致性对比，mAP 差异设阈值。

**使用边界：**

| 场景 | 是否推荐 PaddleDet |
|---|---|
| x86 + CPU / 低功耗边缘 | 推荐 PP-PicoDet |
| x86 + NVIDIA，低帧率、batch=1 | 可用 PP-YOLOE+ |
| 高并发 GPU 主链路（需要 batch 8~16） | 不推荐，优先 D-FINE/YOLO 动态 batch |
| ARM + NPU（RKNN/昇腾等） | 先验证导出链，不能假设 |
| AI Max+395 / ROCm | Paddle 支持弱，优先 ONNX Runtime/其他后端 |
| 车牌/OCR | 推荐 PaddleOCR，独立技能，不混进检测主链路 |

### 5.5 许可

- PaddleDetection：Apache-2.0，商用友好；
- PaddlePaddle：Apache-2.0；
- 预训练权重：以模型 zoo 标注为准，落地前做一次清单核对；
- Ultralytics：AGPL-3.0，闭源分发/SaaS 前必须做许可评估或购买企业许可；
- D-FINE：Apache-2.0，当前最适合作为默认商用检测框架。

### 5.6 工作量

| 任务 | 工期 | 产出 |
|---|---:|---|
| Paddle 环境 + 单模型 spike | 3~5 天 | 训练 1 个 epoch、导出 ONNX、ORT 推理、延迟数据 |
| PaddleDet 训练适配器 | 1.5~2 周 | 配置生成、训练、导出、日志解析 |
| PP-YOLOE+/PP-PicoDet decoder | 1 周 | 精度对齐、单测、可视化 |
| 3 个模型族 + 评测 + UI | 4~6 周 | 可选模型池、评估报告、上线开关 |

---

## 6. 目标架构：训练面独立

### 6.1 三面一库

```mermaid
flowchart LR
    subgraph RT[实时面]
        MEDIA[媒体/采样]
        INFER[推理/跟踪]
        RULES[规则/L3]
        EVENTS[报警/Outbox]
    end

    subgraph TR[训练面]
        API[Trainer API]
        JOBS[任务队列/租约]
        WORKER[Trainer Worker<br/>D-FINE/YOLO/Paddle]
        ANNO[标注服务<br/>ytlabel 适配]
        EVAL[评测服务]
    end

    subgraph MO[模型运营]
        ART[Artifact Store]
        REG[Model Registry]
        DEP[部署/灰度]
        PLAN[计划编译器]
    end

    EVENTS -->|样本/误报/难例| ANNO
    ANNO --> JOBS
    API --> JOBS --> WORKER
    WORKER --> ART --> EVAL
    EVAL --> REG --> DEP --> PLAN --> INFER
    PLAN --> RULES
```

### 6.2 组件

| 组件 | 职责 | 形态 |
|---|---|---|
| `trainer-api` | 数据集、任务、日志、产物、评估、部署 API | 独立 FastAPI 服务 |
| `trainer-worker` | 领取任务、起子进程、采集日志、上传产物 | 每 GPU 一个，可多机 |
| `trainer-env-*` | D-FINE / YOLO / PaddleDet 独立镜像 | 每个框架独立 |
| `annotator` | 标注、审核、AI 预标注、导出 | ytlabel 适配或独立服务 |
| `dataset-service` | 数据集/版本/manifest/切分/去重 | 训练面模块 |
| `artifact-store` | 内容寻址文件仓库 | 本地 NVMe / S3 / MinIO |
| `evaluator` | mAP、分品类召回、误报/小时、目标机延迟 | 独立任务 |
| `model-registry` | 模型版本、能力、评估、状态 | 控制面模块 |
| `deployer` | 绑定摄像头/计划、灰度、回滚 | 控制面模块 |

### 6.3 为什么必须独立

1. **依赖隔离**：Paddle/PyTorch/OpenVINO 的 NumPy、OpenCV、CUDA 版本互相冲突。
2. **故障隔离**：训练 OOM/崩溃不能拖死实时分析和 Web。
3. **GPU 调度**：训练和推理争 GPU，必须显式排队/分时/分机。
4. **安全**：训练任务执行任意代码，不能和对外 API 同进程。
5. **多机**：训练可以在 x86 + NVIDIA 工作站，推理在 GB10/AI Max+395；界面仍是一套。

### 6.4 训练不必和推理同机

这是很重要的决策：

- GB10 是 ARM，很多训练框架的 wheel/容器支持不如 x86；
- PaddleDetection、PyTorch 新版本在 ARM 上经常要自己编译；
- 训练机可以是 x86 + RTX 4090/5090/A100，甚至云端；
- 训练产物（ONNX/OpenVINO/TensorRT engine）同步到推理节点；
- 如果客户要求离线，训练机也可以是一台本地 x86 GPU 工作站。

**不要为了“一体机”把训练硬塞进推理节点。**

### 6.5 任务模型

```text
training_job
  id, name, framework, recipe_json, dataset_version_id,
  params_json, priority, requested_by, idempotency_key,
  status, lease_owner, lease_until, attempt,
  created_at, started_at, finished_at, error
```

状态机：

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> leased: worker claim
    leased --> running: subprocess start
    running --> uploading: train done
    uploading --> evaluating: artifacts saved
    evaluating --> succeeded: gate pass
    evaluating --> failed: gate fail
    running --> failed: crash/timeout
    leased --> queued: lease expired
    running --> canceled: user cancel
    failed --> queued: retry
```

规则：

- 一个任务同一时刻只有一个 lease；
- 心跳 10s，租约 60s，过期可重领；
- 重试有上限（默认 2 次），且必须幂等；
- 取消先发 `SIGTERM`，超时再 `SIGKILL`；
- 日志按行追加到 `training_log` 和 JSONL 文件；
- 指标按 `epoch/step` 写入 `training_metric`，前端用 SSE 拉。

### 6.6 数据模型

| 表 | 关键字段 |
|---|---|
| `dataset` | id, name, scene, owner, created_at |
| `dataset_version` | id, dataset_id, version, manifest_hash, split_json, label_map_json, sample_count, created_at |
| `dataset_item` | id, dataset_version_id, sample_id, split, annotation_id, sha256 |
| `sample` | id, camera_id, event_id, frame_uri, crop_uri, captured_at, source_domain |
| `annotation` | id, sample_id, label, geometry_json, source, confidence, status |
| `annotation_review` | id, annotation_id, reviewer, decision, reason, reviewed_at |
| `training_job` | 见上 |
| `training_run` | id, job_id, attempt, command, env_json, git_commit, started_at, finished_at |
| `training_log` | id, run_id, seq, line, ts |
| `training_metric` | id, run_id, epoch, step, name, value |
| `model_artifact` | id, run_id, kind, sha256, size, uri, metadata_json |
| `model_version` | id, model_id, version, artifact_id, capability_json, state |
| `model_eval` | id, model_version_id, dataset_version_id, metrics_json, latency_json, passed |
| `deployment` | id, model_version_id, target_type, target_id, state, canary_pct, created_at |

### 6.7 API（`/api/v1`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/datasets` | 创建数据集 |
| `POST` | `/datasets/{id}/versions` | 固化一个不可变版本 |
| `GET` | `/datasets/{id}/versions/{vid}` | 查看 manifest |
| `POST` | `/annotations/import` | 导入 ytlabel/LabelMe/COCO |
| `POST` | `/annotations/export` | 导出 YOLO/COCO |
| `POST` | `/training/jobs` | 创建训练任务 |
| `GET` | `/training/jobs/{id}` | 状态/进度/指标 |
| `POST` | `/training/jobs/{id}/cancel` | 取消 |
| `GET` | `/training/jobs/{id}/logs` | SSE 日志 |
| `GET` | `/models` | 模型列表 |
| `GET` | `/models/{id}/versions` | 版本/评估 |
| `POST` | `/models/{id}/versions/{vid}/promote` | 候选 → 灰度/生产 |
| `POST` | `/deployments` | 绑定摄像头/分组 |
| `POST` | `/deployments/{id}/rollback` | 回滚 |

### 6.8 隔离与调度

- 每个框架一个镜像：`trainer-dfine`、`trainer-yolo`、`trainer-paddledet`；
- 每个任务一个子进程，工作目录 `/runs/{job_id}/{attempt}/`；
- `CUDA_VISIBLE_DEVICES` 由调度器分配，默认一卡一任务；
- 训练节点与推理节点分离时，通过 artifact store 同步产物；
- 同一台机器上训练和推理共存时，训练任务默认低优先级、夜间窗口、可被推理抢占；
- 不在 worker 里 import Django ORM；worker 只读写任务表/对象存储/文件。

### 6.9 安全

- 训练 API 需要独立 token/RBAC，不复用 Web session；
- 数据集和产物用签名 URL，不暴露本地路径；
- 训练命令白名单，禁止任意 shell；
- 任务镜像固定 digest，禁止 `latest`；
- 审计：谁创建、谁取消、谁发布、谁回滚。

---

## 7. 训练闭环

### 7.1 数据飞轮

```text
报警/误报/难例
  → 样本采集（原图 + 裁剪 + 上下文）
  → AI 预标注（VLM/grounding/多模型交叉）
  → 人工审核（高置信直通、争议复核、低置信重标）
  → 数据集版本（不可变 manifest）
  → 训练（D-FINE/YOLO/PaddleDet）
  → 评估（mAP + 分品类召回 + 误报/小时 + 延迟）
  → 灰度（5% 摄像头）
  → 生产 / 回滚
```

### 7.2 数据集规则

- 版本不可变：一旦用于训练，不能再改样本；改了就升新版本。
- 切分按**摄像头 + 日期**，不能随机按图片切，否则同场景泄漏，指标虚高。
- 去重：感知哈希 + 相邻帧去重，避免同一事件刷屏。
- 负样本：必须包含“容易误报但没有目标”的背景片段。
- 标签映射：每个数据集版本固定 `label_map`，训练/推理/评估共用。
- 统计：样本数、类别分布、摄像头分布、时间分布、分辨率分布。

### 7.3 自动标注

复用 `ytlabel` 的 `AiUtils`：

- 输入：原图/裁剪 + 检测项目提示词 + 类别列表；
- 输出：bbox/多边形 + 置信度；
- 路由：
  - 高置信 + 多模型一致 → 直接进候选；
  - 单模型/低置信 → 人工审核；
  - 冲突 → 争议队列；
- 人工审核结果必须回流，作为下一轮训练的高价值样本；
- 自动标注不能直接进训练集，必须经过审核或抽样验收。

### 7.4 评估门禁

| 指标 | 说明 | 建议门槛 |
|---|---|---|
| `mAP50-95` | 整体精度 | 不低于当前生产版本 |
| 分品类召回 | 每个检测项单独看 | 关键项 ≥ 0.90，其他 ≥ 0.80 |
| 误报/小时 | 负样本/背景集 | 不高于当前生产版本 |
| P95 延迟 | 目标硬件 + 目标 batch | 满足实时预算 |
| 模型大小 | ONNX/engine | 不超过节点内存预算 |
| 一致性 | Paddle/Torch vs ONNX | 输出差异在阈值内 |

**门禁不通过，不允许发布。** 发布必须记录评估报告和产物哈希。

### 7.5 灰度与回滚

- `model_version` 状态：`candidate` → `canary` → `production` → `retired`；
- 先绑 5% 摄像头，观察 24~72 小时；
- 对比报警量、误报率、延迟、GPU 占用；
- 异常自动回滚到上一个 `production`；
- 回滚只改绑定关系，不重新训练、不重新导出。

---

## 8. 整改路线图

### 8.1 两条工作流并行

| 工作流 | 内容 | 周期 |
|---|---|---:|
| A. 运行时重构 | 媒体/采样/推理/规则/事件/多节点 | 18~19 周（见 `SYSTEM_DESIGN_ONE_PAGER_CN.md`） |
| B. 训练与模型运营 | 数据集/标注/任务/产物/评估/发布 | 17 周 |

两条流在“模型注册表 + 计划编译器”处汇合：训练流产出 `model_version`，运行时流消费它。

### 8.2 训练工作流阶段

| 阶段 | 工期 | 目标 | 验收 |
|---|---:|---|---|
| T0 | 2 周 | 冻结契约；Paddle/D-FINE 基线 spike；训练环境镜像 | 8 份 Schema；两个框架各跑通 1 个最小任务 |
| T1 | 3 周 | `trainer-api` + `trainer-worker` + 任务租约 + 日志 | 任务可创建/领取/取消/重试；日志可流式查看 |
| T2 | 3 周 | 数据集版本 + ytlabel 适配 + COCO/YOLO 转换 | 从标注到数据集版本一条命令；切分/去重/统计可查 |
| T3 | 3 周 | D-FINE/YOLO 训练适配 + 产物仓库 + 评测 | 训练产出 ONNX + 指标 + 评估报告；可复现 |
| T4 | 3 周 | PaddleDetection 适配 + PP-PicoDet/PP-YOLOE+ + decoder | ONNX 导出、ORT 推理、mAP 对齐、延迟报告 |
| T5 | 3 周 | 模型注册 + 灰度/回滚 + 自动标注闭环 | 5% 灰度、异常回滚、误报样本回流 |

### 8.3 运行时整改阶段（对齐主设计）

| 阶段 | 工期 | 目标 | 与训练流的接口 |
|---|---:|---|---|
| P0 | 2 周 | 契约、测试床、现状基线 | 共用 `DetectionItem/ModelCapability/InferencePlan/HardwareProfile` |
| P1 | 4 周 | 单节点媒体/采样/推理/规则；10 路 | 消费手工注册的 `model_version` |
| P2 | 4 周 | 计划编译器 + 报警/复核；25 路 | 计划编译器读 `ModelCapability` |
| P3 | 5 周 | 多节点 + 50 路 + 录像 | 模型按节点分发、灰度 |
| P4 | 4 周 | 学习闭环 + VLM + 多硬件回归 | 训练流正式接管模型迭代 |

整体建议：**T0~T3 与 P0~P2 并行；T4~T5 与 P3~P4 汇合。** 不要等运行时全部重构完再做训练，否则模型迭代会拖住整个项目。

---

## 9. 验收目标

### 9.1 运行时

- 50 路、每路 5 个检测项、`g≤4`、`S=0.5 fps`，24 小时稳定；
- 帧到报警 P95 < 3 秒；
- 报警不丢、不重；同帧多目标不再被全局节流吞掉；
- 单节点 GPU/CPU/内存/队列年龄有面板；
- 节点故障后摄像头自动重分配；
- 换硬件只换 `HardwareProfile/benchmarks`，不改业务代码。

### 9.2 训练

- 从 `dataset_version` 到 `model_version` 全流程可一键/一 API 完成；
- 同一任务可复现：固定镜像 digest、命令、seed、数据哈希、代码 commit；
- 训练日志/指标/产物/评估报告可追溯；
- 任务可取消、可续训、失败可重试；
- 训练不阻塞实时分析，不污染运行时依赖。

### 9.3 模型运营

- 每个上线模型都有评估报告和产物哈希；
- 支持 5% 灰度、指标对比、5 分钟内回滚；
- 误报/驳回样本能自动进入下一轮数据集候选；
- 模型版本与摄像头/计划的绑定关系可查、可审计。

### 9.4 代码质量

- 生产环境 `DEBUG=False`，密钥从环境/密钥管理注入；
- 有正式迁移，升级/回滚可重复；
- 关键路径有单测/集成测试：规则、计划编译、事件幂等、任务租约；
- 没有全局 DB 锁、没有每路一进程、没有 Web 线程跑训练；
- 关键接口有 OpenAPI 契约。

---

## 10. 不做什么

| 不做 | 原因 |
|---|---|
| 把 Paddle/PyTorch 训练依赖装进运行时镜像 | 版本冲突、镜像巨大、攻击面大 |
| 在 Django 视图/线程里跑训练 | Web 进程会被拖死，无法调度 GPU |
| 一上来就上 Kubeflow/MLflow/K8s | 当前规模不需要，先把任务/产物/评估做对 |
| 同时迁移所有模型到 Paddle | 收益不明确，先 PP-PicoDet/PP-YOLOE+ 单点验证 |
| 假设 Paddle ONNX 支持动态 batch | 官方文档明确 batch=1、固定 shape |
| 继续用 SQLite 做多节点控制库 | 写锁和跨节点一致性都不成立 |
| 为了兼容旧 `/open/*` 拖住新架构 | 需要就做薄适配器，不需要就删 |
| 没有许可评估就商用 Ultralytics | AGPL-3.0 对闭源分发/SaaS 有实际义务 |
| 用“模型文件目录”当模型仓库 | 无法版本化、无法回滚、容易被清理逻辑误删 |

---

## 11. 未来两周的 12 个任务

| # | 任务 | 产出 | 负责面 |
|---|---|---|---|
| 1 | 冻结 8 份 Schema | `DetectionItem`、`ModelCapability`、`InferencePlan`、`HardwareProfile`、`DatasetVersion`、`TrainingJob`、`ModelArtifact`、`ModelVersion` | 架构 |
| 2 | 建训练环境镜像 | `trainer-dfine`、`trainer-paddledet` 两个可运行镜像 | 训练 |
| 3 | Paddle spike | PP-PicoDet 或 PP-YOLOE+ 训练 1 epoch、导出 ONNX、ORT 推理、延迟数据 | 训练 |
| 4 | D-FINE 基线 | 用现有数据集跑通训练→导出→ORT 推理→mAP | 训练 |
| 5 | `trainer-api` 骨架 | 任务 CRUD、状态查询、SSE 日志 | 训练 |
| 6 | `trainer-worker` 骨架 | 租约领取、子进程、日志采集、心跳 | 训练 |
| 7 | 数据集 manifest | YOLO/COCO 导入、版本哈希、切分、统计 | 数据 |
| 8 | ytlabel 适配 | 标注导入/导出 API，或独立服务部署 | 数据 |
| 9 | 评测服务 | pycocotools mAP + 分品类 + 延迟 | 训练 |
| 10 | 产物仓库 | 内容寻址、sha256、不可变、下载鉴权 | 平台 |
| 11 | 安全止血 | `DEBUG=False`、密钥外置、默认密码强制修改、Safe 头轮换 | 平台 |
| 12 | 10 路测试床 | 合成 RTSP + 断流/抖动/丢包 + 基线报告 | 运行时 |

---

## 12. 最终判断

1. **现有代码的价值在业务，不在运行时。** 保留规则、接入、证据、测试页；替换调度、推理、事件、存储。
2. **PaddleDetection 是模型池，不是架构。** 它适合做训练后端和 ONNX 产物来源，不适合直接绑死生产运行时。
3. **训练必须是独立服务。** `ytstudio` 提供配方，`ytlabel` 提供标注，缺少的是任务、数据集版本、产物、评估、发布这五件事。
4. **训练不必和推理同机。** x86 + NVIDIA 训练，GB10/AI Max+395/ARM 推理，是更现实的组合。
5. **先做“可复现的一条链”，再做“多模型池”。** 一条 D-FINE 链跑通，比同时接五个框架更有价值。

做到这五点，50 路只是第一个容量点；模型迭代也不再靠“手工拷文件、重启服务、看日志猜”。

