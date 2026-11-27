# 工作流节点契约与编排规则（简体中文）

> 本文档只描述代码中已经存在的节点、端口和校验规则，不修改任何代码。
>
> 权威依据：
> - `app/workflows/graph.py`：`NODES`、`PORT_HELP`、`NODE_HELP`、`compile_graph`、`check_overrides`、`inspect_geometry`
> - `app/workflows/engine.py`：`Evaluator` 的 `fast`/`slow`、`Packet`、`_merge`、各节点运行时
> - `app/workflows/presets.py`：内置模板
> - `app/workflows/debug.py`、`app/workflows/live.py`：调试与实时执行限制
> - `app/workflows/views.py`：`bootstrap` 返回结构
> - `app/workflows/service.py`：发布前 `publish_problems`、资源解析

---

## 0. 先看结论

1. **图是“帧级 DAG + 类型化数据包”**：每条连线把源节点某个输出端口的数据包（`Packet.kind`）送到目标节点的隐式输入。目标节点只声明它接受哪些 `kind`，`compile_graph` 在发布/运行时做类型检查。
2. **触发根只有三类**：`frame`、`observe`、`interval`。`frame`/`observe` 合计最多一个；全图至少要有 `frame`、`observe`、`interval` 之一；`interval` 既可以是独立定时根，也可以接在视频链上做“定时门”。
3. **除 `merge` 外，每个目标节点最多只能有一条输入边**。要汇合两路以上，必须经过 `merge`；`merge` 在严格模式下至少需要两个输入。
4. **`deferred` 是异步边界，`continuous`/`track` 是有序采样节点**。一旦经过 `detect_async`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`review`、`alarm`、`notify`、`sample` 等异步节点，就不能再接 `track` 或任何 `continuous` 节点；否则编译直接报“需要有序采样，请放在异步节点之前”。
5. **条件/抽样节点（`motion`、`object_gate`、`condition`、`interval`、`cooldown`）之后不能接状态观测节点**：`track`、`line`、`direction`、`area`、`dwell`、`density`、`absence`。这类节点需要连续、有序的帧序列。
6. **`presence` 必须由 `track` 的 `tracks` 输出馈入**，否则后续 `area`/`dwell`/`density`/`absence`（以及 `area.scope=track`）会在编译时报“需要多帧跟踪后的区域在场数据”。
7. **严格模式下流程必须有“终止动作”**：至少要有一个 `record`、`count`、`alarm` 或 `sample`（或扩展节点的 `terminal`），与是否有连线无关。`save_draft` 使用 `strict=False`，因此只有入口节点的空白草稿仍可保存；一旦走 `validate_graph`/发布（`strict=True`）就必须补齐。`notify` 和 `review` 不算终止动作；`notify` 只能接 `alarm`，不能接 `record` 的 `event`。

---

## 1. 执行模型

### 1.1 图的表示

图对象的固定结构：

```json
{
  "schema": 1,
  "nodes": [
    {"id": "camera", "type": "frame", "config": {}, "x": 0, "y": 0}
  ],
  "edges": [
    {"source": "camera", "output": "out", "target": "detector"}
  ]
}
```

- `schema` 必须是 `1`。
- 顶层只允许 `schema`、`nodes`、`edges` 三个键（`graph.py:466-469`）。
- 节点 `id` 必须匹配 `[a-zA-Z_][a-zA-Z0-9_-]{0,63}`，不能重复（`graph.py:477-478`）。
- 节点 `type` 必须精确等于 `NODES` 的键；不存在“别名节点”。
- `config` 只能包含该节点 `fields` 中声明的键；多一个未知参数就报“存在未知参数”（`graph.py:483-484`）。
- 坐标 `x`/`y` 必须是数字且在 `-20000..20000`，保存时四舍五入为整数（`graph.py:505-509`）。
- 全图最多 64 个节点、128 条边、JSON 体积不超过 160000 字节（`graph.py:470-471`）。

### 1.2 触发根节点

只有三类节点可以作为“没有输入的根”：

| 根节点 | 含义 | 运行时 |
| --- | --- | --- |
| `frame` | 当前摄像头的一帧视频输入 | 每个采样帧输出一个 `image` 包 |
| `observe` | 连续视频输入，用于跨帧状态 | 运行时与 `frame` 一样输出当前帧 `image`；`continuous=True`，用于标记需要跨帧状态的链 |
| `interval` | 定时触发 | 作为根时不接上游，按 `mode` 决定是否在此时刻放行当前摄像头画面；也可以接在上游链上，作为“定时门” |

严格模式下的根节点规则（`graph.py:511-516`）：

- `frame` + `observe` 合计最多 1 个，否则报“流程只能包含一个视频输入或连续视频输入节点”。
- 全图必须至少有一个 `frame`、`observe` 或 `interval`，否则报“流程至少需要一个视频输入、连续视频输入或定时触发入口”。
- `interval` 可以出现多个；`frame` 和 `observe` 都是流程入口，不能作为任何连线的目标（`graph.py:527-529`）。
- 普通节点和 `interval` 都不能连到 `observe`；报错为“「连续视频输入」(observe) 是流程入口，不能有输入”。

> 采样帧率不在图里配置。`frame`/`observe` 的实际采样帧率由「AI 布控」的绑定设置（`WorkflowBinding.fps`）决定；运行时 `Evaluator` 用 `fps` 计算跟踪/去重的时间窗口。

### 1.3 类型化端口

数据包 `Packet` 的 `kind` 就是端口类型。当前共有 8 种：

```text
image, objects, tracks, presence, fact, data, event, alarm
```

`graph.py` 中的 `ALL` 就是这 8 种的集合（`graph.py:36`）。

**输出端口**由 `NODES[type]["outputs"]` 声明，端口名必须精确匹配；例如 `detect` 有 `out` 和 `error` 两个输出端口。**输入端口是隐式的**：连线只写 `target`，不写目标端口；目标节点通过 `input_types` 声明它接受哪些 `kind`。

类型推导规则（`graph.py:605-606`）：

- 普通输出的类型就是声明的 `kind`。
- `same` 输出表示“类型继承上游”：`ports[ident, port]` 取该节点输入源的类型；由于非 `merge` 目标最多一条输入边，`same` 节点的输出类型是确定的。
- `interval` 作为根节点时没有输入源，输出类型为 `None`；类型检查会先把 `None` 去掉（`graph.py:565-568`），所以根 `interval` 在类型层面可以接任意目标（但 `frame`/`observe` 作为入口仍会被入口检查拦截）。

类型检查（严格模式）：

```python
source_types = {ports.get((source, port)) for source, port in sources} - {None}
mismatches = [(source, port, ports.get((source, port))) for source, port in sources
              if ports.get((source, port)) is not None
              and ports.get((source, port)) not in spec["input_types"]]
if strict and mismatches:
    source, port, kind = mismatches[0]
    # 报错会带：源节点/端口/端口中文名/输出类型中文名、目标节点、
    # 目标接受的类型、针对 notify/review/scene 的提示、可改接的示例目标
```

也就是说：**目标节点声明的输入类型必须覆盖源端口的类型**；只要有一个源类型不被接受就报错。错误消息会说明“哪个源端口输出什么类型、目标只接受什么类型、可以改接哪些节点”。

> 编辑器提示与真实编译的差异：`_expand_output_types` 会把 `same` 当作 `ALL`（8 种类型）来生成 `NODES[type]["allowed_targets"]` 和 `allowed_targets_by_port`（`graph.py:276-304`）。因此**编辑器里 `same` 节点显示的“可接目标”是宽松超集**；真正的 `compile_graph` 仍按上游传入的具体 `kind` 检查。不要把编辑器提示当成编译保证。

### 1.4 DAG、拓扑与循环

- 图必须是有向无环图（DAG）。`compile_graph` 用 Kahn 拓扑排序；排序结果数量小于节点数就报“流程不能包含循环”（`graph.py:551-552`）。
- 任何回边（目标已经是源的祖先）都会形成循环并被拒绝；矩阵里不逐格标注 `❌C`，但规则同样适用。
- 重复边 `(source, output, target)` 会报“连线重复”（`graph.py:535-536`）。
- 源节点的 `output` 必须是该节点真实存在的输出端口，否则报“`{source}` 没有输出端口 `{output}`”（`graph.py:525-526`）。
- `frame` 和 `observe` 是流程入口，不能作为任何连线的目标，否则报“「视频输入/连续视频输入」(xxx) 是流程入口，不能有输入”（`graph.py:527-529`）。

### 1.5 单输入约束与 `merge`

- 除 `merge` 外，任何目标节点最多只能有一条输入边；第二条会报“「xxx」 只能连接一个输入，请先使用「分支汇合」(merge) 节点”（`graph.py:530-534`）。
- `merge` 在严格模式下至少需要两个输入，否则报“「分支汇合」(xxx) 至少需要两个输入，把两路以上分支汇合后再继续”（`graph.py:563-564`）。
- 两条分支要汇合，必须显式接 `merge`；不能直接接到同一个普通节点。
- `merge.mode` 有两种：
  - `any`：任一分支先到就继续；同一帧两路都有时，`branches` 会包含两路。
  - `all`：要求同一个 `packet.scope` 的所有输入都到齐；缺一路就不输出。
- 运行时 `_merge` 按 `packet.scope` 分组（`engine.py:389-405`）。跨目标（不同 `scope`）的两路不会合并成同一个包；如果两路来自不同轨迹/裁剪目标，需要先统一 `scope` 或改用 `any` 并接受它们分别输出。
- `merge` 的 `branches` 字段只保留这些键：`fact`、`vision`、`lookup`、`error`、`event`、`count`（`engine.py:400-403`）。`alarm`、`knowledge` 等仍会合并进 `packet.data`，但不会出现在 `branches` 里。
- `merge` 输出类型固定是 `data`。

### 1.6 `deferred` 异步边界

`NODES` 中 `deferred=True` 的节点：

```text
detect_async, vlm, lookup, knowledge, record, count, review, alarm, notify, sample
```

运行时把图分成两段：

