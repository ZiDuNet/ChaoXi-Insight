# Yihecode 推理插件包审阅：补齐了模型执行，没包含主调度器

**结论：这份 ZIP 补上了算法插件和部分插件桥接代码，不是完整盒子运行时。** 能确认所附 NVIDIA 和 BM1684X 示例如何加载模型、处理单帧、返回检测结果。缺少主服务与其配置，不能确认生产 RTSP 解码、跨路模型共享、设备调度和可承载路数。

## 包内内容与 README 校正

ZIP 完整性校验通过。只阅读 Python、配置及 ELF 依赖、符号与反汇编；未导入附件 Python、未加载 `.so`、未访问外部服务、未跑性能测试。附件中的相对路径是下文的复核线索。

| 插件 | 实际证据 | 仍缺什么 |
|---|---|---|
| NVIDIA 口罩 | `nvidia-mask/mask/libmask.so` 是 x86-64 插件，链接 Python 3.8 和 OpenCV；`user_model.py:38` 调用 `util.py:18`，后者创建 ONNX Runtime 会话，请求 CUDA 优先、CPU 回退。 | `best.onnx`、宿主与环境。Python 没配置 TensorRT provider，也没有证据支持 README 的「`.so` 内嵌 TensorRT」。不代表设备上实测启用了 CUDA。 |
| 算能 BM1684X 行人 | `1684x-people/people/libpeople.so` 是 AArch64 Python 桥接插件；`yolov5_opencv.py:140` 使用 `sophon.sail.Engine`、`SYSIO`，显式 `batch_size = 1`，用 OpenCV/NumPy 预处理与后处理。 | 对应 `.bmodel`、宿主与设备运行库。依赖或搜索路径里出现 Sophon FFmpeg 不证明用它做生产硬解。 |
| 超星行人 | `chaoxing-people/people/libpeople.so` 是 AArch64 原生插件；ELF 依赖 `libnrt.so`，符号显示 `cps::Net`、`cps::Extractor` 与 C++ YOLOv5 前处理/推理/NMS。配置引用 `nrt.param` 和 `nrt.bin`。 | 参数文本在包内，但没有 `nrt.bin` 和设备运行库。不能仅凭 `.param`/`.bin` 后缀称为 ncnn。 |

README 所列安全帽 `.pt` 也不在这份 ZIP 中。x86-64 的 NVIDIA 插件不能直接当成 GB10 ARM64 原生插件；另外两个 AArch64 插件依赖各自设备的运行时，也不因为架构相同就能通用。

## 能追到的执行链路

1. **平台到盒子**：前一个源码包证实 Java 平台下发摄像头 RTSP、算法版本与规则配置，并接收盒子状态与告警。这个 ZIP 从已经拿到视频帧以后开始，没包含生产拉流入口。
2. **宿主到插件**：NVIDIA `libmask.so` 的 `PyModelPlugin::init_py_env` 初始化 Python 并导入名为 `run` 的模块（其中的 `InferModel` 类）；README 用 `infer_model.py` 描述桥接，但该桥接实现没有随包提供。`SuperModel::infer` 接收请求向量，反汇编显示它逐项调用 Python；帧经 `cv::Mat` 取出，并由 `PyBytes_FromStringAndSize` 创建 Python 字节对象。这条已见路径有像素复制，不能说端到端零拷贝；接收向量也不等于 GPU 合批。
3. **插件内执行**：`CommonModel` 约定加载、推理、卸载；`InferRequest` 含场景、模型、请求 ID、单张图、区域与阈值，结果统一封装成框、类别和分数等。NVIDIA 示例在 `load()` 建会话，在 `util.py:151` 逐张前处理、以 batch 1 调 ONNX Runtime，再做 NMS、最小框和区域过滤；只取第一个有效 ROI，且只返回「没戴口罩」类别。算能示例也按单帧执行。结论限于这些插件，不外推整个平台。
4. **业务后处理和告警**：NVIDIA `user_model.py:98` 的 `BlsModel` 用有限历史判断连续若干次采样响应都有结果；不是同一目标跟踪，也没有固定时间窗。算能 `user_model.py:169` 的 `BlsModel` 攒满后返回最早响应，并没有同样的连续确认。插件返回检测响应，不等于它已经持久化或发送告警；包内没看到「推理结果到 HTTP 上报」的宿主实现。NVIDIA `user_model.py:187` 的 `VideoCapture` 是单视频测试函数，不能用来推断生产 RTSP 解码方式。

`nvidia-mask/mask/common.py:170` 有 `dev_id`、`share_mode` 和 `scene_id`，只能证明契约考虑了设备、场景和共享配置；没有看到宿主如何解释 `share_mode`、是否跨路共用同一会话、显存满时如何处理，或者两个执行单元怎样调度八个模型。主服务是否启用 NVDEC、是否跨摄像头合批、端到端吞吐也仍未知。

## 对潮汐明鉴的改造判断

**要借的是接口边界，不是 C++ 调 Python 的实现。** 现有 `EngineFactory` 和 `BaseEngine` 已隔离部分后端差异，分析运行时也已有每流队列与按模型公平调度。不必换底座；优先让下列三种状态各自独立：

- **运行时会话**：按模型版本/权重摘要、后端、设备和执行选项决定能否共用。记录实际 provider、加载耗时、显存占用、命中/淘汰；会话可复用不等于可无限并行。
- **推理调度任务**：按摄像头、帧、模型执行配置和截止时间排队；同帧、相同模型且预处理兼容时运行一次。`app/analysis/inference_pool.py:32` 的现有键含标签、置信度和 NMS 阈值；下一步可将会话键与结果复用键拆开。能安全在模型输出后应用的场景阈值、ROI、告警规则留在业务层；有内置 NMS、不同前处理或结果截断时，不强行复用不等价结果。
- **业务状态**：按摄像头与规则保存跟踪、停留、越线、冷却与复核状态，不能因共用模型就串场景。用采集时间和目标轨迹表达「持续 3 秒」等语义；不能把超期或未执行的采样当成阴性，亦不把多次命中不同目标当成同一目标持续存在。

**性能验证顺序**：以此前 T1000 双模型 `1168/1350` 的短测为参考，先分别量化解码、帧拷贝/预处理、排队、模型执行与后处理时间，找出掉采样的阶段。再分别验证硬解/子流、会话重复加载与预热、兼容模型的短等待小批；对照每路每模型达成率、P95 与最大帧龄，而不是只比较总 FPS。插件包不能证明对方解决了这些问题，也不能充当 GB10 的实测数据。

如果要进一步确认对方的生产调度，可以继续对照**可合法提供的盒子主程序或源码、`run`/`InferModel` 桥接实现、脱敏运行配置和已有性能指标**；再拿一个算法权重并不能回答解码和调度问题。
