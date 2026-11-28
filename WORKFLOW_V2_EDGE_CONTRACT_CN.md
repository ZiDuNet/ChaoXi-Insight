# CosmoEdge 前端兼容层契约

目标：把 cosmo-edge 的 `arrangeDetail`（画布 + 检测区域 + 参数设置 + 运行策略）原样搬进本项目，
由 Django 提供兼容 API。前端不直接读本项目的节点表，只认下面这套结构。

## 1. 接口

统一入口：`/workflow/edge/api?action=<name>`，GET 读、POST 写。

响应包（与 cosmo-edge 一致）：

```json
{"resCode": 1, "resMsg": [], "resData": {}}
```

失败：`resCode: 0`，`resMsg: [{"msgCode": "...", "msgText": "中文原因"}]`，HTTP 仍为 200。

权限：会话登录 + `is_staff`。POST 走 Django CSRF。

| action | 入参 | 返回 |
| --- | --- | --- |
| `atomicActionList` | `actionUsage=1` | `{list: [Action]}` 节点目录 |
| `atomicModelList` | `actionId` | `{list: [Model]}` 可选模型 |
| `algorithmLayoutList` | `algorithmUsage` | `{list: [{id, name}]}` 流程列表 |
| `algorithmLayoutDetail` | `id` | `AlgorithmData` |
| `saveAlgorithmLayout` | `AlgorithmData` | `{id}` |
| `getChannelList` | — | `{list: [Channel]}` 摄像头 |
| `syncAlgParamToTaskConfig` | `ids` | `{}`（本项目为发布动作） |
| `exportSingleAlg` | `id` | `{url}` 静态文件下载 |
| `queryAudioFile` / `queryAudioDevice` | — | `{list: []}` 占位 |

## 2. 数据结构

### Action

```json
{
  "id": "detect",
  "actionName": "目标检测",
  "actionUsage": 1,
  "actionType": 1,
  "businessCategory": "1",
  "remark": "一句话说明",
  "inputParamConfig": "[Param, ...]"
}
```

`inputParamConfig` 是 **JSON 字符串**，元素：

```json
{
  "key": "model", "name": "检测模型", "type": "modelSelect_detector",
  "defaultValue": "", "description": "字段说明", "failedTip": "请选择",
  "level": "1", "regexpr": "", "dependsOn": {"key": "rule", "value": "intrusion"},
  "options": [{"name": "区域入侵", "value": "intrusion"}]
}
```

- `level`: `1` 常用，`2` 高级（前端折叠）。
- `dependsOn`: 只有该字段等于 value 时才显示。
- `type` 取值：`text` `textarea` `number` `select` `switch` `radio` `labelsSelect`
  `modelSelect_detector` `modelSelect_qwen3vl` `trackSelect` `visualQuestions`。

### AlgorithmData

```json
{
  "algorithmCode": "12",
  "algorithmId": "12",
  "algorithmName": "东门区域入侵",
  "algorithmUsage": "1",
  "algorithmCategory": "",
  "remark": "",
  "algorithmProcessdata": "[FlowItem, ...]",
  "algorithmMetadata": "{\"params\": [Param], \"region\": {\"heads\": [...]}, \"regionType\": \"hexagon\", \"scheduleSupport\": true}",
  "atomicList": "[]"
}
```

`algorithmProcessdata` 是 **JSON 字符串**，数组元素：

```json
{
  "flowActionId": "n-detect",
  "preFlowActionId": "-1",
  "actionId": "detect",
  "actionName": "目标检测",
  "configObject": {
    "params": [{"key": "model", "value": "3"}, {"key": "labels", "value": "person"}],
    "webConfig": {"labelList": [], "labelFilterList": [], "metaDataParams": [], "atomic": {}}
  }
}
```

一条 item 表示一条边 `preFlowActionId → flowActionId`；分叉就是多条 item 共用同一个 `preFlowActionId`。
起点固定 `-1`。

### Channel

```json
{"id": 3, "name": "东门-01", "streamUrl": "rtsp://...", "status": "online", "enabled": true}
```

## 3. 本项目的映射

### 节点

面板 9 个节点一一对应 `Action.id`：
`motion` `detect` `zone_rule` `vlm` `condition` `lookup` `knowledge` `count` `output`。

| 本项目 kind | 兼容层 type |
| --- | --- |
| `text` / `key` | `text` |
| `textarea` | `textarea` |
| `number` / `int` | `number` |
| `bool` | `switch`（值 `"0"` / `"1"`） |
| `select` | `select` |
| `tags` | `labelsSelect` |
| `model`（detect） | `modelSelect_detector` |
| `vlm` | `modelSelect_qwen3vl` |
| `ref`（region/line） | `select`，选项来自 `algorithmMetadata.region.heads` |
| `scenes` | `visualQuestions` |
| `mapping` | 不下发 |

字段值统一转字符串。`bool` 用 `"1"/"0"`，数组用逗号分隔。

### 流程

- 读：`Workflow.draft`（无 draft 用 `active_version.graph`）→ `algorithmProcessdata`。
- 写：`algorithmProcessdata` → 本项目 `{"nodes": [...], "edges": [...]}`，写回 `Workflow.draft`。
- 节点 ID 原样保留；`compile_only` 节点（`zone_rule`/`output`）保存原样，编译时展开。
- `algorithmMetadata.params` 存到 `Workflow.draft["params"]`，发布时进入版本。

### 区域与运行策略

- 画布上的"检测区域"页签只编辑 **区域槽位定义**（名称、类型），不下发具体多边形。
- 具体多边形仍然在布控时按摄像头绘制，存 `WorkflowBinding.geometry`。
- 运行策略（时段、采样、渠道）同样属于布控，兼容层只返回默认值。

## 4. 验收

1. 打开 `/workflow/editor?id=<workflow>` 看到 cosmo-edge 同一套画布、节点面板、右侧检查器。
2. 插入/删除/拖动节点、编辑参数、切换四个页签，保存后刷新不丢。
3. 保存出来的 graph 能被 `compile_graph()` 编译，并能发布、布控、跑调试。
4. 旧编辑器 `/workflow/index?panel=editor` 仍可用。