- 非 `deferred` 子图在 `Evaluator.fast(frame)` 中同步执行；
- `deferred` 子图通过 `carry` 数据包交给 `Evaluator.slow(frame, carry, adapter, members=...)` 异步执行（`engine.py:218-231`）。

`deferred` 会向下游传播：只要某个节点的任一输入来自 `deferred` 节点，它自己也会被加入 `deferred` 集合（`graph.py:583-589`）。因此：

- `detect_async` 之后的所有节点都在异步段；
- `vlm` 之后的所有节点都在异步段；
- `record`/`alarm`/`notify` 等动作节点本身也在异步段。

运行时按 lane 分组（`graph.py:617-666`）：

- `vlm`、`lookup`、`knowledge`、`detect`、`detect_async` 以及扩展节点的 `external=True` 走 `external` lane；
- 其他 `deferred` 节点走 `local` lane；
- 每个 group 记录 `entries`（从非异步段进入的边）、`exits`（离开本 group 的边）、`next`（下游 group）、`needs_image`（是否需要原图）、`join_mode`/`join_required`（`merge` 的 any/all 语义）。
- `needs_image` 为真时，运行时会把当前帧像素一起送进异步任务；判断依据是 group 可达节点中是否有 `vlm`、`alarm`、`sample`、`detect`、`detect_async`、扩展节点 `needs_image`，或 `record.evidence=True`（`graph.py:659-662`、`engine.py:233-238`）。

### 1.7 `continuous` 连续采样与有序帧

`NODES` 中 `continuous=True` 的节点：

```text
observe, motion, appear, area, line, direction, dwell, density, absence, interval, cooldown, count_gate
```

另外，`track` 虽然不是 `continuous=True`，但代码把它和 `continuous` 一样视为“必须有序采样”（`graph.py:584-586`）。

这些节点在运行时维护跨帧状态（例如 `motion` 的上一帧灰度、`appear` 的 armed 状态、`line`/`direction` 的上一点、`dwell` 的计时器、`cooldown` 的时间戳等）。因此它们不能放在异步边界之后：

```python
after_async = any(source in deferred for source, _ in sources)
if spec["deferred"] or after_async:
    if spec["continuous"] or name == "track":
        _fail(f"「{spec['label']}」({ident}) 需要有序采样，请放在异步节点之前")
```

注意：这条检查**不受 `strict` 控制**，即使保存草稿时 `compile_graph(..., strict=False)` 也会执行。因此 `detect_async → track`、`vlm → interval`、`record → cooldown` 这类图在保存草稿阶段就会被拒绝。

### 1.8 条件/抽样之后的限制

会向下游传播“条件/抽样”标记的源节点（`graph.py:590-592`）：

```text
motion, object_gate, condition, interval, cooldown
```

一旦某个节点的输入来自这些节点，它自己也会被标记为 `conditional`。以下状态观测节点在严格模式下不能出现在 `conditional` 之后：

```text
dwell, absence, density, area, track, line, direction
```

否则报“「xxx」 需要连续观测，不能接在抽样或条件过滤之后”。

典型含义：

- `motion` 只放行“有变化”的帧，不是连续帧；不能在后面接 `track`/`line`/`dwell` 等。注意：直接 `motion → track` 会先被类型检查拦截（`image` vs `objects`）；如果中间经过 `detect` 等 `objects` 节点，才会命中“连续观测”限制。两者都应避免。
- `object_gate` 只放行“有目标/无目标”的帧，不能在后面接 `track`。
- `condition` 只放行满足条件的分支，不能在后面接 `track`/`line` 等。
- `interval` 只放行定时到达的帧，不能在后面接 `track`/`line` 等。
- `cooldown` 只放行冷却时间外的帧，不能在后面接 `track`/`line` 等。

`appear` 和 `count_gate` 虽然也是连续节点，但不在上面的 `conditional` 源集合里；它们后面能否接 `track` 取决于类型和异步边界，详见第 3 节矩阵。

### 1.9 `presence` 的多帧跟踪前提

严格模式下有一条额外规则（`graph.py:597-604`）：

```python
if name in {"dwell", "absence", "density", "area"} and source_types == {"presence"}:
    source = sources[0][0]
    if nodes[source]["type"] == "presence" and any(ports.get(item) != "tracks" for item in incoming[source]):
        _fail(f"「{spec['label']}」({ident}) 需要多帧跟踪后的区域在场数据")
```

也就是说：

- `area`、`dwell`、`density`、`absence` 消费 `presence`；
- 产生 `presence` 的 `presence` 节点必须由 `track` 的 `tracks` 输出馈入，不能由 `detect` 的 `objects` 输出馈入；
- `area.scope=track` 时同样要求多帧跟踪。

正确形态：

```text
frame → detect → track → presence → area/dwell/density/absence
```

错误形态：

```text
frame → detect → presence → area
```

后者会在 `area` 处报“需要多帧跟踪后的区域在场数据”。

### 1.10 连续帧的采样与跟踪前提

`track` 使用轻量 IoU 关联（与旧版 `app/analysis/tracker.py` 完全同一实现），
因此跨帧连续性有两个硬前提：

- **相邻采样帧的目标框必须有重叠**（`track.iou` 默认 0.3）。布控帧率过低、
  目标移动过快、或推理漏检，都会让相邻两帧 IoU 低于阈值，被判定为新轨迹，
  `line` / `direction` 因缺少上一点而不产生事件，`dwell` / `area` 也会重新计时。
- **采样间隔不能超过跟踪窗口** `max(1.0, 2.5 / fps)` 秒（`engine.py` 中
  `self.gap`）。超过后跟踪器整体重建，轨迹编号换命名空间，避免把“离开又回来”
  的目标算成同一次。

运行时行为已经由 `WorkflowContinuousFrameTests` 固定：

- `frame` 与 `observe` 两个入口都走**批量预推理**（`live.py` 的 `FRAME_ROOTS`），
  不会在分析线程里同步调用检测器；`observe` 仅用于声明“这条链路需要有序连续帧”。
- 绑定帧率（AI 布控里的“采样帧率”）是**上限**：解码更快时只处理到期帧，
  未到期帧 `tick()` 返回 `False`，跟踪器与计时状态不推进。
- 相机断流、推理限流、帧处理异常时 `gap()` 会标记 `unobserved` 并清空轨迹，
  恢复后从新轨迹开始，不会跨断流拼接。

实践建议：需要越线计数或滞留准确时，把该条布控的采样帧率设到
`2 fps` 以上；目标越小、移动越快，越需要提高帧率。

### 1.11 终止动作

严格模式下，**无论是否有连线**，全图必须至少有一个终止动作（`graph.py:607-609`）：

```text
record, count, alarm, sample
```

或扩展节点的 `terminal=True`。

这条检查只看 `strict`，不看边数：`save_draft` 用 `strict=False` 保存草稿，所以只有入口节点的空白画布可以存为草稿；`validate_graph` 和发布（`strict=True`）会直接报错。`notify` 和 `review` **不算**终止动作。它们可以出现在流程里，但不能作为唯一的“业务落点”。例如：

- `frame → detect → track → line`：没有终止动作，报“流程至少需要一个记录、计数、告警或采样动作”。
- `frame → alarm → notify`：`alarm` 是终止动作，通过。
- `frame → record → notify`：`record` 是终止动作，但 `record.out` 是 `event`，`notify` 只接受 `alarm`，类型不匹配；报错会说明源端口 `record.out` 输出 `event`、目标 `notify` 只接受 `alarm`。

### 1.11 布控槽位（geometry）

带 `geometry` 的字段：

| 字段 | 节点 | 几何 |
| --- | --- | --- |
| `region` | `presence`、`area`、`direction` | `polygon` |
| `line` | `line` | `line` |

- `presence.region`、`area.region`、`direction.region`、`line.line` 都是 `required=True`，编译时必须有非空的槽位名（例如 `"zone"`、`"gate"`）。
- 同一个槽位名不能同时声明为 `polygon` 和 `line`，否则报“布控参数 xxx 的几何类型冲突”（`graph.py:494-497`）。
- 一个槽位可以保存多个区域/多条线；每个槽位最多 8 个区域（`MAX_SLOT_AREAS=8`，`graph.py:686`）。
- 布控时没有画槽位是允许的：`inspect_geometry` 会把槽位放进 `missing`，运行时对应节点直接跳过（`presence` 返回空、`line`/`direction` 返回空、`area`/`dwell`/`density`/`absence` 没有输入事实）。因此“图能发布”不等于“一定会出事件”，还要在布控页画好区域/线。

### 1.12 `strict` 与发布/运行时的差异

`compile_graph(graph, strict=True)` 是发布和运行时使用的模式；`save_draft` 使用 `strict=False` 只做结构归一化（`app/workflows/service.py:123`）。

不受 `strict` 控制、草稿保存时也会执行的规则：

- schema/大小/节点 id/未知节点/未知参数/字段格式/坐标；
- 连线格式、未知节点、输出端口存在性、`frame`/`observe` 不能作为目标；
- 非 `merge` 目标最多一条输入边；
- 重复边；
- 循环；
- `deferred`/`continuous` 有序采样限制（`graph.py:583-587`）。

只在 `strict=True` 时执行的规则：

- `frame`/`observe` 合计最多 1 个；
- 至少一个触发根；
- 非根节点必须有输入；
- `merge` 至少两个输入；
- 输入类型匹配；
- `conditional` 后不能接状态观测节点；
- `vlm.fields_out` 必须是合法英文标识；
- `presence` 的多帧跟踪前提；
- `area.scope=track` 的多帧跟踪前提；
- 至少一个终止动作（与是否有连线无关）；
- `line.once=True` 时下游不能接 `count`。

发布时还有一层 `publish_problems`/`resolve_resources`（`service.py:166-187`、`service.py:62-116`），详见第 4.2 节。

### 1.13 调试与实时执行的差异

**调试（`app/workflows/debug.py`）**：

