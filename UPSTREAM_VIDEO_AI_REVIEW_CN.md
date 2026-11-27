# 四套视频 AI 项目源码对标

日期：2026-11-21。复拉四个公开仓库，以 Git 提交固定源码证据。此次仅静态审阅，不运行上游安装脚本、模型或服务，不把 README、商用截图或 Docker 服务数量当成并发实测结果。

| 项目 | 本次提交 | 主要参考价值 |
|---|---|---|
| [思通 AI 视频卫士 / stonedtaiv](https://gitee.com/stonedtx/stonedtaiv) | `94d5275a52579142f15ce9ece12154bfb1be7d8f` | 接入向导、任务配置、算法试用、先出告警再补视频 |
| [Frigate](https://github.com/blakeblackshear/frigate) | `ce5b26dc11e5d539971eafdf2921de413e6c16b2`（dev） | 模型队列、共享内存、主子码流与录像证据 |
| [SentryShot](https://github.com/SentryShot/sentryshot) | `11d46073e7ae283b129fed07facc05fb1a94b307`（v0.3.11） | 有界检测通道、按媒体时间限频、录像与分析分离 |
| [DeepCamera](https://github.com/SharpAI/DeepCamera) | `933dcc7c90226cd1f92dc6ea7cee3b3c94790ad0` | 算法能力清单、统一协议、设备探测和优化产物 |

**结论：保留潮汐明鉴的 ZLMediaKit、国标接入和布控业务；参考思通的产品流程，不迁移它的实时推理实现。** 性能改造主要借 Frigate 和 SentryShot；模型接入借 DeepCamera。既有 `FRIGATE_DEEPCAMERA_BENCHMARK_CN.md` 的扩展设想不代表现在的代码或单机必须部署的组件，以本次证据和 `REALTIME_MODERNIZATION_CN.md` 为准。

## 1. 思通：公开源码实际怎么走

```text
设备配置 → Spring Boot 登记摄像头 → ZLMediaKit 建代理并探测码流
创建检测任务 → Java 调 Flask /start_stream → 每任务起一个推理线程
任务读取 ZLM 流 → 在任务内加载 YOLO → 逐模型检测 → 入侵/离岗等判断
证据落盘/编码、上传 MinIO → RabbitMQ 事件 → Java 消费 → Elasticsearch 告警
```

### 1.1 接入：可学的是探测和反馈，不是换掉现有媒体层

- [`CameralistController.java:135`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/src/main/java/com/yys/controller/camera/CameralistController.java#L135) 先登记摄像头、创建并关联 ZLM 代理，再轮询视频属性，保存分辨率、FPS、宽高比和播放地址。创建流程包含失败清理分支；不把写入一行设备表误作可播放。
- [`video_processor.py:50`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/video_processor.py#L50) 的框选分支先检查 ZLM 流，没流时尝试建代理；未提供地址或出现异常才回退源地址，代理创建返回失败则仍试 ZLM。普通检测的 `StreamProcessor` 也有断流重建逻辑。
- **我们要做**：每个实际码流仅一个回源代理，由媒体管理层统一恢复，不能让多个分析任务同时重建同一路。后台分别显示「已保存 / 媒体就绪 / 首帧已到 / 分析就绪」。新增时探测编码、宽高和 FPS、预览画面，再选择录像主流和分析子流。分开显示**源分辨率、分析帧尺寸/频率、模型输入尺寸**；能配置分析参数不等于能更改摄像机本身的编码输出。
- **先修本项目的已知启动顺序问题**：`app/views/InnerlView.py:314` 的自动恢复会在 ZLM 就绪前尝试，之前实机出现三路代理初始化失败。把恢复放到媒体健康检查通过之后，有限退避重试，并逐路记录恢复结果。

### 1.2 推理：控制接口独立，但不是共享推理调度

- [`CreatedetectiontaskController.java:88`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/src/main/java/com/yys/controller/task/CreatedetectiontaskController.java#L88) 把摄像头、类别、区域、模式和抽帧间隔交给 Python；返回随机线程名便标为已启动，没有等模型加载或首帧验证。Java 的 HTTP 调用是控制通路，视频帧不经 Java。
- [`routes.py:48`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/HTTP_api/routes.py#L48) 与 [`thread_manager.py:38`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/HTTP_api/thread_manager.py#L38) 表明：普通检测和框选检测各起任务线程，并非把所有摄像头交给统一的模型池。普通路径再起取流线程，帧队列配置为 100，满时去掉最旧，但是取帧仍按 FIFO，不是每次直接跳到最新帧。仅原始 BGR 像素，100 张 1080p 帧就约 593 MiB，未计图像复制及模型；这是队列满时的计算示例，不是实测常驻占用。
- [`video_processor.py:89`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/video_processor.py#L89) 与 [`model_loader.py:36`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/util/model_loader.py#L36)：每个实时任务各自加载模型。先将标签分到标准 YOLO 和特定 YOLO-World 类别组，同组一次预测处理多个类别，不是「点选五个项目就加载五个模型」。设备是 `torch.cuda.is_available()` 决定 CUDA 或 CPU；在这两条实时路径未见跨任务会话共享、显存准入、按设备排队或跨流合批。普通路径逐模型逐帧预测；框选路径先读帧，再按计数取样并对检测结果判断框内外，不是裁剪 ROI 后减少模型输入。
- **我们要做**：保留「选择检测项」的产品入口，但编译成 `摄像头 + 规则 + 频率 → 唯一模型执行任务`。任务标识不等于线程名。模型启动状态和实际执行设备独立展示。离岗、静止异常用实际有效观测时间，不能把帧计数、断流或推理失败当作持续缺席。

### 1.3 报警：先图后视频值得借鉴，拷贝它的编码路径反而拖慢推理

- [`video_processor.py:641`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/video_processor.py#L641) 的框选路径生成 UUID：首图上传 MinIO 后发送图片告警；录完再带同一 `alertId` 发送视频。普通路径则是在录完后把图和视频一次发出。Java 的 [`pythonmsgConsumer.java:78`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/src/main/java/com/yys/consumer/pythonmsgConsumer.java#L78) 用 Redis 将消息里的 `alertId` 映射到 ES 文档 ID，找到原告警再补视频；找不到缓存或原记录则返回。这个补片流程依赖先图后视频，不是持久化幂等协议。
- 普通路径在分析线程累积原始帧直到结束，再落 PNG、用 FFmpeg 编码、上传；框选路径同样在分析线程写 PNG、编码和上传。[消息发布](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/python/rabbitmq/rabbitmq_utils.py#L48) 每条新建阻塞连接，即使设置持久消息也没有看到应用侧发布确认和失败重放。RabbitMQ 分离了 Java 入库，但没有隔离 Python 的证据 IO，更没有加速推理。
- **我们要做**：规则命中后快速登记稳定 `event_id`，然后各自异步补 `snapshot`、`clip`、`review`；事件与证据状态分离，按事件与证据类型幂等更新，重放和乱序都能处理。视频从已有的编码分段引用或合成，缓存原本的视频时间范围，不逐帧 PNG 再转码。先在单机验证本地持久队列、断电恢复和磁盘满处理，只有跨节点或实测存在瓶颈时才引入外部消息/对象存储。

### 1.4 产品优先借鉴项

- **设备接入向导**：探测 → 预览 → 选择用途 → 保存并验证，而不是让用户填好 URL 就猜有没有画面。
- **任务卡片和算法试用**：按场景搜算法，展示适用类别、最低画质、验证样例和实测耗时，支持用自己的图/短片试跑。其 [`ModelPlan`](https://gitee.com/stonedtx/stonedtaiv/blob/94d5275a52579142f15ce9ece12154bfb1be7d8f/src/main/java/com/yys/entity/model/ModelPlan.java#L12) 是算法目录/场景资料，不是运行时调度计划。
- **报警详情**：先看到何时、哪路、哪条规则告警和截图状态，再补视频和复核结论。README 把完整训练、自动标注和模型发布列为商用功能；公开仓库虽有训练辅助 Python 文件和框选实现，不能据此认定存在可直接复用的完整后台闭环。训练先不排入当前迭代。

## 2. 另外三个项目：分别提取一个有证据的机制

| 项目 | 源码证据 | 我们怎么用 / 不照搬什么 |
|---|---|---|
| Frigate | [`app.py:394`](https://github.com/blakeblackshear/frigate/blob/ce5b26dc11e5d539971eafdf2921de413e6c16b2/frigate/app.py#L394) 按 `model.scene` 分队列并配置运行设备；[`object_detection/base.py:439`](https://github.com/blakeblackshear/frigate/blob/ce5b26dc11e5d539971eafdf2921de413e6c16b2/frigate/object_detection/base.py#L439) 将张量放共享内存，提交连接标识；[`review/maintainer.py`](https://github.com/blakeblackshear/frigate/blob/ce5b26dc11e5d539971eafdf2921de413e6c16b2/frigate/review/maintainer.py) 维护独立的复核片段。 | 参考共享内存、有模型亲和性的执行和录像分层。该版默认通过场景解析每路一个检测模型，不能代替本项目的一路多模型/多频率；运动区域裁剪也不是必然加速，多个 ROI 可能增多前向次数，不可统一用于离岗和静止目标。 |
| SentryShot | [`source.rs:354`](https://github.com/SentryShot/sentryshot/blob/11d46073e7ae283b129fed07facc05fb1a94b307/src/monitor/source.rs#L354) 为编码流建有界广播；[`object_detection.rs:322`](https://github.com/SentryShot/sentryshot/blob/11d46073e7ae283b129fed07facc05fb1a94b307/plugins/object_detection/object_detection.rs#L322) 按媒体时间限频；[`tflite.rs:53`](https://github.com/SentryShot/sentryshot/blob/11d46073e7ae283b129fed07facc05fb1a94b307/plugins/object_detection_tflite/tflite.rs#L53) 每个命名检测器使用容量为 1 的通道和有界实例数，入队与回复都有独立超时。 | 参考录像订阅编码流、分析消费解码帧，以及严格的队列上限和必要的分阶段指标。该版解码订阅仍会各建解码器，且限频在解码出帧后，不代表「每路只解码一次」或「降采样等于减少解码」；不要为此换 Rust、自研录像库或照搬 TFLite 体系。 |
| DeepCamera | [`skill-development.md`](https://github.com/SharpAI/DeepCamera/blob/933dcc7c90226cd1f92dc6ea7cee3b3c94790ad0/docs/skill-development.md) 描述能力、参数与部署清单；[`detection-protocol.md`](https://github.com/SharpAI/DeepCamera/blob/933dcc7c90226cd1f92dc6ea7cee3b3c94790ad0/docs/detection-protocol.md) 通过帧 ID 和 `ready`/`error` 约定技能交互；[`env_config.py:777`](https://github.com/SharpAI/DeepCamera/blob/933dcc7c90226cd1f92dc6ea7cee3b3c94790ad0/skills/lib/env_config.py#L777) 优先尝试缓存的优化模型。 | 沿用本项目模型管理，加版本、输入规格、输出类别、可用设备、批能力、构建产物和就绪检查。单机实时帧不搬到 JSONL/JPEG 文件通道；该协议和技能可核验，不以配套 Aegis 的产品描述推断公开仓库实现了中心调度。 |

许可证：思通仓库声明 GPLv3，SentryShot 声明 GPLv2 或以后版本，Frigate 与 DeepCamera 顶层许可证为 MIT；模型权重和捆绑依赖另外核查。本方案借鉴机制，自行实现，不拷贝上游代码到项目。

## 3. 对我们项目的落地顺序

1. **先恢复真实测试链路**：修 ZLM 就绪后恢复代理，建立可重复的真实码流回放；增加分阶段时间和设备实际生效状态。记 `受监控周期 / 成功观测 / 跳过 / 超时 / 无帧`，不要只看 GPU 利用率或 FPS。把 JPEG/IPC 与排队、预处理、前向、规则和截图的开销拆开。现有 50 路模拟是复测工具，不是生产容量证明。
2. **推理从帧组改为模型任务**：摄像头继续提交到期检测计划；调度层按模型版本、输入/精度兼容性和实际执行设备派发，设备队列有界，过期未执行的工作被清理，按路配额避免饿死。一张帧由多个模型任务共享引用，合并时保证 `stream_id + frame_id + model_version` 一致。权重在哪个设备、驻留几份、能跑几个并行实例由显存/吞吐预算决定；**按模型排队不等于每模型一个进程，也不等于同卡开更多进程必然更快**。先保持两 worker、相同模型与并发预算做 A/B，再测试驻留方案和合批，不能把它们的收益混算。
3. **数据面减少复制**：用有界共享内存帧池替换 JPEG IPC，包含槽位代数、引用释放、超时回收和显式过载计数。先按现有传输分辨率比较传输成本；再独立测试主/子码流、硬件解码、模型输入尺寸及小目标召回。共享内存省的是进程间编码/拷贝，不代表 GPU 零拷贝。GB10、AMD、ARM 分别验证解码和推理后端，不从型号或成功导入依赖猜兼容性。
4. **告警先到、证据异步补齐**：截图、媒体证据、可选大模型复核各自有队列和时限；保持规则级事件独立，界面可按时间聚合。单机先保留 SQLite，抢锁、丢告警和持久积压要实测，未来多机再做媒体/分析共址、节点租约与中心事件库。这不是先切 Java、Rust、RabbitMQ 或 Elasticsearch 的理由。

放行条件：相同回放、相同模型和规则频率，逐路比较有效观测覆盖率、事件漏报/误报、各阶段 P95/P99、CPU/GPU/内存峰值及重启恢复；分开报冷启动和稳态。先过 10 路，再测 25/50 路和长稳。负载无法满足时明确标为覆盖不足，不得悄悄降频后宣称达标。