- `run_debug` 先 `compile_graph(graph)`，再 `inspect_geometry`、`debug_models`，然后用 `DebugAdapter` 在单帧上跑 `Evaluator.debug`。
- `DebugAdapter` 不会产生真实业务副作用：`record`/`alarm`/`count`/`sample` 返回带 `dry_run=True` 的模拟结果；`notify` 返回空；`review` 原样放行；扩展节点返回错误。
- `live_vlm=False` 时不会调用视觉大模型，场景统一返回 `unknown`；`live_lookup=False` 时第三方查询返回 `unknown`。
- `force_timers=True` 会忽略 `interval` 的时间表，每次调试都放行，便于验证定时分支。
- `_warnings` 会给出“二级检测前没有逐目标裁剪”“VLM 模式没有字段/场景”“YOLO 未限定类别”“样本没有业务字段映射”“通知节点没有输入”等警告（`debug.py:263-308`）。

**实时（`app/workflows/live.py`）**：

- 每个绑定一个 `Evaluator`；`tick` 按绑定 `fps` 计算 due，先 `fast` 再 `_handoff` 到异步 spool/worker。
- `models_due`/`tick` 会为直接接在 `frame` 上的 `detect` 预推理，避免同一帧重复推理；`detect` 在异步段（例如 `detect_async`）不参与这个预推理。
- 异步队列有界；队列满时会同步落 durable spool，再失败才记 `not_admitted` 计数（`live.py:242-256`）。
- `gap` 会标记 `unobserved` 并清理该 evaluator 的跟踪器；coverage 记录按分钟位图统计。
- `save_state` 会持久化 `cooldown`/`interval` 等时间门状态；发布/几何编辑时保留时间门，重置轨迹和 motion 状态（`live.py:91-99`）。

### 1.14 `bootstrap` 返回结构

`views.py` 的 `action=bootstrap` 返回（`views.py:568-589`）：

```python
{
  "nodes": NODES,          # 每个节点含 label/group/input_types/outputs/fields/
                           # description/output_help/input_help/deferred/continuous/
                           # allowed_targets/allowed_targets_by_port
  "templates": [...],      # presets.templates()：key/label/description/tags/graph
  "resources": {...},      # 当前用户可见的模型/大模型/连接器/数据集/知识库选项
  "workflows": [...],      # 工作流列表、版本、问题、绑定数量
  "can_edit": bool
}
```

前端画布直接使用 `NODES` 的 `input_types`/`outputs`/`output_help`/`input_help` 渲染端口；`allowed_targets`/`allowed_targets_by_port` 是编辑器侧的宽松提示（`same` 被当作 `ALL`），不是编译保证。`templates` 里的 `graph` 是可编辑的起始图。`binding` action 额外返回每个布控的 `geometry`、`overrides`、`missing_slots` 等（`views.py:590-622`）。

编辑器“保存前校验”可以调用 `graph.validate_graph(graph)`（`graph.py:671-683`）：它只读地跑 `compile_graph(strict=True)`，返回 `{ok, errors: [{node, message}], warnings: []}`，不会修改或持久化图。

---

## 2. 节点契约（按分组）

### 2.1 类型可接速查

下表中的字母是“类型层面可接的目标集合”的简写。它们只表示单条边的类型兼容；`❌S`、`❌F`、`✅ᴹ` 等额外限制见第 3 节矩阵和每个节点的“额外限制”列。

| 简写 | 含义 | 精确目标节点 |
| --- | --- | --- |
| `I` | 接受 `image` 的节点 | `motion`、`detect`、`detect_async`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` |
| `O` | 接受 `objects` 的节点 | `detect`、`detect_async`、`filter`、`object_gate`、`appear`、`track`、`crop`、`presence`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` |
| `T` | 接受 `tracks` 的节点 | `detect`、`detect_async`、`object_gate`、`appear`、`crop`、`presence`、`line`、`direction`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` |
| `P` | 接受 `presence` 的节点 | `detect`、`detect_async`、`area`、`dwell`、`density`、`absence`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` |
| `F` | 接受 `fact` 的节点 | `detect`、`detect_async`、`crop`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` |
| `D` | 接受 `data` 的节点 | `detect`、`detect_async`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`scene`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` |
| `E` | 接受 `event` 的节点 | `detect`、`detect_async`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`review`、`alarm`、`sample` |
| `A` | 接受 `alarm` 的节点 | `detect`、`detect_async`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`review`、`alarm`、`notify`、`sample` |

> 说明：`frame` 和 `observe` 都是流程入口，永远不能作为目标（入口检查先于类型检查）。`interval` 作为根节点时输出类型为 `None`，类型检查会放行任意非入口目标。

### 2.2 输入组（3 个）

| type | 中文名/作用 | 输入（接受类型） | 输出（类型/语义） | 必填/关键配置 | 类型可接下一步 | 额外限制/禁止 |
| --- | --- | --- | --- | --- | --- | --- |
| `frame` | 视频输入：流程入口，代表一路摄像头 | 无输入（视频根） | `out: image`（当前帧原始画面） | 无 | `I` | `frame`/`observe` 都是流程入口，不能作为任何连线的目标（`❌F`）；`frame`+`observe` 合计最多 1 个；必须全图有触发根 |
| `observe` | 连续视频输入：需要跨帧状态时使用 | 无输入（连续视频根） | `out: image`（连续帧；运行时与 `frame` 相同） | 无 | `I` | `frame`/`observe` 都是流程入口，不能作为目标（入口检查）；`frame`+`observe` 合计最多 1 个；`continuous=True` |
| `interval` | 定时触发：固定间隔或每天固定时刻 | 无输入（定时根）或任意类型（接在视频/事件链上作定时门） | `out: same`（根节点时类型为 `None`，放行当前摄像头画面） | `mode` 默认 `interval`；`seconds` 默认 60；`at` 默认 `08:00`（`daily` 用，24 小时制，逗号分隔，最多 24 个） | 继承上游类型；根节点时类型层面可接所有非入口目标 | `continuous=True`；不能接在 `deferred` 后（`❌S`）；作为 `conditional` 源，不能接 `track`/`line`/`direction`/`area`/`dwell`/`density`/`absence`；`daily` 有 10 分钟迟到宽限，错过不消费；`frame`/`observe` 作为入口仍不能接 |

### 2.3 视觉组（7 个）

| type | 中文名/作用 | 输入（接受类型） | 输出（类型/语义） | 必填/关键配置 | 类型可接下一步 | 额外限制/禁止 |
| --- | --- | --- | --- | --- | --- | --- |
| `motion` | 画面变化：先判断整帧是否变化，是 YOLO 之前的算力过滤器 | `image` | `changed: image`（有变化）<br>`still: image`（无变化） | `sensitivity` 默认 0.025（0.001–1） | `I` | `continuous=True`；`conditional` 源，下游不能接 `track`/`line`/`direction`/`area`/`dwell`/`density`/`absence`；`motion` 只放行有变化帧，不能当连续帧用；`motion → track` 类型也不匹配 |
| `detect` | 目标检测 YOLO：同步检测 | `ALL`（任意包） | `out: objects`（目标框列表）<br>`error: data`（模型/图片不可用、未选类别等） | `model` 必填；`labels` 默认 `[]`，发布时必须非空；`min_score` 默认 0；`image` 默认 `input`（当前图像）或 `original`（整帧原图） | `O` + `D`（`error` 端口） | `model` 必须是启用的检测模型；`labels` 必须是模型类别；没有 `labels` 时运行时会走 `error` 端口并停止该节点；`detect` 不能直接接 `area`/`dwell`（需要 `presence`） |
| `detect_async` | 异步二级检测 YOLO：对裁剪图再检测，不阻塞主流程 | `ALL` | `out: objects`（二级检测目标）<br>`error: data` | `model` 必填；`labels` 发布时必须非空；`min_score` 默认 0；`image` 默认 `input` 或 `original` | `O` + `D` | `deferred=True`；不能接 `track`/`continuous`（`❌S`）；没有 `crop` 祖先时会在整帧运行（调试警告）；必须放在 `track` 之后、`vlm` 之前 |
| `filter` | 目标过滤：按类别/置信度筛选 | `objects` | `out: objects`（过滤后的目标） | `labels` 默认 `[]`；`min_score` 默认 0.5 | `O` | 只接受 `objects`；不产生轨迹编号；下游若要 `track` 需要先 `track` |
| `track` | 多帧跟踪：给目标分配轨迹编号 | `objects` | `out: tracks`（带 `track_id` 的目标） | `iou` 默认 0.3（0.01–0.99）；`missed` 默认 8（1–120） | `T` | 需要有序帧；不能接在 `deferred` 后（`❌S`，显式 `name=="track"`）；不能接在 `motion`/`object_gate`/`condition`/`interval`/`cooldown` 后（`❌S`）；越线/方向的第一帧没有上一点，不产生事件；相邻帧框必须重叠（IoU 阈值），帧率过低会断轨迹导致漏计；越线/滞留/计数去重都依赖它 |
| `crop` | 逐目标裁剪：按检测框裁剪目标图 | `objects`、`tracks`、`fact` | `out: image`（逐目标裁剪图，带 `crop`/`subject`；`scope` 变为 `track_id` 或稳定 id） | `padding` 默认 0.15（0–2）；`limit` 默认 8（1–32） | `I` | 只输出每个目标的裁剪图；可接 `detect_async`/`vlm`；不能直接接 `track`（`image` 不接受）；没有可裁剪框时输出空 |
| `vlm` | 视觉大模型：画面理解/场景判定 | `ALL` | `out: data`（`vision`：`summary`/`scenes`/`fields`/`mode`）<br>`error: data`（模型/图片不可用） | `model` 必填；`prompt` 必填；`mode` 默认 `auto`（`auto`/`understand`/`judge`/`both`）；`scenes` 默认 `[]`；`fields_out` 默认 `[]`；`image` 默认 `input`（当前图像）、`original`（整帧原图）、`annotated`（标注整帧）、`annotated_input`（标注当前图像） | `D` | `deferred=True`；不能接 `track`/`continuous`（`❌S`）；发布时 `judge` 必须有 `scenes`，`understand` 必须有 `fields_out` 或 `prompt`，`both` 必须同时有 `scenes` 和 `fields_out`，`auto` 至少要有 `prompt`/`scenes`/`fields_out` 之一；`fields_out` 必须是合法英文标识；`annotated*` 会把当前检测框、布控区域和警戒线画到图上，适合区域入侵/越线/计数/滞留/密度/离岗之后复核；可接 `scene`/`condition`/`record` 等 |

### 2.4 控制组（7 个）

| type | 中文名/作用 | 输入（接受类型） | 输出（类型/语义） | 必填/关键配置 | 类型可接下一步 | 额外限制/禁止 |
| --- | --- | --- | --- | --- | --- | --- |
| `object_gate` | 有无目标：按当前帧是否有目标分 yes/no | `objects`、`tracks` | `yes: same`（有目标）<br>`no: same`（无目标） | 无 | `O` ∪ `T` | `conditional` 源；不能接 `track`/`line`/`direction`（`❌S`）；`yes`/`no` 都是继承上游类型；`objects` 为空时走 `no` |
| `appear` | 目标出现触发：目标首次出现只放行一帧，离开 `grace` 秒后重新武装 | `objects`、`tracks` | `out: same`（出现事件） | `grace` 默认 5（0–3600 秒） | `O` ∪ `T` | `continuous=True`；不是 `conditional` 源，所以类型匹配时可以接 `track`/`line`/`direction`；目标持续存在期间不重复放行；无目标时更新 `last_seen` 并在 `grace` 后重新武装 |
| `cooldown` | 去重节流：冷却时间内只放行一次 | `ALL` | `out: same`（去重后的数据） | `seconds` 默认 10（0–86400）；`scope` 默认 `binding`（整条布控）或 `target`（逐目标） | 继承上游类型；类型层面所有非 `frame`/`observe` 目标 | `continuous=True`；`conditional` 源，不能接 `track`/`line`/`direction`/`area`/`dwell`/`density`/`absence`；`scope=target` 用 `packet.scope`，`scope=binding` 用空 scope；只做时间门，不改变业务字段 |
| `count_gate` | 轨迹去重：同一轨迹只保留一次 | `ALL` | `out: same`（去重后的数据） | 无 | 继承上游类型；类型层面所有非 `frame`/`observe` 目标 | `continuous=True`；不是 `conditional` 源，所以类型匹配时可以接 `track`/`line` 等；按 `packet.scope` 或 `stable_id(lineage,key)` 去重；第一次放行，后续同轨迹丢弃 |
| `condition` | 条件分支：按字段路径比较 | `ALL` | `yes: same`（条件成立）<br>`no: same`（不成立）<br>`unknown: same`（缺失/不可比） | `path` 必填（例如 `vision.fields.box_code`）；`op` 默认 `eq`（`eq`/`ne`/`gt`/`ge`/`lt`/`le`/`exists`/`contains`）；`value` 默认 `True` | 继承上游类型；类型层面所有非 `frame`/`observe` 目标 | `conditional` 源；不能接 `track`/`line`/`direction`/`area`/`dwell`/`density`/`absence`；`eq`/`ne` 对布尔类型严格（bool 只和 bool 相等）；`gt`/`ge`/`lt`/`le` 只对数值；`contains` 用 `operand in value`；`exists` 非空为 `yes`；缺失/不可比走 `unknown` |
| `merge` | 分支汇合：把两路以上数据合成一条 | `ALL` | `out: data`（合并后的数据；`branches` 区分来源） | `mode` 默认 `any`（任一分支）或 `all`（等待所有输入） | `D` | 严格模式至少 2 个输入（`✅ᴹ`）；按 `packet.scope` 分组；`all` 要求同一 scope 所有输入到齐；`branches` 只保留 `fact`/`vision`/`lookup`/`error`/`event`/`count`；不是 `deferred`；`frame`/`observe` 是入口，不能接 |
| `scene` | 场景分流：按 VLM 场景结果分流 | `data` | `hit: data`（命中且达到阈值）<br>`miss: data`（明确未命中）<br>`unknown: data`（证据不足/无法判断） | `key` 必填；`min_score` 默认 0.7（0–1） | `D` | 只接受 `data`（`vlm`/`lookup`/`knowledge` 等）；读 `packet.data["vision"]["scenes"][key]`；`hit`/`miss` 且分数低于 `min_score` 时改成 `unknown`；没有场景结果走 `unknown` |

### 2.5 后处理组（7 个）

| type | 中文名/作用 | 输入（接受类型） | 输出（类型/语义） | 必填/关键配置 | 类型可接下一步 | 额外限制/禁止 |
| --- | --- | --- | --- | --- | --- | --- |
| `presence` | 区域在场：判断目标中心点是否落在布控区域 | `tracks`、`objects` | `out: presence`（区域内的目标） | `region` 必填（`polygon` 槽位）；`labels` 默认 `[]` | `P` | 建议由 `track` 的 `tracks` 馈入；若由 `objects` 馈入，后续 `area`/`dwell`/`density`/`absence` 会因“需要多帧跟踪后的区域在场数据”失败；未画区域时节点直接跳过；多个区域时目标带 `area_index` |
| `area` | 区域入侵：区域命中后生成事实事件 | `presence` | `out: fact`（`entered_zone` 事实） | `scope` 默认 `region`（区域占用）或 `track`（逐目标）；`grace` 默认 2（0–3600 秒） | `F` | `continuous=True`；必须由 `track` 馈入的 `presence`（`✅ᴾ`）；`scope=region` 按 `area_index` 去重；`scope=track` 需要 `track_id`；未画区域跳过；离开区域后要等 `grace` 秒才清空 |
| `line` | 越线检测：判断轨迹是否跨越警戒线 | `tracks` | `out: fact`（`line_cross` 事实，含 `direction`/`line_index`） | `line` 必填（`line` 槽位）；`region` 可选（`polygon`）；`labels` 默认 `[]`；`direction` 默认 `both`（`both`/`forward`/`reverse`）；`once` 默认 `False` | `F` | `continuous=True`；必须有 `track`；第一帧没有上一点，不产生事件；`once=True` 时同一轨迹同方向同线只触发一次；`once=True` 且下游接 `count` 会报“越线计数需每次穿越计数，不能启用越线单次告警去重”（`✅ᴸ`）；未画线跳过 |
| `direction` | 方向检测：按轨迹位移方向判断入侵 | `tracks` | `out: fact`（`direction` 事实） | `region` 必填（`polygon`）；`labels` 默认 `[]`；`angle` 默认 90（0–360）；`tolerance` 默认 45（0–180）；`displacement` 默认 0.02（0.001–1） | `F` | `continuous=True`；必须有 `track`；需要上一帧点；按位移向量与 `angle` 的容差判定；未画区域跳过 |
| `dwell` | 滞留检测：区域内停留超过阈值 | `presence` | `out: fact`（`dwell` 事实，含 `seconds`） | `seconds` 默认 10（0.1–86400） | `F` | `continuous=True`；必须由 `track` 馈入的 `presence`（`✅ᴾ`）；按 `track_id` 计时；超过阈值后同一轨迹只触发一次，离开 `grace` 后清理；未画区域跳过 |
| `density` | 密度检测：区域内人数超过阈值 | `presence` | `out: fact`（`density` 事实，含 `count`） | `count` 默认 5（1–10000） | `F` | `continuous=True`；必须由 `track` 馈入的 `presence`（`✅ᴾ`）；按 `track_id` 或 box 去重；从“未达到”变为“达到”时输出一次；未画区域跳过 |
| `absence` | 离岗检测：区域持续无人达到时长 | `presence` | `out: fact`（`absence` 事实，含 `seconds`） | `seconds` 默认 10（0.1–86400） | `F` | `continuous=True`；必须由 `track` 馈入的 `presence`（`✅ᴾ`）；有目标时清空计时；持续无人达到时长后只触发一次；未画区域跳过 |

### 2.6 数据组（2 个）

| type | 中文名/作用 | 输入（接受类型） | 输出（类型/语义） | 必填/关键配置 | 类型可接下一步 | 额外限制/禁止 |
| --- | --- | --- | --- | --- | --- | --- |
| `lookup` | 第三方查询：查询外部系统（库存/出库单等），只读 GET | `ALL` | `found: data`（查到有效记录）<br>`missing: data`（查询成功但无有效记录）<br>`unknown: data`（失败/参数不足） | `connector` 必填（已授权连接）；`query` 必填（默认 `box_code`）；`path` 必填（默认 `vision.fields.box_code`）；`flag` 必填（默认 `valid`）；`select` 默认 `["order_id"]` | `D` | `deferred=True`；只允许只读 GET；`path` 取到的值必须是非空字符串且 ≤120 字符；`flag` 必须是 bool；连接器必须启用且地址在白名单；无效/停用/异常走 `unknown`；`select` 只保留指定字段 |
| `knowledge` | 知识库检索：为判定提供依据 | `ALL` | `out: data`（`knowledge.query`/`references`）<br>`empty: data`（无引用） | `collection` 必填；`query` 默认 `""`；`path` 默认 `""`（从字段取检索词）；`limit` 默认 3（1–8） | `D` | `deferred=True`；检索词来自 `path`（若配置）或默认 `query`；按词匹配标题/正文；无命中走 `empty`；结果会注入 `vlm` 的上下文（最多 8 条） |

### 2.7 动作组（6 个）

| type | 中文名/作用 | 输入（接受类型） | 输出（类型/语义） | 必填/关键配置 | 类型可接下一步 | 额外限制/禁止 |
| --- | --- | --- | --- | --- | --- | --- |
| `record` | 记录业务事件：写入事件时间线 | `ALL` | `out: event`（已写入的事件） | `kind` 必填；`title` 必填；`status` 默认 `observed`（`observed`/`pending`/`confirmed`/`rejected`）；`evidence` 默认 `True` | `E` | `deferred=True`；按 `stable_id(job, ident, packet.key)` get_or_create；`evidence=True` 时 `needs_image`；不能接 `notify`（`event` 不接受）；满足终止动作；可接 `review`/`condition`/`merge` 等 |
| `count` | 计数/越线计数：计数并入库，可设阈值 | `ALL` | `out: data`（每次计数都输出）<br>`threshold: data`（累计跨过阈值时输出） | `metric` 必填（默认 `passages`）；`direction` 默认 `both`；`labels` 默认 `[]`；`period` 默认 `day`（`hour`/`day`/`shift`/`all`）；`shift_hour` 默认 8；`forward` 默认 0；`reverse` 默认 0；`once` 默认 `True` | `D` | `deferred=True`；`out` 每次输出；`threshold` 只在跨阈值时输出；`once=True` 按 binding+轨迹+方向去重；`direction` 可过滤方向；`period` 决定统计窗口；满足终止动作；可接 `scene` 以及所有接受 `data` 的目标，不能接只接受 `objects`/`tracks`/`presence`/`image` 等类型的目标 |
| `review` | 提交人工复核：确认后才继续后续动作 | `event`、`alarm` | `out: same`（复核单） | 无 | `E` ∪ `A` | `deferred=True`；把关联事件置 `pending`；`review_policies` 由 `alarm.require_review` 决定；`notify` 只在 `packet.data["event"]["alarm_id"]` 存在时接受（即上游是 `alarm` 时）；不满足终止动作；不能接 `scene` |
| `alarm` | 生成告警：进入报警管理和通知流程 | `ALL` | `out: alarm`（`event`/`alarm_id`/`kind`/`status`） | `kind` 必填；`title` 必填；`severity` 默认 `warning`（`warning`/`critical`）；`require_review` 默认 `False` | `A` | `deferred=True`；按 `stable_id(job, ident, packet.key)` get_or_create；`require_review=True` 时事件/复核状态为 `pending`；`needs_image=True`；满足终止动作；可接 `notify`/`review`；不能接 `scene` |
| `notify` | 发送通知：按策略发送 | `alarm` | 无输出 | `policy` 默认 `confirmed`（`confirmed`/`reviewed`） | 无（`❌N`） | `deferred=True`；必须有 `packet.data["event"]["id"]` 且事件关联 `alarm`；`reviewed` 会等待人工确认（事件置 `pending`）；不满足终止动作；不能作为源 |
| `sample` | 收集训练样本：把当前图片按数据集落盘，检测框自动转 YOLO 标签 | `ALL` | 无输出 | `dataset` 必填；`reason` 默认 `""`；`metadata` 默认 `{}` | 无（`❌N`） | `deferred=True`；需要 raw image（`needs_image=True`）；按 `stable_id(job, ident, packet.key)` get_or_create；写出 `images/`、`labels/`、`metadata/` 与 `data.yaml`；`metadata` 只补充业务字段（目标名→上游路径）；满足终止动作；不能作为源 |

---

## 3. 下一步允许矩阵

### 3.1 图例

| 标记 | 含义 |
| --- | --- |
| `✅` | 允许：类型匹配，且没有额外顺序限制 |
| `✅*` | 允许，但输出类型继承上游（`same`）；需要结合上游类型判断 |
| `✅ᴹ` | 允许，但目标 `merge` 至少需要两个输入 |
| `✅ᴾ` | 允许，但 `presence` 必须由 `track` 的 `tracks` 输出馈入（多帧跟踪） |
| `✅ᴸ` | 允许，但 `line.once` 必须为 `false`（越线计数每次穿越） |
| `❌T` | 类型不匹配：目标不接受源端口的 `kind` |
| `❌S` | 连续观测/有序采样限制：`deferred` 后接 `track`/`continuous`，或 `conditional` 后接状态观测节点 |
| `❌F` | 流程入口（`frame`/`observe`）不能作为目标 |
| `❌N` | 该节点没有输出端口，不能作为源 |
| `❌C` | 形成循环：任何回边都会在拓扑排序时被拒绝；矩阵不逐格标注 |

> 矩阵描述的是“单条边”的类型/顺序兼容性。除 `merge` 外，目标节点有多条输入边时仍会报“只能连接一个输入，请先使用「分支汇合」(merge) 节点”；要汇合请使用 `merge`。`✅ᴹ` 只表示“目标为 `merge` 且类型兼容”。

### 3.2 矩阵（行=源节点，列=目标节点）

|源 \ 目标|frame|observe|motion|detect|detect_async|filter|object_gate|appear|track|crop|presence|area|line|direction|dwell|density|absence|interval|cooldown|count_gate|condition|merge|vlm|scene|lookup|knowledge|record|count|review|alarm|notify|sample|
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
|frame|❌F|❌F|✅|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|observe|❌F|❌F|✅|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|motion|❌F|❌F|✅|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|detect|❌F|❌F|❌T|✅|✅|✅|✅|✅|✅|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|detect_async|❌F|❌F|❌T|✅|✅|✅|✅|❌S|❌S|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|filter|❌F|❌F|❌T|✅|✅|✅|✅|✅|✅|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|object_gate|❌F|❌F|❌T|✅*|✅*|✅*|✅*|✅*|❌S|✅*|✅*|❌T|❌S|❌S|❌T|❌T|❌T|✅*|✅*|✅*|✅*|✅ᴹ|✅*|❌T|✅*|✅*|✅*|✅*|❌T|✅*|❌T|✅*|
|appear|❌F|❌F|❌T|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|❌T|✅*|✅*|❌T|❌T|❌T|✅*|✅*|✅*|✅*|✅ᴹ|✅*|❌T|✅*|✅*|✅*|✅*|❌T|✅*|❌T|✅*|
|track|❌F|❌F|❌T|✅|✅|❌T|✅|✅|❌T|✅|✅|❌T|✅|✅|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|crop|❌F|❌F|✅|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|presence|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|✅ᴾ|❌T|❌T|✅ᴾ|✅ᴾ|✅ᴾ|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|area|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|line|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅ᴸ|❌T|✅|❌T|✅|
|direction|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|dwell|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|density|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|absence|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|❌T|✅|❌T|✅|
|interval|❌F|❌F|✅*|✅*|✅*|✅*|✅*|✅*|❌S|✅*|✅*|❌S|❌S|❌S|❌S|❌S|❌S|✅*|✅*|✅*|✅*|✅ᴹ|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|
|cooldown|❌F|❌F|✅*|✅*|✅*|✅*|✅*|✅*|❌S|✅*|✅*|❌S|❌S|❌S|❌S|❌S|❌S|✅*|✅*|✅*|✅*|✅ᴹ|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|
|count_gate|❌F|❌F|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅ᴹ|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|
|condition|❌F|❌F|✅*|✅*|✅*|✅*|✅*|✅*|❌S|✅*|✅*|❌S|❌S|❌S|❌S|❌S|❌S|✅*|✅*|✅*|✅*|✅ᴹ|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|
|merge|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|vlm|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|scene|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|✅|✅|✅|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|lookup|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|knowledge|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|record|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|✅|✅|❌T|✅|
|count|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|✅|✅|✅|✅|✅|❌T|✅|❌T|✅|
|review|❌F|❌F|❌T|✅*|✅*|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅*|✅ᴹ|✅*|❌T|✅*|✅*|✅*|✅*|✅*|✅*|✅*|✅*|
|alarm|❌F|❌F|❌T|✅|✅|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌T|❌S|❌S|❌S|✅|✅ᴹ|✅|❌T|✅|✅|✅|✅|✅|✅|✅|✅|
|notify|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|
|sample|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|❌N|

### 3.3 矩阵解读示例

- `detect → track`：`✅`，因为 `track` 接受 `objects`。
- `track → line`：`✅`，因为 `line` 接受 `tracks`。
- `detect → presence`：`✅`，因为 `presence` 接受 `objects`；但 `presence` 后面接 `area` 会变成 `✅ᴾ` 的前提不满足（`presence` 由 `objects` 馈入），因此 `detect → presence → area` 实际会失败。正确写法是 `detect → track → presence → area`。
- `object_gate → track`：`❌S`，虽然 `object_gate` 可能输出 `objects`，但它是 `conditional` 源，`track` 需要连续观测。
- `detect_async → track`：`❌S`，异步边界后不能接 `track`。
- `vlm → interval`：`❌S`，`interval` 是 `continuous` 节点，不能放在异步节点之后。
- `record → notify`：`❌T`，`record` 输出 `event`，`notify` 只接受 `alarm`。
- `alarm → notify`：`✅`，`alarm` 输出 `alarm`，且 `alarm` 满足终止动作。
- `line → count`：`✅ᴸ`，前提是 `line.once=False`；如果 `line.once=True`，编译会报“越线计数需每次穿越计数，不能启用越线单次告警去重”。
- `interval → observe`：`❌F`，`observe` 是流程入口，不能有输入；入口检查先于类型检查。
- `notify`/`sample` 行全是 `❌N`：它们没有输出端口，不能作为源。

---

## 4. 校验规则清单

### 4.1 `compile_graph` 已经强制的规则

下表按 `graph.py` 的执行顺序列出。错误消息是代码原文（中文）。

| # | 规则 | 代码位置 | 错误消息 | strict |
| --- | --- | --- | --- | --- |
| 1 | 图必须是对象，顶层只能有 `schema`/`nodes`/`edges`，`schema=1` | `graph.py:466-469` | 流程需要节点列表和连线列表 | 否 |
| 2 | 节点数 ≤64、边数 ≤128、JSON ≤160000 字节 | `graph.py:470-471` | 流程大小超出限制 | 否 |
| 3 | 节点 id 合法且不重复 | `graph.py:477-478` | 节点标识无效或重复 | 否 |
| 4 | 节点 type 必须在 `NODES` 中 | `graph.py:479-480` | 未知节点类型 | 否 |
| 5 | `config` 只能是该节点声明的字段 | `graph.py:483-484` | `xxx` 存在未知参数 | 否 |
| 6 | 字段值按 kind 校验（数字范围、bool、select、tags、scenes、path、clock、mapping 等） | `graph.py:485-509`、`graph.py:383-459` | 各种字段错误 | 否（required 只在 strict） |
| 7 | 同一 geometry 槽位不能类型冲突 | `graph.py:494-497` | 布控参数 xxx 的几何类型冲突 | 否 |
| 8 | `input_map` 目标必须是已知字段且是 `_MAPPABLE`（text/textarea/key/path/value） | `graph.py:498-503` | `xxx` · 输入映射：未知参数 xxx / 不支持从上游字段映射 | 否 |
| 9 | 坐标必须是数字且 -20000..20000 | `graph.py:505-509` | `xxx` 坐标不合法 | 否 |
| 10 | `frame`+`observe` 合计最多 1 个 | `graph.py:511-514` | 流程只能包含一个视频输入或连续视频输入节点 | 是 |
| 11 | 至少一个 `frame`/`observe`/`interval` | `graph.py:515-516` | 流程至少需要一个视频输入、连续视频输入或定时触发入口 | 是 |
| 12 | 连线必须是对象，source/target 必须存在 | `graph.py:518-524` | 连线指向未知节点 | 否 |
| 13 | 输出端口必须存在 | `graph.py:525-526` | `{source}` 没有输出端口 `{output}` | 否 |
| 14 | `frame`/`observe` 不能作为目标 | `graph.py:527-529` | 「视频输入/连续视频输入」(xxx) 是流程入口，不能有输入 | 否 |
| 15 | 非 `merge` 目标最多一条输入边 | `graph.py:530-534` | 「xxx」 只能连接一个输入，请先使用「分支汇合」(merge) 节点 | 否 |
| 16 | 重复边 | `graph.py:535-536` | 连线重复 | 否 |
| 17 | 不能有循环 | `graph.py:551-552` | 流程不能包含循环 | 否 |
| 18 | 非根节点必须有输入（`frame`/`observe`/`interval` 除外） | `graph.py:559-560` | 「xxx」 未连接输入 | 是 |
| 19 | 非 `merge` 目标不能多输入 | `graph.py:561-562` | 「xxx」 有多个输入，请先使用「分支汇合」(merge) 节点 | 否 |
| 20 | `merge` 至少两个输入 | `graph.py:563-564` | 「分支汇合」(xxx) 至少需要两个输入，把两路以上分支汇合后再继续 | 是 |
| 21 | 输入类型必须被目标接受 | `graph.py:565-582` | 节点 {source}（{label}）的端口 {port}（{port_label}，输出类型 {kind}（{中文}））不能接入 {ident}（{label}）：该节点只接受 {expected}；可带 notify/review/scene 提示和“可改接”示例 | 是 |
| 22 | `deferred` 后不能接 `continuous` 或 `track` | `graph.py:583-587` | 「xxx」 需要有序采样，请放在异步节点之前 | 否 |
| 23 | `conditional` 后不能接 `dwell`/`absence`/`density`/`area`/`track`/`line`/`direction` | `graph.py:590-594` | 「xxx」 需要连续观测，不能接在抽样或条件过滤之后 | 是 |
| 24 | `vlm.fields_out` 必须是合法英文标识 | `graph.py:595-596` | 「xxx」 提取字段须使用英文标识 | 是 |
| 25 | `dwell`/`absence`/`density`/`area` 的 `presence` 必须由 `track` 馈入 | `graph.py:597-600` | 「xxx」 需要多帧跟踪后的区域在场数据 | 是 |
| 26 | `area.scope=track` 的 `presence` 必须由 `track` 馈入 | `graph.py:601-604` | 「xxx」 的逐目标去重需要多帧跟踪 | 是 |
| 27 | 至少一个终止动作（`record`/`count`/`alarm`/`sample` 或扩展 terminal，与是否有连线无关） | `graph.py:607-609` | 流程至少需要一个记录、计数、告警或采样动作 | 是 |
| 28 | `line.once=True` 时下游不能接 `count` | `graph.py:611-616` | 越线计数需每次穿越计数，不能启用越线单次告警去重 | 是 |

补充：`check_overrides`（`graph.py:750-770`）在绑定/运行时校验布控级覆盖参数：

- 只允许 `OVERRIDE_KEYS`：`min_score`、`seconds`、`grace`、`iou`、`count`、`tolerance`、`displacement`、`angle`、`direction`、`once`；
- 覆盖参数必须至少被一个节点使用；
- 值必须符合对应字段的 kind/范围。

### 4.2 发布时的额外校验（不是 `compile_graph`）

发布/激活/绑定时还会走 `publish_problems` 和 `resolve_resources`（`service.py:166-187`、`service.py:62-116`）：

- `detect`/`detect_async` 的 `labels` 必须非空；
- `vlm` 的 `mode` 与 `scenes`/`fields_out`/`prompt` 必须匹配：
  - `judge` 必须有 `scenes`；
  - `understand` 必须有 `fields_out` 或 `prompt`；
  - `both` 必须同时有 `scenes` 和 `fields_out`；
  - `auto` 至少要有 `prompt`/`scenes`/`fields_out` 之一；
- 选择的检测模型、大模型、连接器、数据集、知识库集合必须存在且启用；
- 连接器地址必须通过部署白名单；
- 检测模型必须包含所选 `labels`；
- 检测模型权重文件必须存在（`version_problems`）。

这些规则在保存草稿时不会全部执行；发布前会要求补齐。

### 4.3 建议补充的规则（只写建议，不改代码）

以下规则目前**没有**在 `compile_graph` 中强制，建议后续补充（按价值排序）：

1. **多个 `interval` 根的去重提示**：`interval` 允许出现多个，但多个定时根会各自放行帧，容易出现重复采样/重复告警；建议保存时提示合并为一条定时链（入口检查已经能拦住 `xxx → observe`，`observe` 只能作为根）。
2. **`presence` 必须在编译期强制由 `track` 馈入**：现在只有下游 `area`/`dwell`/`density`/`absence` 才检查；`presence → record` 仍然允许，容易产生“没有轨迹编号”的在场结果。
3. **`detect_async` 必须有 `crop` 祖先**：目前只有调试警告；没有裁剪时会在整帧运行二级检测，浪费算力且语义不对。
4. **`detect`/`detect_async` 的 `labels` 在编译期非空**：目前发布时才检查，草稿可以保存空类别，运行时走 `error` 端口。
5. **`notify` 必须有 `alarm` 上游**：类型系统已经强制 `alarm`，但可以进一步要求“每个 `alarm` 至少有一个 `notify` 或 `review` 落点”，避免告警只入库不通知。
6. **`alarm.require_review=True` 时建议有 `review` 节点**：目前 `require_review` 只影响事件状态，不强制流程里有 `review`。
7. **`sample` 必须有 `dataset`**：检测框会从 `objects`/`predictions` 自动带过来并生成 YOLO 标签；`metadata` 为空时只缺少业务字段，调试会提示。
8. **`count` 的 `forward`/`reverse` 都为 0 时给出警告**：不会触发 `threshold`，只能用于统计。
9. **`interval.mode=daily` 且 `at` 为空时给出警告**：`at` 为空时永远不会触发。
10. **悬空分支/不可达终止动作警告**：目前只要求“全图至少一个终止动作”，不检查每条分支是否最终能到终止动作；建议对“有输出但下游没有任何终止动作”的分支给出警告。
11. **`merge.mode=all` 的跨 scope 警告**：`all` 按 `packet.scope` 分组；如果两路来自不同轨迹/裁剪目标，可能永远等不到同一 scope。建议在编译期或调试期提示。
12. **重复/等价告警去重建议**：对 `area`/`line`/`dwell` 等高频事实，建议默认要求 `cooldown` 或 `count_gate`，避免刷屏。

---

## 5. 端到端示例

### 5.1 办公室禁烟复核

对应预设 `office_smoking`（`presets.py:142-160`）。

**节点**

| id | type | 关键配置 |
| --- | --- | --- |
| `camera` | `frame` | 无 |
| `person` | `detect` | `labels=["person"]`；`model` 需选择 |
| `tracker` | `track` | 默认 `iou=0.3`、`missed=8` |
| `crops` | `crop` | `limit=4` |
| `smoke_model` | `detect_async` | `labels=["smoking"]`；`model` 需选择 |
| `candidates` | `object_gate` | 无 |
| `vision` | `vlm` | `mode="judge"`；`prompt` 说明只看手部/口部可见证据；`scenes=[{"key":"smoking","prompt":"画面中的人是否正在吸烟？仅手持烟盒不算。"}]`；`model` 需选择 |
| `smoking_scene` | `scene` | `key="smoking"`；`min_score=0.7` |
| `alarm` | `alarm` | `kind="office_smoking"`；`title="办公室吸烟"`；`require_review=False` |
| `notify` | `notify` | `policy` 默认 `confirmed` |
| `sample` | `sample` | `reason="办公室吸烟复核命中"`；`dataset` 需选择 |

**连线**

```text
camera.out → person
person.out → tracker
tracker.out → crops
crops.out → smoke_model
smoke_model.out → candidates
candidates.yes → vision
vision.out → smoking_scene
smoking_scene.hit → alarm
alarm.out → notify
alarm.out → sample
```

**为什么能编译**

- `frame` 是唯一视频根；`detect` 接受 `ALL`；`track` 接受 `objects`；`crop` 接受 `tracks`；`detect_async` 接受 `ALL`；`object_gate` 接受 `objects`；`vlm` 接受 `ALL`；`scene` 接受 `data`；`alarm` 接受 `ALL`；`notify` 接受 `alarm`；`sample` 接受 `ALL`。
- `detect_async` 是异步边界；它后面的 `candidates`、`vision`、`smoking_scene`、`alarm`、`notify`、`sample` 都在异步段。`track`/`crop` 在异步边界之前，没有被 `❌S` 拦截。
- `alarm` 是终止动作；`sample` 也是终止动作。
- `candidates.yes` 只放行有二级检测目标的帧，避免每帧都调用 VLM。

**运行注意**

- 必须在布控页画好 `presence`/`area` 等槽位（本预设没有区域节点，不需要）。
- `detect_async` 默认 `image="input"`，会使用 `crop` 产生的逐人裁剪图；如果没有 `crop` 祖先，会在整帧运行（调试警告）。
- `sample.dataset` 必填；没有选择数据集时发布前会要求补齐。
- `alarm.require_review=False` 时，`notify` 默认 `confirmed` 策略可以在事件确认后立即通知；如果改成 `True`，事件会先进入 `pending`，需要人工复核后才通知。
- 如果 VLM 失败，`vision.error` 没有接任何节点，这条分支会停止；需要兜底时可以接 `record` 或 `review`。

### 5.2 抱箱出库核验（YOLO + VLM + 第三方查询）

对应预设 `warehouse`（`presets.py:180-193`）。

**节点**

| id | type | 关键配置 |
| --- | --- | --- |
| `camera` | `frame` | 无 |
| `detector` | `detect` | `labels=["person"]`；`model` 需选择 |
| `tracker` | `track` | 默认 |
| `exit` | `line` | `direction="forward"`；`line` 需画线 |
| `vision` | `vlm` | `mode="both"`；`prompt="只识别实际可见的箱码。看不清填 null，不猜测。"`；`scenes=[{"key":"carrying","prompt":"目标是否抱着纸箱出门？"}]`；`fields_out=["box_code"]`；`model` 需选择 |
| `carrying` | `scene` | `key="carrying"` |
| `orders` | `lookup` | `connector` 需选择；`query="box_code"`；`path="vision.fields.box_code"`；`flag="valid"`；`select=["order_id"]` |
| `verified` | `record` | `kind="dispatch"`；`title="有效出库单"`；`status="confirmed"` |
| `alarm` | `alarm` | `kind="dispatch_missing"`；`title="没有有效出库单"`；`require_review=True` |
| `notify` | `notify` | 默认 `confirmed` |
| `merge` | `merge` | `mode="any"` |
| `pending` | `record` | `kind="dispatch_pending"`；`title="出库待核验"`；`status="pending"` |

**连线**

```text
camera.out → detector
detector.out → tracker
tracker.out → exit
exit.out → vision
vision.out → carrying
carrying.hit → orders
orders.found → verified
orders.missing → alarm
alarm.out → notify
orders.unknown → merge
vision.error → merge
carrying.unknown → merge
merge.out → pending
```

**为什么能编译**

- `track → line`：`track` 输出 `tracks`，`line` 接受 `tracks`。
- `line → vlm`：`line` 输出 `fact`，`vlm` 接受 `ALL`。
- `vlm → scene`：`vlm` 输出 `data`，`scene` 接受 `data`。
- `scene.hit → lookup`：`scene` 输出 `data`，`lookup` 接受 `ALL`。
- `lookup.found → record`、`lookup.missing → alarm`、`lookup.unknown → merge`：`lookup` 输出 `data`，这些目标都接受。
- `alarm.out → notify`：`alarm` 输出 `alarm`，`notify` 接受 `alarm`。
- `merge` 有三个输入（`orders.unknown`、`vision.error`、`carrying.unknown`），满足“至少两个输入”；`merge` 输出 `data`，`record` 接受 `ALL`。
- 所有异步段节点（`vlm`、`scene`、`lookup`、`record`、`alarm`、`notify`，以及 `merge` 下游的 `pending`）都在异步段；`line`/`track` 在异步边界之前，满足有序采样。
- `verified`、`alarm`、`pending` 都是终止动作。

**运行注意**

- 必须画 `line` 槽位（警戒线）；`exit.direction="forward"` 只统计正向越线。
- VLM `mode="both"` 必须同时有 `scenes` 和 `fields_out`，否则发布时会报“理解 + 判定，但缺少场景或字段”。
- `lookup.path` 读取 `vision.fields.box_code`；如果 VLM 没有读到箱码（`null`）或值非法，会走 `unknown`，最终进入 `pending` 记录。
- `lookup.connector` 必须是已启用且地址在白名单的只读 GET 连接器。
- `alarm.require_review=True` 时，缺单告警会先进入待复核；`notify` 默认 `confirmed` 策略会等待复核确认后发送。
- `carrying.miss` 没有接任何节点：未命中“抱箱”场景时分支停止，这是预设的预期行为；如果业务需要记录未命中，可以接 `record`。
- `merge.mode="any"` 只要求任一不确定分支到达；如果希望“VLM 异常 + 查询异常 + 场景未知同时到齐才记录”，改成 `all`，并注意三路的 `packet.scope` 必须一致。

### 5.3 视频触发 + 定时巡检双触发汇合

对应预设 `dual_trigger`（`presets.py:111-126`）。

**节点**

| id | type | 关键配置 |
| --- | --- | --- |
| `camera` | `frame` | 无 |
| `person` | `detect` | `labels=["person"]`；`model` 需选择 |
| `present` | `appear` | `grace=5` |
| `timer` | `interval` | `mode="interval"`；`seconds=600` |
| `join` | `merge` | `mode="any"` |
| `vision` | `vlm` | `mode="judge"`；`prompt` 说明画面可能来自事件触发或定时巡检；`scenes=[{"key":"issue","prompt":"画面中是否存在需要处置的异常（违规、危险或通道堵塞）？"}]`；`model` 需选择 |
| `scene` | `scene` | `key="issue"`；`min_score=0.7` |
| `record` | `record` | `kind="event_or_patrol"`；`title="事件／巡检命中"`；`status="observed"`；`evidence=True` |

**连线**

```text
camera.out → person
person.out → present
present.out → join
timer.out → join
join.out → vision
vision.out → scene
scene.hit → record
```

**为什么能编译**

- 两个根：`camera`（`frame`）和 `timer`（`interval`）；`frame` + `observe` 合计 1 个，满足约束。
- `person.out` 是 `objects`，`present` 接受 `objects`/`tracks`；`present.out` 继承 `objects`。
- `timer` 作为根输出 `None`；`merge` 接受 `ALL`，且 `merge` 至少两个输入，满足。
- `merge.out` 是 `data`，`vlm` 接受 `ALL`；`vlm.out` 是 `data`，`scene` 接受 `data`；`scene.hit` 是 `data`，`record` 接受 `ALL`。
- `appear` 和 `interval` 都是 `continuous`，但它们在 `merge` 之前，不在异步边界之后；`vlm` 之后没有接 `track`/`continuous`。
- `record` 是终止动作，满足。

**运行注意**

- `merge.mode="any"`：事件触发（首次出现人）或定时触发（每 600 秒）任一到达都会调用 VLM；`branches` 字段可以区分这一帧来自哪一路。
- 如果同一帧两路都到，`branches` 会包含两路；如果只想看“同时到齐”，改成 `mode="all"`。注意 `all` 按 `packet.scope` 分组：本预设中 `present` 和 `timer` 的 `scope` 都是空串，所以可以合并；如果上游有 `crop` 导致 `scope` 变成不同 `track_id`，`all` 可能永远等不到同一组。
- `appear.grace=5`：目标持续存在期间不会重复触发；离开 5 秒后重新武装。
- `interval.mode="interval"` 从分析启动开始计时；`daily` 模式按服务器本地时间在 `at` 指定的 `HH:MM` 放行，每次只补发一次，不堆积；错过超过 10 分钟不消费。
- 调试时可以用 `force_timers=True` 忽略时间表，验证定时分支。
- 如果希望两条链完全独立（各自记录、互不汇合），使用预设 `event_timer`（`presets.py:79-101`）：视频链和定时链各自有终止动作，不需要 `merge`。

---

## 6. 常见错误与排查

### 6.1 编译/发布错误

| 现象 | 典型错误消息 | 原因 | 修复 |
| --- | --- | --- | --- |
| 把 `objects` 接到需要 `presence` 的节点 | `节点 detect（目标检测 YOLO）的端口 out（目标框，输出类型 objects（目标框））不能接入 area（区域入侵）：该节点只接受 presence（区域在场）` | `area`/`dwell`/`density`/`absence` 只接受 `presence`；`detect` 输出 `objects` | 先 `detect → track → presence → area/dwell/...` |
| 把 `presence` 接在 `detect` 后面再接 `area` | `「区域入侵」(area) 需要多帧跟踪后的区域在场数据` | `presence` 必须由 `track` 的 `tracks` 馈入 | 改成 `detect → track → presence → area` |
| 把 `track` 放在 `motion` 后面 | `track 需要连续观测，不能接在抽样或条件过滤之后` | `motion` 是 `conditional` 源，只放行变化帧 | 不要用 `motion` 过滤需要跟踪的链；直接 `frame → detect → track`。如果只想省算力，可把 `motion` 放在不依赖跟踪的分支 |
| 把 `track` 放在 `object_gate`/`condition`/`interval`/`cooldown` 后面 | `track 需要连续观测，不能接在抽样或条件过滤之后` | 这些节点只放行部分帧，破坏有序采样 | 把 `track` 放在这些门之前；门之后只接不依赖连续帧的节点 |
| 把 `line`/`direction`/`dwell`/`density`/`absence`/`area` 放在 `motion`/`object_gate`/`condition`/`interval`/`cooldown` 后 | `xxx 需要连续观测，不能接在抽样或条件过滤之后` | 同上，状态观测节点需要连续帧 | 调整顺序：先 `track`/`presence`，再做条件/定时 |
| 异步节点后接 `track` | `track 需要有序采样，请放在异步节点之前` | `detect_async`/`vlm`/`record` 等是 `deferred`，异步段没有有序帧 | 把 `track` 放在异步节点之前；异步段只做无状态/动作 |
| 异步节点后接 `interval`/`cooldown`/`count_gate`/`appear`/`area` 等连续节点 | `xxx 需要有序采样，请放在异步节点之前` | 同上，`continuous=True` | 把连续节点放在异步边界之前 |
| `notify` 没接 `alarm` | `notify 接入的数据类型不匹配` | `notify` 只接受 `alarm`；`record` 输出 `event` | 用 `alarm.out → notify`；如果只有 `record`，先 `alarm` 或改接 `review`/`record` |
| 没有终止动作 | `流程至少需要一个记录、计数、告警或采样动作` | 只有 `detect`/`track`/`line` 等分析节点，没有 `record`/`count`/`alarm`/`sample` | 在分支末尾加 `record`/`count`/`alarm`/`sample`；`notify`/`review` 不算 |
| 两条分支直接接到同一个普通节点 | `「xxx」 只能连接一个输入，请先使用「分支汇合」(merge) 节点` | 非 `merge` 目标只允许一条输入边 | 加 `merge`，把两路接到 `merge`，再 `merge.out → 下游` |
| `merge` 只有一个输入 | `「分支汇合」(xxx) 至少需要两个输入，把两路以上分支汇合后再继续` | `merge` 严格模式要求 ≥2 输入 | 再接一路；如果只有一路，直接连下游，不要用 `merge` |
| `frame` 作为目标 | `「视频输入」(xxx) 是流程入口，不能有输入` | `frame` 只能作为根，不能作为目标 | 不能把线连回 `frame`；需要汇合用 `merge` |
| 普通节点连到 `observe` | `「连续视频输入」(xxx) 是流程入口，不能有输入` | `observe` 只能作为根，不能有输入 | `observe` 只作为根；从 `frame`/`interval` 开始 |
| 形成循环 | `流程不能包含循环` | 回边（例如 `detect → track → detect`） | 删除回边；需要反馈/重试时不能用 DAG 表达 |
| `line.once=True` 接 `count` | `越线计数需每次穿越计数，不能启用越线单次告警去重` | `once` 会去重，`count` 需要每次穿越 | 把 `line.once` 改成 `False` |
| 未知参数 | `xxx 存在未知参数` | `config` 里多了节点没有的字段 | 删除未知字段；以 `NODES` 的 `fields` 为准 |
| 未知节点类型 | `未知节点类型` | 节点 `type` 拼写错误或使用了不存在的节点 | 使用本文/`NODES` 中的精确 type |
| 节点 id 非法/重复 | `节点标识无效或重复` | id 为空、含非法字符或重复 | 使用英文字母/数字/下划线/连字符，且唯一 |
| 图太大 | `流程大小超出限制` | 节点 >64、边 >128 或 JSON >160000 字节 | 拆分流程或精简配置 |

### 6.2 运行时“能编译但不出结果”

| 现象 | 原因 | 排查 |
| --- | --- | --- |
| `presence`/`area`/`line`/`direction` 一直没结果 | 布控槽位没有画 | 看 `missing_slots`；在「AI 布控」里画区域/线 |
| `detect` 走 `error` 端口 | 没有选择 `labels` 或模型不可用 | 选择检测类别；检查模型是否启用/权重存在；看 `error.status`（如 `labels_required`） |
| `vlm` 走 `error` 端口 | 模型或图片不可用 | 检查 `model` 是否启用、`image` 来源、裁剪是否有有效像素 |
| `lookup` 总是 `unknown` | 箱码为空/超长、连接器停用、地址不在白名单、外部接口异常 | 看 `lookup.reason`；确认 `path` 字段有值；检查连接器 |
| `knowledge` 总是 `empty` | 检索词为空或知识库没有匹配 | 配置 `query` 或 `path`；检查 `collection` 是否有启用文档 |
| `scene` 总是 `unknown` | 没有场景结果、分数低于 `min_score` 或 VLM 返回无法判定 | 检查 `vlm.mode` 是否为 `judge`/`both`；检查 `scenes` 的 `key` 是否一致；调低 `min_score` 需谨慎 |
| `appear` 不触发 | 目标一直存在，未超过 `grace`；或 `objects` 为空 | 看 `grace`；确认上游 `detect` 有目标；`appear` 只在首次出现放行 |
| `cooldown` 把事件全挡了 | `seconds` 太大或 `scope` 不符合预期 | 调小 `seconds`；`scope=target` 时确认 `packet.scope` 有轨迹 id |
| `count_gate` 只出一次 | 设计如此，同一轨迹只放行一次 | 需要每次计数时不要用 `count_gate` |
| `count.threshold` 不输出 | `forward`/`reverse` 都为 0，或未跨阈值 | 设置阈值；`threshold` 只在跨阈值那一帧输出 |
| `notify` 不发送 | 事件没有关联 `alarm`，或 `policy=reviewed` 还在等人工确认 | 用 `alarm.out → notify`；检查事件 `review_status`/`notify_policy` |
| `sample` 没有样本 | 没有 raw image、`dataset` 未选、或同一 `packet.key` 已创建 | 检查 `dataset`；确认 `needs_image` 为真；新样本会自动写入 `images/`、`labels/`、`metadata/`，历史样本可在训练样本页点「补写历史样本」 |
| `merge.all` 一直不输出 | 两路 `packet.scope` 不同，永远不在同一组 | 改用 `any`，或让两路在 `merge` 前统一 `scope`（例如都经过同一个 `track`/`crop`） |
| 定时分支不触发 | `mode=daily` 的 `at` 为空/格式错；或当前时间不在 10 分钟宽限内 | 检查 `at`（`HH:MM`，逗号分隔）；用调试 `force_timers=True` 验证 |
| 画面变化分支不触发 | `motion.sensitivity` 太高；或第一帧还没有上一帧 | 调低 `sensitivity`；`motion` 第一帧默认放行，后续才比较 |

### 6.3 快速自检清单

发布前按顺序检查：

- [ ] 是否有且仅有一个 `frame`/`observe`（或至少一个 `interval`）？
- [ ] 是否至少有一个 `record`/`count`/`alarm`/`sample` 终止动作？
- [ ] 每个非根节点是否都有输入？
- [ ] 每个 `merge` 是否至少两个输入？
- [ ] 是否有两条线直接接到同一个非 `merge` 节点？
- [ ] 是否有循环？
- [ ] 每条边的源端口类型是否被目标接受？（查第 3 节矩阵）
- [ ] 是否有 `deferred` 节点后接 `track`/`continuous`？
- [ ] 是否有 `motion`/`object_gate`/`condition`/`interval`/`cooldown` 后接 `track`/`line`/`direction`/`area`/`dwell`/`density`/`absence`？
- [ ] `presence` 是否由 `track` 的 `tracks` 馈入？
- [ ] `line.once=True` 时下游是否还有 `count`？
- [ ] `notify` 是否由 `alarm` 馈入？
- [ ] 区域/线槽位是否已经画好？
- [ ] 检测模型/大模型/连接器/数据集/知识库是否已选择并启用？
- [ ] `detect`/`detect_async` 的 `labels` 是否非空且属于模型类别？
- [ ] `vlm.mode` 与 `scenes`/`fields_out`/`prompt` 是否匹配？
- [ ] 是否有悬空分支（有输出但没有任何终止动作）？

---

## 7. 端口类型与生产者/消费者速查

| 类型 | 主要生产者 | 主要消费者 | 说明 |
| --- | --- | --- | --- |
| `image` | `frame`、`observe`、`motion.changed/still`、`crop` | `motion`、`detect`、`detect_async`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` | 当前帧或裁剪图；`crop` 会带 `crop`/`subject` |
| `objects` | `detect.out`、`detect_async.out`、`filter.out` | `detect`、`detect_async`、`filter`、`object_gate`、`appear`、`track`、`crop`、`presence`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` | 目标框列表；`track` 之后才有 `track_id` |
| `tracks` | `track.out` | `detect`、`detect_async`、`object_gate`、`appear`、`crop`、`presence`、`line`、`direction`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` | 带 `track_id` 的目标；越线/滞留/计数去重依赖它 |
| `presence` | `presence.out` | `detect`、`detect_async`、`area`、`dwell`、`density`、`absence`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` | 区域内目标；必须由 `track` 馈入才能接 `area`/`dwell`/`density`/`absence` |
| `fact` | `area.out`、`line.out`、`direction.out`、`dwell.out`、`density.out`、`absence.out` | `detect`、`detect_async`、`crop`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample` | 业务事实（`kind`/`track_id`/`direction`/`seconds`/`count` 等） |
| `data` | `merge.out`、`vlm.out`、`scene.hit/miss/unknown`、`lookup.found/missing/unknown`、`knowledge.out/empty`、`count.out/threshold`、`detect.error`、`detect_async.error`、`vlm.error` | `scene`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample`、`detect`、`detect_async` | 通用结构化数据；`scene` 只接受 `data` |
| `event` | `record.out` | `review`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample`、`detect`、`detect_async` | 业务事件；不能接 `notify` |
| `alarm` | `alarm.out` | `notify`、`review`、`interval`、`cooldown`、`count_gate`、`condition`、`merge`、`vlm`、`lookup`、`knowledge`、`record`、`count`、`alarm`、`sample`、`detect`、`detect_async` | 告警；`notify` 只接受它 |

---

## 8. 附：`input_map` 与模板

每个节点自动带一个 `input_map` 字段（`graph.py:19-27`），用于把上游数据包里的字段映射到当前节点配置：

```json
{
  "input_map": {
    "title": "vision.fields.box_code",
    "kind": "vision.fields.ticket_type"
  }
}
```

- 目标键必须是当前节点声明过的字段；
- 目标字段的 `kind` 必须在 `_MAPPABLE` 中：`text`、`textarea`、`key`、`path`、`value`；
- 不支持映射到 `model`、`vlm`、`connector`、`dataset`、`ref`、`tags`、`bool` 等字段；
- 字符串字段还支持 `{{path.to.field}}` 模板；缺失字段会替换为空字符串，并在调试里给出“上游字段未命中”警告（`engine.py:47-93`、`debug.py:303-304`）；
- `metadata` 字段本身是映射（目标名→上游路径），不会被模板递归展开（`engine.py:84-85`）。

---

## 9. 一句话总结

**先定触发根，再保证帧序（`track`/`continuous` 在前，异步动作在后），所有汇合走 `merge`，所有分支最终落到 `record`/`count`/`alarm`/`sample`，然后用第 3 节矩阵核对每条边的类型。**
