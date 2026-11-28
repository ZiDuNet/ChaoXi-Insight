"""Declarative node contracts shared by the editor, compiler and runtime."""

from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import blake2b
import json
import math
import re


class GraphError(ValueError):
    """A user-actionable graph problem, optionally bound to a node id."""

    def __init__(self, message, node=None):
        super().__init__(message)
        self.node = node


def field(label, kind, default=None, **options):
    return dict(label=label, kind=kind, default=default, **options)


def node(label, group, accepted, outputs, *, deferred=False, continuous=False,
         compile_only=False, **fields):
    mapped = {"input_map": field("输入映射", "mapping", {})}
    mapped.update(fields)
    return dict(label=label, group=group, input_types=accepted, outputs=outputs, fields=mapped,
                deferred=deferred, continuous=continuous, compile_only=compile_only)


LABELS = field("目标类别", "tags", [])
YOLO_LABELS = field("目标类别", "tags", [], max_items=512)
POLYGON = field("布控区域槽位", "ref", "region", geometry="polygon", required=True)
LINE = field("警戒线槽位", "ref", "line", geometry="line", required=True)
SECONDS = field("持续秒数", "number", 10, min=0.1, max=86400)
DIRECTION = field("方向", "select", "both", choices={"both": "双向", "forward": "正向", "reverse": "反向"})
ALL = ("image", "objects", "tracks", "presence", "fact", "data", "event", "alarm")

# V2 面板只暴露这 9 个业务节点。旧节点仍保留在 ``NODES`` 里并可继续运行，
# 只是不再出现在左侧节点面板。
PALETTE_NODES = ("motion", "detect", "zone_rule", "vlm", "condition",
                 "lookup", "knowledge", "count", "output")

# 这两个节点只存在于编辑/保存阶段，``compile_graph`` 会把它们改写成运行时
# 真正认识的旧节点，因此不需要引擎 handler。
COMPILE_ONLY_NODES = {"zone_rule", "output"}

# Human-readable names for every data type.  The editor renders these next to
# ports so users know what a connection actually carries.
INPUT_HELP = {
    "image": "图像",
    "objects": "目标框",
    "tracks": "轨迹",
    "presence": "区域在场",
    "fact": "事实",
    "data": "结构化数据",
    "event": "业务事件",
    "alarm": "告警",
}

# Per-target guidance appended to type-mismatch errors for nodes whose contract
# is intentionally narrow.
_INPUT_HINTS = {
    "notify": "发送通知只接受「告警」(alarm) 输入，请先接一个「生成告警」(alarm) 节点",
    "review": "提交人工复核只接受「业务事件」(event) 或「告警」(alarm) 输入",
    "scene": "场景分流只接受「结构化数据」(data) 输入，请先接视觉大模型（vlm）或分支汇合（merge）",
}

NODES = {
    # ---- 业务节点：一个节点就是一个完整业务场景，内部自动做跟踪/区域/规则 ----
    # 普通用户只需要「目标检测 → 区域入侵 → 视觉大模型 → 告警」，
    # 不需要手动接多帧跟踪、区域在场这些实现细节。
    "intrusion": node("区域入侵", "业务", ("objects", "tracks"), {"out": "fact"}, continuous=True,
                      region=POLYGON, labels=LABELS,
                      scope=field("去重方式", "select", "region", choices={"region": "区域占用", "track": "逐目标"}),
                      grace=field("清空确认秒数", "number", 2, min=0, max=3600),
                      iou=field("匹配 IoU", "number", 0.3, min=0.01, max=0.99),
                      missed=field("允许漏检帧数", "int", 8, min=1, max=120)),
    "zone_density": node("人员密度", "业务", ("objects", "tracks"), {"out": "fact"}, continuous=True,
                         region=POLYGON, labels=LABELS,
                         count=field("人数阈值", "int", 5, min=1, max=10000),
                         iou=field("匹配 IoU", "number", 0.3, min=0.01, max=0.99),
                         missed=field("允许漏检帧数", "int", 8, min=1, max=120)),
    "zone_dwell": node("人员滞留", "业务", ("objects", "tracks"), {"out": "fact"}, continuous=True,
                       region=POLYGON, labels=LABELS,
                       seconds=field("滞留秒数", "number", 60, min=0.1, max=86400),
                       iou=field("匹配 IoU", "number", 0.3, min=0.01, max=0.99),
                       missed=field("允许漏检帧数", "int", 8, min=1, max=120)),
    "zone_absence": node("离岗检测", "业务", ("objects", "tracks"), {"out": "fact"}, continuous=True,
                         region=POLYGON, labels=LABELS,
                         seconds=field("离岗秒数", "number", 300, min=0.1, max=86400)),
    "line_crossing": node("越线计数", "业务", ("objects", "tracks"), {"out": "fact"}, continuous=True,
                          line=LINE, region=field("限于指定区域（可选）", "ref", "", geometry="polygon"),
                          labels=LABELS, direction=DIRECTION,
                          once=field("同一轨迹同方向只触发一次", "bool", False),
                          iou=field("匹配 IoU", "number", 0.3, min=0.01, max=0.99),
                          missed=field("允许漏检帧数", "int", 8, min=1, max=120)),
    # 面板上的统一「区域规则」：保存时按 rule 改写成下面的旧业务节点。
    "zone_rule": node("区域规则", "业务", ("objects", "tracks"), {"out": "fact"}, continuous=True,
                      compile_only=True,
                      rule=field("规则", "select", "intrusion", required=True, choices={
                          "intrusion": "区域入侵", "line_crossing": "越线", "dwell": "停留",
                          "density": "区域密度", "absence": "离岗", "count_gate": "计数去重"}),
                      region=field("区域槽位", "ref", "region", geometry="polygon"),
                      line=field("警戒线槽位", "ref", "line", geometry="line"),
                      labels=LABELS, direction=DIRECTION,
                      count=field("数量阈值", "int", 5, min=1, max=10000),
                      seconds=field("持续时间（秒）", "number", 10, min=0.1, max=86400),
                      sensitivity=field("轨迹匹配灵敏度", "number", 0.3, min=0.01, max=0.99),
                      missed=field("允许漏检帧数", "int", 8, min=1, max=120),
                      grace=field("清空确认秒数", "number", 2, min=0, max=3600),
                      scope=field("去重方式", "select", "region",
                                  choices={"region": "区域占用", "track": "逐目标"}),
                      once=field("同一轨迹同方向只触发一次", "bool", False)),
    # 面板上的统一「事件输出」：保存时按勾选项展开成固定顺序的动作链。
    "output": node("事件输出", "业务", ALL, {}, compile_only=True,
                   record=field("存事件", "bool", True),
                   alarm=field("生成告警", "bool", False),
                   notify=field("推送通知", "bool", False),
                   review=field("人工复核", "bool", False),
                   sample=field("存训练样本", "bool", False),
                   kind=field("事件类型标识", "key", "business_event", required=True),
                   title=field("事件名称", "text", "业务事件", required=True),
                   status=field("记录状态", "select", "observed",
                                choices={"observed": "已观察", "pending": "待核验",
                                         "confirmed": "已核验", "rejected": "已排除"}),
                   evidence=field("保存原图证据", "bool", True),
                   severity=field("告警等级", "select", "warning",
                                  choices={"warning": "告警", "critical": "严重"}),
                   require_review=field("告警须人工复核", "bool", False),
                   policy=field("通知条件", "select", "confirmed",
                                choices={"confirmed": "自动核验或人工确认后", "reviewed": "只在人工确认后"}),
                   dataset=field("训练数据集", "dataset"),
                   reason=field("样本来源说明", "text", ""),
                   metadata=field("样本元数据映射", "metadata", {})),
    "frame": node("视频输入", "输入", (), {"out": "image"}),
    "observe": node("连续视频输入", "输入", (), {"out": "image"}, continuous=True),
    "motion": node("画面变化过滤", "业务", ("image",), {"changed": "image", "still": "image"}, continuous=True,
                   sensitivity=field("变化面积比例", "number", 0.025, min=0.001, max=1)),
    "detect": node("目标检测", "业务", ALL, {"out": "objects", "error": "data"},
                   model=field("检测模型", "model", required=True), labels=YOLO_LABELS,
                   min_score=field("最低置信度", "number", 0.25, min=0, max=1),
                   image=field("图像来源", "select", "input", choices={"input": "当前图像（上游裁剪后）", "original": "整帧原图（摄像机画面）"}),
                   track=field("跨帧跟踪", "bool", False),
                   scope=field("作用范围", "select", "frame", choices={"frame": "整帧画面", "upstream": "上游目标裁剪"}),
                   min_size=field("最小目标边长（像素）", "number", 0, min=0, max=4096),
                   fps=field("取帧频率（帧/秒）", "number", 0, min=0, max=10)),
    "detect_async": node("异步二级检测 YOLO", "视觉", ALL, {"out": "objects", "error": "data"}, deferred=True,
                         model=field("检测模型", "model", required=True), labels=YOLO_LABELS,
                         min_score=field("最低置信度", "number", 0.25, min=0, max=1),
                         image=field("图像来源", "select", "input", choices={"input": "当前图像（上游裁剪后）", "original": "整帧原图（摄像机画面）"})),
    "filter": node("目标过滤", "视觉", ("objects",), {"out": "objects"}, labels=LABELS,
                   min_score=field("最低置信度", "number", 0.5, min=0, max=1),
                   min_size=field("最小目标边长（像素）", "number", 0, min=0, max=4096)),
    "object_gate": node("有无目标", "控制", ("objects", "tracks"), {"yes": "same", "no": "same"}),
    "appear": node("目标出现触发", "控制", ("objects", "tracks"), {"out": "same"}, continuous=True,
                   grace=field("离开确认秒数", "number", 5, min=0, max=3600)),
    "track": node("多帧跟踪", "视觉", ("objects",), {"out": "tracks"},
                  iou=field("匹配 IoU", "number", 0.3, min=0.01, max=0.99),
                  missed=field("允许漏检帧数", "int", 8, min=1, max=120)),
    "crop": node("逐目标裁剪", "视觉", ("objects", "tracks", "fact"), {"out": "image"},
                 padding=field("外扩比例", "number", 0.15, min=0, max=2),
                 limit=field("每帧最多目标", "int", 8, min=1, max=32)),
    "presence": node("区域在场", "后处理", ("tracks", "objects"), {"out": "presence"},
                     region=POLYGON, labels=LABELS),
    "area": node("区域入侵", "后处理", ("presence",), {"out": "fact"}, continuous=True,
                 scope=field("去重方式", "select", "region", choices={"region": "区域占用", "track": "逐目标"}),
                 grace=field("清空确认秒数", "number", 2, min=0, max=3600)),
    "line": node("越线检测", "后处理", ("tracks",), {"out": "fact"}, continuous=True,
                 line=LINE, region=field("限于指定区域（可选）", "ref", "", geometry="polygon"),
                 labels=LABELS, direction=DIRECTION, once=field("同一轨迹同方向只触发一次", "bool", False)),
    "direction": node("方向检测", "后处理", ("tracks",), {"out": "fact"}, continuous=True,
                      region=POLYGON, labels=LABELS,
                      angle=field("方向角度", "number", 90, min=0, max=360),
                      tolerance=field("角度容差", "number", 45, min=0, max=180),
                      displacement=field("最小位移比例", "number", 0.02, min=0.001, max=1)),
    "dwell": node("滞留检测", "后处理", ("presence",), {"out": "fact"}, continuous=True, seconds=SECONDS),
    "density": node("密度检测", "后处理", ("presence",), {"out": "fact"}, continuous=True,
                    count=field("人数阈值", "int", 5, min=1, max=10000)),
    "absence": node("离岗检测", "后处理", ("presence",), {"out": "fact"}, continuous=True, seconds=SECONDS),
    "interval": node("定时触发", "输入", ALL, {"out": "same"}, continuous=True,
                     mode=field("触发方式", "select", "interval",
                                choices={"interval": "固定间隔", "daily": "每天固定时刻"}),
                     seconds=field("采样间隔（秒）", "number", 60, min=0.1, max=86400),
                     at=field("每天时刻", "clock", "08:00", placeholder="08:00,12:30,18:00")),
    "cooldown": node("去重节流", "控制", ALL, {"out": "same"}, continuous=True,
                     seconds=field("冷却时间（秒）", "number", 10, min=0, max=86400),
                     scope=field("作用范围", "select", "binding", choices={"binding": "整条布控", "target": "逐目标"})),
    "count_gate": node("轨迹去重", "控制", ALL, {"out": "same"}, continuous=True),
    "condition": node("条件分支", "业务", ALL, {"yes": "same", "no": "same", "unknown": "same"},
                      path=field("字段路径", "path", "vision.fields.box_code", required=True),
                      op=field("判定", "select", "eq", choices={"eq": "等于", "ne": "不等于", "gt": "大于",
                                  "ge": "至少", "lt": "小于", "le": "至多", "exists": "有值", "contains": "包含"}),
                      value=field("比较值", "value", True)),
    "merge": node("分支汇合", "控制", ALL, {"out": "data"},
                  mode=field("汇合方式", "select", "any", choices={"any": "任一分支", "all": "等待所有输入"})),
    "vlm": node("视觉大模型", "业务", ALL, {"out": "data", "error": "data"}, deferred=True,
                model=field("大模型", "vlm", required=True),
                mode=field("使用方式", "select", "auto", choices={"auto": "自动（按已配置字段/场景）",
                            "understand": "画面理解（提取字段）", "judge": "场景判定（是/否/不确定）",
                            "both": "理解 + 判定"}),
                prompt=field("提示词", "textarea", "只根据画面中可见的证据判断；看不清输出 unknown，不猜测。", required=True),
                scenes=field("场景定义", "scenes", []), fields_out=field("提取字段", "tags", []),
                image=field("图像来源", "select", "input", choices={
                    "input": "当前图像（上游裁剪后）", "original": "整帧原图（摄像机画面）",
                    "annotated": "标注整帧（检测框 + 布控区域）",
                    "annotated_input": "标注当前图像（检测框 + 布控区域）"})),
    "scene": node("场景分流", "控制", ("data",), {"hit": "data", "miss": "data", "unknown": "data"},
                  key=field("场景标识", "key", "", required=True),
                  min_score=field("命中最低置信度", "number", 0.7, min=0, max=1)),
    "lookup": node("外部数据查询", "业务", ALL, {"found": "data", "missing": "data", "unknown": "data"}, deferred=True,
                   connector=field("已授权连接", "connector", required=True),
                   query=field("查询参数名", "key", "box_code", required=True),
                   path=field("查询值字段", "path", "vision.fields.box_code", required=True),
                   flag=field("有效记录字段", "path", "valid", required=True),
                   select=field("保留结果字段", "tags", ["order_id"])),
    "knowledge": node("知识库检索", "业务", ALL, {"out": "data", "empty": "data"}, deferred=True,
                      collection=field("知识库", "collection", "", required=True),
                      query=field("默认检索词", "text", ""), path=field("从字段取检索词", "path", ""),
                      limit=field("引用上限", "int", 3, min=1, max=8)),
    "record": node("记录业务事件", "动作", ALL, {"out": "event"}, deferred=True,
                   kind=field("事件类型标识", "key", "", required=True), title=field("事件名称", "text", "", required=True),
                   status=field("记录状态", "select", "observed", choices={"observed": "已观察", "pending": "待核验",
                                 "confirmed": "已核验", "rejected": "已排除"}),
                   evidence=field("保存原图证据", "bool", True)),
    "count": node("计数统计", "业务", ALL, {"out": "data", "threshold": "data"}, deferred=True,
                  metric=field("指标标识", "key", "passages", required=True), direction=DIRECTION,
                  labels=LABELS,
                  period=field("统计周期", "select", "day", choices={"hour": "小时", "day": "日",
                               "shift": "班次", "all": "累计"}),
                  shift_hour=field("班次起始小时", "int", 8, min=0, max=23),
                  forward=field("正向／无方向阈值（0 不触发）", "int", 0, min=0, max=10000000),
                  reverse=field("反向阈值（0 不触发）", "int", 0, min=0, max=10000000),
                  once=field("同一轨迹同方向只计一次", "bool", True)),
    "review": node("提交人工复核", "动作", ("event", "alarm"), {"out": "same"}, deferred=True),
    "alarm": node("生成告警", "动作", ALL, {"out": "alarm"}, deferred=True,
                  kind=field("告警类型标识", "key", "entered_zone", required=True),
                  title=field("告警标题", "text", "", required=True),
                  severity=field("等级", "select", "warning", choices={"warning": "告警", "critical": "严重"}),
                  require_review=field("须人工复核", "bool", False)),
    "notify": node("发送通知", "动作", ("alarm",), {}, deferred=True,
                   policy=field("通知条件", "select", "confirmed", choices={"confirmed": "自动核验或人工确认后",
                               "reviewed": "只在人工确认后"})),
    "sample": node("收集训练样本", "动作", ALL, {}, deferred=True,
                   dataset=field("目标数据集", "dataset", required=True),
                   reason=field("样本来源说明", "text", ""),
                   metadata=field("样本元数据映射", "metadata", {})),
}

# 字段级说明：编辑器会把这段文字显示在控件下方，避免用户靠猜。
# 不同节点里同名 key 的语义基本一致，所以按 key 复用，特殊节点再单独覆盖。
FIELD_HELP = {
    "labels": "只保留这些类别；不选表示使用模型返回的全部类别（检测节点发布前至少要选一个）。",
    "min_score": "低于该置信度的目标会被丢弃。数值越小越容易检出，误报也越多。",
    "iou": "相邻两帧目标框的重叠阈值，用来维持同一条轨迹；目标移动快或帧率低时可适当调低。",
    "missed": "目标连续丢失多少帧后才判定离开；调大更抗遮挡，但离场反应会变慢。",
    "grace": "区域清空后需要持续多久才重新武装，避免同一个人反复进出时重复触发。",
    "seconds": "持续满足条件的秒数；实际精度取决于这条布控的采样帧率。",
    "count": "区域内同时出现的目标数量阈值，达到即触发。",
    "direction": "只统计指定方向；「双向」表示两个方向都算。",
    "angle": "期望的运动方向角度；0 度向右、90 度向下（按画面坐标），180 度向左、270 度向上。",
    "tolerance": "允许偏离期望方向的角度范围，越大越宽松，也越容易把斜向运动算进来。",
    "displacement": "两帧之间最小位移占画面的比例，用来过滤目标抖动，避免原地晃动被当成方向变化。",
    "once": "开启后同一轨迹同方向只触发一次，适合计数；关闭则每次跨越都计数。",
    "sensitivity": "画面变化面积占比阈值；越小越敏感，也越容易被光照、树叶或噪声误触发。",
    "model": "选择已发布的 YOLO 模型；发布会固定权重摘要，之后换模型需要重新发布。",
    "image": "选择送进模型或大模型的图像：当前图像是上游裁剪后的小图，整帧原图会忽略裁剪。",
    "padding": "裁剪目标框时向外扩展的比例，避免切掉头、手、脚。",
    "limit": "每帧最多处理的目标数，超出部分丢弃，防止瞬时人多打满算力。",
    "mode": "决定这个节点的工作方式；不同节点的可选项含义见下方说明。",
    "prompt": "告诉大模型要看什么。建议写清「什么算、什么不算、看不清输出 unknown」。",
    "scenes": "每个场景是一句可以用是/否/不确定回答的问题，下游按场景标识分支。",
    "fields_out": "需要从画面提取的结构化字段，下游用 {{vision.fields.xxx}} 引用。",
    "key": "英文 snake_case 标识，用于下游区分和统计，不建议用中文或空格。",
    "path": "从上游数据里取值的字段路径，可从下拉建议中选择，也可直接输入。",
    "op": "比较方式；「有值 / 包含」适合判断字段是否存在或文本是否包含关键字。",
    "value": "比较值；字符串写成带引号的形式，布尔值写 true / false。",
    "scope": "决定去重粒度：整条布控共用一次触发，还是每个目标各自触发。",
    "connector": "选择已授权的第三方连接器；只允许白名单内的只读 GET。",
    "query": "第三方接口的查询参数名，会拼到连接器 URL 上。",
    "flag": "返回 JSON 中表示「记录有效」的字段路径，例如 valid 或 data.exists。",
    "select": "只保留这些结果字段给下游使用，其它字段会被丢弃。",
    "collection": "选择知识库集合；检索结果会作为大模型提示词的参考。",
    "kind": "事件类型标识，用于事件时间线筛选和报表统计。",
    "title": "展示在事件时间线、告警和通知里的名称，建议用业务语言。",
    "status": "事件写入后的初始状态，影响是否需要人工复核。",
    "evidence": "是否保存触发时刻的原图作为证据；关闭后事件没有回看图片。",
    "metric": "计数指标标识，同一指标会累加；不同业务请用不同标识。",
    "period": "统计周期；「班次」会按下面的班次起始小时切分。",
    "shift_hour": "班次开始小时，例如 8 表示 08:00 到次日 08:00。",
    "forward": "正向达到该值时从 threshold 端口输出；0 表示不按正向阈值触发。",
    "reverse": "反向达到该值时从 threshold 端口输出；0 表示不按反向阈值触发。",
    "severity": "告警等级，影响通知渠道、看板颜色和升级策略。",
    "require_review": "开启后先生成待复核事件，人工确认后才发送通知。",
    "policy": "「自动核验或人工确认后」会自动发送；「只在人工确认后」必须人工点确认。",
    "dataset": "样本写入的目标数据集，可在「训练样本」里创建。",
    "reason": "记录样本来源，便于后续按场景筛选和复盘。",
    "metadata": "额外的 JSON 元数据，会原样写入样本，方便对接外部标注系统。",
    "at": "每天固定时刻，24 小时制，多个时刻用逗号分隔，例如 08:00,12:30,18:00。",
    "rule": "选择这条区域规则要判断什么；保存时会自动换成对应的底层运行节点。",
    "sensitivity": "轨迹匹配灵敏度：越大越容易把相邻帧认成同一个人，也更容易被遮挡干扰。",
    "track": "开启后会给目标分配轨迹编号，越线、停留、计数去重都依赖它。",
    "min_size": "目标框的最短边小于该像素值时不参与后续规则；0 表示不限制。",
    "fps": "希望这个检测节点按多少帧每秒取样；0 表示跟随布控设置的采样帧率。",
    "record": "勾选后把本次结果写入事件中心，方便时间线回看和统计。",
    "alarm": "勾选后生成一条告警，进入报警管理和通知流程。",
    "notify": "勾选后按布控配置的渠道推送通知；必须先勾选「生成告警」。",
    "review": "勾选后把结果转人工复核，确认后才继续通知等后续动作。",
    "sample": "勾选后把当前图片和检测框保存为训练样本，需要先选择数据集。",
}

# 首次搭建不需要改的参数，收进「高级参数」折叠区，减少右侧面板的压迫感。
ADVANCED_FIELDS = {
    "intrusion": {"iou", "missed", "grace"},
    "zone_density": {"iou", "missed"},
    "zone_dwell": {"iou", "missed"},
    "line_crossing": {"iou", "missed"},
    "detect": {"fps", "min_size"},
    "zone_rule": {"missed", "grace", "sensitivity", "once"},
    "output": {"status", "evidence", "severity", "require_review", "policy", "metadata"},
    "direction": {"tolerance", "displacement"},
    "crop": {"limit"},
    "knowledge": {"limit"},
    "count": {"shift_hour"},
    "sample": {"metadata"},
}

FIELD_PLACEHOLDERS = {
    ("vlm", "prompt"): "例如：判断画面中是否有人正在吸烟；仅手持烟盒不算，看不清输出 unknown。",
    ("record", "kind"): "例如 intrude / smoking / vehicle_passage",
    ("record", "title"): "例如 东门区域入侵",
    ("alarm", "kind"): "例如 entered_zone / smoking",
    ("alarm", "title"): "例如 东门区域入侵告警",
    ("knowledge", "collection"): "例如 安全作业规范",
    ("knowledge", "query"): "例如 动火作业需要哪些防护",
    ("lookup", "query"): "例如 box_code",
    ("sample", "reason"): "例如 低置信度复核样本",
    ("condition", "path"): "例如 vision.fields.box_code",
    ("condition", "value"): "例如 \"SMOKE\" 或 true",
    ("interval", "at"): "08:00,12:30,18:00",
    ("vlm", "fields_out"): "例如 box_code, person_name",
    ("zone_rule", "region"): "region",
    ("zone_rule", "line"): "line",
    ("output", "kind"): "例如 entered_zone / people_count / smoking",
    ("output", "title"): "例如 东门区域入侵",
    ("output", "dataset"): "选择「训练样本」里已创建的数据集",
}

# 个别字段在不同节点里语义不同，需要单独覆盖通用说明。
FIELD_HELP_BY_NODE = {
    ("vlm", "model"): "选择已发布的视觉大模型；发布会固定模型配置，之后换模型需要重新发布。",
    ("interval", "mode"): "固定间隔＝从分析启动开始每 N 秒放行一帧；每天固定时刻＝每天到点放行一帧。",
    ("interval", "seconds"): "固定间隔的秒数，例如 600 表示每 10 分钟。",
    ("merge", "mode"): "任一分支＝哪一路先到就继续；等待所有输入＝同一帧两路都到齐才继续。",
    ("scene", "key"): "对应视觉大模型「场景定义」里的场景标识，例如 smoking。",
    ("scene", "min_score"): "场景置信度达到该值才走 hit 分支，否则走 miss。",
    ("cooldown", "scope"): "整条布控＝所有目标共用一个冷却；逐目标＝每个目标单独冷却。",
    ("intrusion", "scope"): "区域占用＝同一区域只报一次；逐目标＝每个目标各报一次。",
    ("area", "scope"): "区域占用＝同一区域只报一次；逐目标＝每个目标各报一次。",
    ("detect", "track"): "开启后自动插入「多帧跟踪」，让越线、停留、计数去重能拿到稳定 track_id。",
    ("detect", "scope"): "整帧＝直接检测摄像机画面；上游目标＝先按上游目标框裁出小图再检测，适合抽烟、安全帽等二级识别。",
    ("detect", "min_size"): "目标框最短边小于该像素值时直接丢弃，适合过滤远处噪点；0 表示不过滤。",
    ("detect", "fps"): "这个检测节点期望的取帧频率；0 表示沿用「AI 布控」里按摄像头设置的采样帧率。",
    ("zone_rule", "rule"): "入侵看目标是否进入区域；越线看过线方向；停留/离岗看持续时间；密度看人数阈值；计数只保留同轨迹一次。",
    ("zone_rule", "region"): "区域在「AI 布控」里按摄像头各自绘制；入侵、停留、密度、离岗必须画区域。",
    ("zone_rule", "line"): "越线规则使用「AI 布控」里按摄像头绘制的警戒线。",
    ("zone_rule", "direction"): "越线时只统计指定方向；「双向」表示两个方向都算。",
    ("zone_rule", "count"): "区域密度规则使用：区域内去重后人数达到该值就触发。",
    ("zone_rule", "seconds"): "停留或离岗规则使用：持续满足条件达到该秒数才触发。",
    ("zone_rule", "sensitivity"): "轨迹匹配 IoU：越大越容易把相邻帧认成同一目标；人走太快或帧率低时可适当调低。",
    ("zone_rule", "scope"): "区域入侵去重方式：区域占用＝整块区域只报一次；逐目标＝每个人各报一次。",
    ("output", "record"): "写入事件中心，事件类型和名称取下面的「事件类型标识」「事件名称」。",
    ("output", "alarm"): "生成告警并进入通知流程；只存事件不告警时可以不勾。",
    ("output", "notify"): "勾选后必须同时勾选「生成告警」，否则没有可推送的告警。",
    ("output", "review"): "把事件/告警转人工复核；和「通知条件」里的「只在人工确认后」配合使用。",
    ("output", "sample"): "保存当前画面和检测框为训练样本；必须选择目标数据集。",
    ("output", "dataset"): "样本写入的目标数据集，可在「训练样本」里创建。",
}

for _node_name, _node_definition in NODES.items():
    _advanced = ADVANCED_FIELDS.get(_node_name, set())
    for _field_name, _field_spec in _node_definition["fields"].items():
        if _field_name == "input_map":
            continue
        _field_spec.setdefault(
            "help", FIELD_HELP_BY_NODE.get((_node_name, _field_name), FIELD_HELP.get(_field_name, "")))
        if _field_name in _advanced:
            _field_spec["advanced"] = True
        _placeholder = FIELD_PLACEHOLDERS.get((_node_name, _field_name))
        if _placeholder and not _field_spec.get("placeholder"):
            _field_spec["placeholder"] = _placeholder

NODE_HELP = {
    "intrusion": "业务节点：检测到目标进入布控区域就触发。内部自动完成多帧跟踪和区域判定，不需要手动接「多帧跟踪」「区域在场」。",
    "zone_density": "业务节点：布控区域内去重后人数达到阈值就触发。内部自动完成跟踪和区域判定。",
    "zone_dwell": "业务节点：目标在布控区域内停留超过设定秒数就触发。内部自动完成跟踪和区域判定。",
    "zone_absence": "业务节点：布控区域持续无人达到设定秒数就触发（离岗）。",
    "line_crossing": "业务节点：目标跨过布控页绘制的警戒线就触发，通常接「计数」统计进出人数。内部自动完成跟踪。",
    "frame": "流程入口，代表这一路摄像头的视频来源；实际采样帧率在「AI 布控」里按绑定设置。",
    "observe": "需要跨帧保留状态时使用，例如跟踪、越线和滞留；采样帧率同样在「AI 布控」里设置。",
    "motion": "画面变化过滤：输入画面，只有画面明显变化才继续输出，用来省算力。",
    "detect": "目标检测：输入画面或上游目标裁剪，输出目标框；可选跨帧跟踪、最小尺寸过滤和取帧频率。",
    "zone_rule": "区域规则：输入目标或轨迹，按入侵/越线/停留/密度/离岗/计数输出事实。",
    "output": "事件输出：输入任意结果，按勾选顺序写事件、生成告警、推送通知、转人工复核和保存训练样本。",
    "detect_async": "对裁剪图再做一次检测，用于二级复核，不阻塞主流程。",
    "filter": "按目标类别或置信度过滤检测结果。",
    "object_gate": "判断当前帧有没有目标，分成有目标和没有目标两条分支。",
    "appear": "目标首次出现时只放行一帧；目标持续存在期间不重复触发，"
              "离开超过确认秒数后重新武装。适合「YOLO 检出目标才开始分析」，避免目标站着不动时每帧都调用大模型。",
    "track": "给目标分配轨迹编号，越线、滞留、计数去重都依赖它。"
             "相邻采样帧的目标框必须保持重叠（IoU 默认 0.3）；布控帧率过低或目标移动过快会断开轨迹，"
             "越线/方向可能漏计，必要时提高这条布控的采样帧率。",
    "crop": "按检测框裁剪目标图，供二级检测或视觉大模型使用。",
    "presence": "在 YOLO 检测和跟踪之后，用目标框判断是否落在布控区域内；区域不裁剪检测输入，形状在布控页绘制。",
    "area": "区域命中之后生成事实事件；区域判定发生在检测、跟踪之后。",
    "line": "跟踪到目标轨迹后判断是否跨过布控页绘制的方向线，再生成事实事件。",
    "direction": "在检测和跟踪之后，按目标运动方向判断是否入侵。",
    "dwell": "在区域命中的基础上累计停留时间，超过阈值才生成事件。",
    "density": "在区域命中的基础上统计目标数量，超过阈值才生成事件。",
    "absence": "在区域命中的基础上判断持续无人，达到时长才生成事件。",
    "interval": "独立的定时触发入口，可以像「视频输入」一样不接上游；使用当前布控摄像头的画面。"
                "固定间隔从分析启动开始计时；每天固定时刻按服务器本地时间在指定 HH:MM 放行一帧"
                "（每次只补发一次，不堆积）。同一流程可以同时保留视频事件链和定时链，"
                "也可以从「视频输入」拉出定时分支，或把两条链汇合到同一个下游节点。",
    "cooldown": "同一事件在冷却时间内只放行一次，避免告警刷屏。",
    "count_gate": "同一轨迹只保留一次，用于计数去重。",
    "condition": "条件分支：输入结论或事实，按字段值输出「是 / 否 / 无法判断」三路。",
    "merge": "把两路以上数据汇合回一条，是「双触发」的标准做法：例如 YOLO 识别链和定时触发链都接到这里，"
             "再送视觉大模型。「任一分支」是哪一路先到就继续；「等待所有输入」要求同一帧两路都有数据。",
    "vlm": "视觉大模型：输入画面或目标，输出结论、置信度和结构化字段。"
           "「画面理解」只提取结构化字段；「场景判定」只输出场景状态、置信度和原因；"
           "「理解 + 判定」两者都做。旧流程没有使用方式时按已配置的字段和场景自动推断。"
           "模型必须返回 JSON：{summary, fields:{字段:值}, scenes:{场景:{status:hit/miss/unknown, score, reason}}}；"
           "后端会自动兼容 Markdown 代码块围栏和前后说明文字，缺少证据时返回 unknown 或 null。"
           "图像来源：当前图像是上游「逐目标裁剪」后的目标小图，整帧原图是摄像机完整画面；"
           "标注整帧/标注当前图像会把当前检测框、布控区域和警戒线画到图上，适合区域入侵、越线、计数、"
           "滞留、密度、离岗等后处理之后的场景复核。",
    "scene": "根据视觉大模型返回的场景结果分流。",
    "lookup": "外部数据查询：输入事实，查询库存/出库单等外部系统，输出查到、没有记录或查询异常。只允许只读 GET。",
    "knowledge": "知识库检索：输入文本或事实，输出可引用的知识片段，为判定提供依据。",
    "record": "把结果写成业务事件，供时间线和业务问数查询。",
    "count": "计数统计：输入目标或事实，输出累计数值，并在达到阈值时输出阈值信号。",
    "review": "提交人工复核，确认后才继续后续动作。",
    "alarm": "生成告警，进入报警管理和通知流程。",
    "notify": "按策略发送通知。",
    "sample": "把当前图片按数据集落盘；检测阶段的目标框会自动转成 YOLO 标签，无需在页面画框。",
}

# Longer, structured guidance shown in the inspector.  Kept separate from
# ``NODE_HELP`` so the left palette stays compact while the right panel can be
# verbose about wiring, typical usage and pitfalls.
NODE_DETAIL = {
    "intrusion": "作用：一个节点完成「跟踪 + 区域在场 + 区域入侵」，检测到目标进入布控区域就生成事实事件。\n"
                 "输入：目标框（目标检测）。\n"
                 "输出：区域事实（含 track_id、区域、检测框）。\n"
                 "典型：视频输入 → 目标检测 → 区域入侵 → 视觉大模型复核 → 场景分流(hit) → 告警 → 通知。\n"
                 "坑：区域在「AI 布控」里按摄像头各自绘制；阈值/去重方式可在布控时按摄像头覆盖；不需要再手动接「多帧跟踪」「区域在场」。",
    "zone_density": "作用：一个节点完成「跟踪 + 区域在场 + 密度」，布控区域内去重后人数 ≥ 阈值就生成事实事件。\n"
                    "输入：目标框（目标检测）。\n"
                    "输出：密度事实（含区域、人数）。\n"
                    "典型：视频输入 → 目标检测 → 人员密度(≥N人) → 去重节流 → 告警 → 通知。\n"
                    "坑：人数是区域内去重后的目标数，不是画面总人数；必须画区域；阈值可在布控时按摄像头覆盖。",
    "zone_dwell": "作用：一个节点完成「跟踪 + 区域在场 + 滞留」，目标在区域内停留超过秒数就生成事实事件。\n"
                  "输入：目标框（目标检测）。\n"
                  "输出：滞留事实（含 track_id、时长）。\n"
                  "典型：视频输入 → 目标检测 → 人员滞留(60s) → 告警 → 通知。\n"
                  "坑：靠 track_id 计时，断轨会重新计时；必须画区域；秒数可在布控时按摄像头覆盖。",
    "zone_absence": "作用：一个节点完成「区域在场 + 离岗」，区域持续无人达到秒数就生成事实事件。\n"
                    "输入：目标框（目标检测）。\n"
                    "输出：离岗事实（含区域、无人时长）。\n"
                    "典型：视频输入 → 目标检测 → 离岗检测(300s) → 告警 → 通知。\n"
                    "坑：必须画区域；有人回来会自动重新武装；区域画错会导致一直报离岗。",
    "line_crossing": "作用：一个节点完成「跟踪 + 越线」，目标跨过警戒线就生成事实事件。\n"
                     "输入：目标框（目标检测）。\n"
                     "输出：越线事实（含方向、track_id）。\n"
                     "典型：视频输入 → 目标检测 → 越线计数 → 计数 → 记录。\n"
                     "坑：警戒线在「AI 布控」里按摄像头绘制；没有轨迹时不会触发；进出人数用「计数」节点按方向累计。",
    "zone_rule": "作用：一个节点覆盖入侵、越线、停留、密度、离岗和计数去重六种区域规则，保存时自动展开成对应运行节点。\n"
                 "输入：目标框或轨迹。\n"
                 "输出：区域/越线/停留/密度/离岗事实，或去重后的轨迹（计数规则）。\n"
                 "典型：目标检测 → 区域规则(区域入侵) → 视觉大模型(判定) → 事件输出。\n"
                 "坑：规则决定实际参数——入侵看区域，越线看警戒线和方向，停留/离岗看持续时间，密度看人数阈值；"
                 "区域和警戒线都在「AI 布控」里按摄像头各自绘制。",
    "output": "作用：一次配置事件、告警、通知、人工复核和训练样本，保存时按固定顺序展开成动作链。\n"
              "输入：任意上游结果。\n"
              "输出：无（产生事件、告警、通知、复核单和样本等副作用）。\n"
              "典型：视觉大模型(判定) → 事件输出(存事件 + 告警 + 通知)。\n"
              "坑：推送通知必须先勾选生成告警；存训练样本必须先选择数据集；"
              "动作顺序固定为 存事件 → 告警 → 通知 → 复核 → 样本，重复编译不会重复插入节点。",
    "frame": "作用：一路摄像头的视频入口，代表「这一帧从监控来」。\n"
             "输入：无（流程起点）。\n"
             "输出：图像。\n"
             "典型：视频输入 → 目标检测 YOLO → 多帧跟踪 → 区域在场 → 区域入侵 → 告警。\n"
             "坑：采样帧率不在这里设，而是在「AI 布控」里按摄像头绑定设置；同一流程挂多路摄像头时帧率可以不同。",
    "observe": "作用：与「视频输入」等价，但表明下游需要跨帧状态（跟踪、越线、滞留、密度等）。\n"
               "输入：无（流程起点）。\n"
               "输出：连续视频帧。\n"
               "典型：需要 track / line / dwell 的流程用它开头，让读图的人知道这是连续帧。\n"
               "坑：它本身不产生状态，状态在 track、presence、area 等节点里；帧率同样在「AI 布控」里设。",
    "motion": "作用：先用小图差分判断画面有没有明显变化，变化才放行到 YOLO，省算力。\n"
              "输入：图像。\n"
              "输出：有变化 / 无变化 两路。\n"
              "典型：视频输入 → 画面变化 →(有变化) 目标检测。\n"
              "坑：静态场景、光照突变、摄像头抖动都会误判变化；人站着不动时也可能被判无变化，需要配合跟踪或改用逐帧检测。",
    "detect": "作用：用一个检测模型找目标；可选跨帧跟踪、上游目标裁剪、最小尺寸过滤和取帧频率。\n"
              "输入：画面，或上游目标框（开启「上游目标裁剪」时会先插入裁剪）。\n"
              "输出：目标框（label / score / box）；开启跨帧跟踪后输出带 track_id 的轨迹。\n"
              "典型：视频输入 → 目标检测(人) → 区域规则；或 目标检测(人) → 目标检测(裁剪,抽烟) → 视觉大模型。\n"
              "坑：必须勾选「目标类别」，否则节点直接报错停机，避免「所有类别都报」；"
              "「最低置信度」就是召回率旋钮，0.25 左右适合人形/车辆召回，0.4 以上更保守；"
              "「最小目标边长」用来过滤远处噪点；「取帧频率」0 表示沿用布控采样帧率。",
    "detect_async": "作用：对上游裁剪出的目标小图再做一次 YOLO 检测，用于二级复核，不阻塞主流程。\n"
                    "输入：任意（通常接「逐目标裁剪」）。\n"
                    "输出：二级检测目标框 / 检测异常。\n"
                    "典型：人 → 裁剪 → 抽烟检测模型 → 有无目标 → 视觉大模型复核。\n"
                    "坑：它跑在延迟队列里，结果不是当前帧同步返回；没有上游裁剪时会退回整帧检测。",
    "filter": "作用：按目标类别和最低置信度再过滤一遍检测结果。\n"
              "输入：目标框。\n"
              "输出：过滤后的目标框。\n"
              "典型：目标检测 → 目标过滤(只要 person) → 多帧跟踪。\n"
              "坑：detect 节点已经能按类别/置信度过滤，这里通常只在需要「二次收紧」时使用。",
    "object_gate": "作用：判断当前帧有没有目标，分成「有目标 / 无目标」两条分支。\n"
                   "输入：目标框或轨迹。\n"
                   "输出：有目标 / 无目标。\n"
                   "典型：目标检测 → 有无目标 →(有目标) 视觉大模型；无目标直接结束。\n"
                   "坑：它只看「有没有」，不做去重；人一直站着会每帧都走「有目标」，通常后面要接「目标出现触发」或「去重节流」。",
    "appear": "作用：目标首次出现时只放行一帧；持续存在期间不重复触发，离开超过确认秒数后重新武装。\n"
              "输入：目标框或轨迹。\n"
              "输出：出现事件。\n"
              "典型：目标检测 → 目标出现触发 → 视觉大模型（只在有人出现时调一次）。\n"
              "坑：它没有 track_id 去重，靠「本帧有没有目标」判断；多人同框只算一次出现，需要逐人分析时改用「多帧跟踪 + 区域在场」。",
    "track": "作用：给目标分配稳定的轨迹编号 track_id，越线、滞留、计数去重都依赖它。\n"
             "输入：目标框。\n"
             "输出：带 track_id 的轨迹。\n"
             "典型：目标检测 → 多帧跟踪 → 区域在场 / 越线检测 / 计数。\n"
             "坑：相邻采样帧的框必须重叠（IoU 默认 0.3）。布控帧率太低或人走太快会断轨，导致同一个人被当成两个、重复计数/报警；这类场景要调高该路布控的采样帧率。",
    "crop": "作用：按检测框把目标裁成小图，供二级检测或视觉大模型看局部。\n"
            "输入：目标框 / 轨迹 / 事实。\n"
            "输出：逐个目标的裁剪图。\n"
            "典型：多帧跟踪 → 逐目标裁剪 → 异步二级检测 / 视觉大模型。\n"
            "坑：外扩比例太大会把背景裁进来，太小会切掉目标；每帧最多目标数有上限，超出会被截断。",
    "presence": "作用：在检测/跟踪之后，用目标框中心点判断哪些目标落在布控区域内，只放行区域内的目标。\n"
                "输入：轨迹或目标框。\n"
                "输出：区域在场（区域内的目标）。\n"
                "典型：多帧跟踪 → 区域在场 → 区域入侵 / 滞留 / 密度 / 离岗。\n"
                "坑：区域在「AI 布控」页按摄像头各自绘制，槽位名要一致；没画区域时本节点直接不输出，下游会静默不触发。",
    "area": "作用：区域被占用后生成「区域入侵」事实事件；是「有没有人进区域」的规则节点。\n"
            "输入：区域在场。\n"
            "输出：区域事实。\n"
            "典型：区域在场 → 区域入侵 → 视觉大模型判定 → 告警。\n"
            "坑：它只判断「区域里有没有目标」，不做行为判定；要判断「是不是真的入侵」应在后面接视觉大模型。去重方式选「区域占用」是整块区域只报一次，选「逐目标」是每个人各报一次。",
    "line": "作用：跟踪到目标轨迹后，判断是否跨过布控页绘制的警戒线。\n"
            "输入：轨迹。\n"
            "输出：越线事实（含方向）。\n"
            "典型：多帧跟踪 → 越线检测 → 计数。\n"
            "坑：必须画线；没有轨迹（没接多帧跟踪）不会触发；方向选「正向/反向」时要注意线的起点到终点方向。",
    "direction": "作用：在检测和跟踪之后，按目标运动方向判断是否朝指定方向移动。\n"
                 "输入：轨迹。\n"
                 "输出：方向事实。\n"
                 "典型：多帧跟踪 → 方向检测 → 记录/告警。\n"
                 "坑：需要区域和足够位移才触发；帧率太低时相邻帧位移过大或断轨，方向会丢。",
    "dwell": "作用：在区域命中的基础上累计停留时间，超过阈值才生成滞留事件。\n"
             "输入：区域在场。\n"
             "输出：滞留事实。\n"
             "典型：区域在场 → 滞留检测(60s) → 告警。\n"
             "坑：靠 track_id 计时，断轨会重新计时；必须画区域。",
    "density": "作用：在区域命中的基础上统计区域内去重后的人数，达到阈值才生成密度事件。\n"
               "输入：区域在场。\n"
               "输出：密度事实。\n"
               "典型：区域在场 → 密度检测(≥2人) → 去重节流 → 告警。\n"
               "坑：人数是「区域内去重后的目标数」，不是画面总人数；必须画区域；建议前面接「去重节流」避免刷屏。",
    "absence": "作用：在区域命中的基础上判断持续无人，达到时长才生成离岗事件。\n"
               "输入：区域在场（注意：区域无人时 presence 不输出）。\n"
               "输出：离岗事实。\n"
               "典型：区域在场 → 离岗检测(300s) → 告警。\n"
               "坑：必须画区域；有人回来会自动重新武装；区域画错会导致一直报离岗。",
    "interval": "作用：独立的定时触发入口，到点把当前摄像头画面送入下一节点，可以像「视频输入」一样不接上游。\n"
                "输入：无（或可接上游做「视频事件 + 定时」双触发）。\n"
                "输出：触发帧。\n"
                "典型：定时触发 → 视觉大模型巡检；或 视频事件链 + 定时链 → 分支汇合 → 视觉大模型。\n"
                "坑：固定间隔从分析启动开始计时；每天固定时刻按服务器本地时间，每次只补发一次，不堆积。",
    "cooldown": "作用：同一事件在冷却时间内只放行一次，避免告警刷屏。\n"
                "输入：任意。\n"
                "输出：去重后的数据。\n"
                "典型：区域入侵 → 去重节流(300s) → 告警 → 通知。\n"
                "坑：作用范围选「整条布控」是整路摄像头只放一次，选「逐目标」是每个 track_id 各放一次。",
    "count_gate": "作用：同一轨迹只保留一次，用于计数去重。\n"
                  "输入：任意（通常接越线事实）。\n"
                  "输出：去重后的轨迹。\n"
                  "典型：越线检测 → 轨迹去重 → 计数。\n"
                  "坑：依赖 track_id；断轨后同一人会被当成新轨迹再计一次。",
    "condition": "作用：根据上游字段值走不同分支，例如判断出库单是否存在。\n"
                 "输入：任意。\n"
                 "输出：条件成立 / 条件不成立 / 无法判断。\n"
                 "典型：视觉大模型 → 条件分支(vision.fields.box_code 存在) → 有单/缺单。\n"
                 "坑：字段路径要写对（可在检查器「输出字段」里点复制）；类型无法比较时走「无法判断」，建议给它接人工复核。",
    "merge": "作用：把两路以上数据汇合回一条，是「双触发」的标准做法。\n"
              "输入：任意（两路以上）。\n"
              "输出：汇合结果（字段 branches 可区分来自哪一路）。\n"
              "典型：YOLO 事件链 + 定时触发链 → 分支汇合 → 视觉大模型。\n"
              "坑：「任一分支」是谁先到就继续；「等待所有输入」要求同一帧两路都有数据，容易因为一路不输出而卡住。",
    "vlm": "作用：调用视觉大模型做画面理解或场景判定。\n"
           "输入：图像（当前图像 / 整帧原图 / 标注图）。\n"
           "输出：分析结果（summary / fields / scenes），失败走「分析异常」。\n"
           "典型：区域入侵 → 视觉大模型(判定) → 场景分流(hit) → 告警。\n"
           "坑：模型必须返回 JSON，后端会兼容 Markdown 代码块和前后说明；「使用方式」里理解只提取字段、判定只输出场景状态；图像来源要选对——区域入侵/越线复核应选「标注整帧」或「标注当前图像」，才能把框和区域画给模型看。",
    "scene": "作用：根据视觉大模型返回的场景结果分流。\n"
             "输入：结构化数据（vlm 或 merge）。\n"
             "输出：命中 / 未命中 / 无法判定。\n"
             "典型：视觉大模型 → 场景分流 →(命中) 告警。\n"
             "坑：场景标识要和 vlm 里定义的 key 一致；置信度阈值决定多确定才算命中。",
    "lookup": "作用：查询外部系统（如库存、出库单），只允许只读 GET。\n"
              "输入：任意（通常带视觉大模型提取的字段）。\n"
              "输出：查到记录 / 没有记录 / 查询异常。\n"
              "典型：视觉大模型(提取箱号) → 第三方查询 → 有单/缺单。\n"
              "坑：查询参数名、字段路径、有效记录字段都要对上；外部系统失败走「查询异常」，不要当成「没有记录」。",
    "knowledge": "作用：检索知识库，为判定提供依据。\n"
                "输入：任意。\n"
                "输出：有引用 / 无引用。\n"
                "典型：知识库检索 → 视觉大模型复核。\n"
                "坑：检索词可以写死，也可以从上游字段取；无引用时要有兜底分支。",
    "record": "作用：把结果写成业务事件，供时间线和业务问数查询。\n"
              "输入：任意。\n"
              "输出：业务事件。\n"
              "典型：区域入侵 → 记录业务事件 → 时间线。\n"
              "坑：事件类型标识要唯一；「保存原图证据」会落盘原图，量大时注意磁盘。",
    "count": "作用：计数并入库；可设置阈值触发后续告警。\n"
             "输入：越线事实或任意。\n"
             "输出：计数通过 / 达到阈值。\n"
             "典型：越线检测 → 计数 →(达到阈值) 告警。\n"
             "坑：统计周期（小时/日/班次/累计）决定桶怎么切；正向/反向阈值填 0 表示不触发。",
    "review": "作用：提交人工复核，确认后才继续后续动作。\n"
              "输入：业务事件或告警。\n"
              "输出：复核单。\n"
              "典型：区域入侵 → 提交人工复核 → 通知。\n"
              "坑：下游「发送通知」的策略要选「只在人工确认后」，否则会自动发。",
    "alarm": "作用：生成告警，进入报警管理和通知流程。\n"
              "输入：任意。\n"
              "输出：告警。\n"
              "典型：区域入侵 → 生成告警 → 发送通知。\n"
              "坑：告警类型标识要出现在通知渠道的事件过滤里，否则会被静默丢弃；「须人工复核」要和通知策略配合。",
    "notify": "作用：按策略发送通知（钉钉/短信等渠道在布控里按摄像头配置）。\n"
              "输入：告警。\n"
              "输出：无。\n"
              "典型：生成告警 → 发送通知。\n"
              "坑：只接受「告警」输入；通知条件选「自动核验或人工确认后」会在自动确认时立即发，选「只在人工确认后」要等复核。",
    "sample": "作用：把当前图片按数据集落盘，供后续标注/训练使用。\n"
              "输入：任意。\n"
              "输出：无（落盘副作用）。\n"
              "典型：区域入侵 → 收集训练样本。\n"
              "坑：检测阶段的目标框会自动转成 YOLO 标签，无需在页面画框；目标数据集必须选，否则节点报错。",
}

# Human-readable output ports. Keys must match ``outputs`` exactly; the number
# on the canvas follows the declaration order in ``outputs``.
PORT_HELP = {
    "intrusion": {"out": ("区域事实", "目标进入布控区域的事实事件；接去重、记录、视觉大模型或告警。")},
    "zone_density": {"out": ("密度事实", "区域内人数超过阈值的事件；接去重、记录、视觉大模型或告警。")},
    "zone_dwell": {"out": ("滞留事实", "停留超过阈值的事件；接去重、记录、视觉大模型或告警。")},
    "zone_absence": {"out": ("离岗事实", "区域持续无人达到时长的事件；接去重、记录或告警。")},
    "line_crossing": {"out": ("越线事实", "目标跨越警戒线的事实事件；接计数、记录或告警。")},
    "zone_rule": {"out": ("规则事实", "按规则输出的区域/越线/停留/密度/离岗事实；计数规则输出去重后的轨迹。")},
    "frame": {"out": ("视频画面", "当前摄像头的原始画面，接任何视觉节点。")},
    "observe": {"out": ("连续视频帧", "保留跨帧状态时从这里进入，接跟踪、越线、滞留等节点。")},
    "motion": {
        "changed": ("有变化", "画面发生明显变化时继续；通常接 YOLO、裁剪或视觉大模型。"),
        "still": ("无变化", "画面基本不变；一般不用接，除非要做低频统计或空场判断。"),
    },
    "detect": {
        "out": ("检测结果", "目标框列表；接目标过滤、跟踪、区域在场或裁剪。"),
        "error": ("检测异常", "模型或图片不可用时输出；可接记录事件或人工复核。"),
    },
    "detect_async": {
        "out": ("二级检测结果", "二级 YOLO 的目标框列表；接过滤、跟踪或大模型复核。"),
        "error": ("检测异常", "二级模型或图片不可用时输出；可接记录事件或人工复核。"),
    },
    "filter": {"out": ("过滤后目标", "已按类别和置信度筛选的目标；接跟踪、区域在场或裁剪。")},
    "object_gate": {
        "yes": ("有目标", "当前帧至少有一个目标时继续；通常接跟踪或大模型复核。"),
        "no": ("无目标", "当前帧没有目标时走这里；一般不用接，或接离岗、空场统计。"),
    },
    "appear": {"out": ("出现事件", "目标首次出现时放行一帧；持续存在期间不重复，离开确认后重新武装。")},
    "track": {"out": ("跟踪轨迹", "带轨迹编号的目标；接区域在场、越线、滞留、方向或计数。")},
    "crop": {"out": ("目标裁剪图", "逐个目标的裁剪图；接二级 YOLO 或视觉大模型。")},
    "presence": {"out": ("区域在场", "目标是否落在布控区域；接区域入侵、滞留、密度或离岗。")},
    "area": {"out": ("区域事实", "区域命中的事实事件；接去重、记录、告警或通知。")},
    "line": {"out": ("越线事实", "目标跨越警戒线的事实事件；接计数、记录或告警。")},
    "direction": {"out": ("方向事实", "目标按指定方向运动的事实事件；接记录或告警。")},
    "dwell": {"out": ("滞留事实", "停留超过阈值的滞留事件；接记录或告警。")},
    "density": {"out": ("密度事实", "区域人数超过阈值的事件；接记录或告警。")},
    "absence": {"out": ("离岗事实", "区域持续无人达到时长的事件；接记录或告警。")},
    "interval": {"out": ("触发帧", "时间点到达时放行当前摄像头画面；可直接接视觉大模型、检测或采样节点。")},
    "cooldown": {"out": ("去重后数据", "冷却时间内只保留一次的数据；接后续分析或告警。")},
    "count_gate": {"out": ("去重轨迹", "同一轨迹只保留一次的数据；接计数或记录。")},
    "condition": {
        "yes": ("条件成立", "字段值满足比较条件时走这里；接记录、告警或通知。"),
        "no": ("条件不成立", "字段值不满足比较条件时走这里。"),
        "unknown": ("无法判断", "字段缺失或类型无法比较时走这里；通常接待核验记录。"),
    },
    "merge": {"out": ("汇合结果", "合并后的数据；用字段 branches 可以区分这一帧来自哪一路触发。")},
    "vlm": {
        "out": ("分析结果", "包含 summary、fields、scenes；接场景分流、条件分支或记录。"),
        "error": ("分析异常", "模型或图片不可用时输出；接记录事件或人工复核。"),
    },
    "scene": {
        "hit": ("场景命中", "场景状态为命中且达到置信度阈值；接告警、记录或通知。"),
        "miss": ("未命中", "场景明确判定为否；一般不用接。"),
        "unknown": ("无法判定", "证据不足或模型无法判断；接人工复核或待核验记录。"),
    },
    "lookup": {
        "found": ("查到记录", "外部系统返回有效记录；接记录、放行或后续业务判断。"),
        "missing": ("没有记录", "查询成功但没有有效记录；接缺单告警或异常记录。"),
        "unknown": ("查询异常", "外部系统失败或查询参数不足；接待核验记录。"),
    },
    "knowledge": {
        "out": ("有引用", "检索到知识库依据；接大模型复核或条件判断。"),
        "empty": ("无引用", "没有检索到知识库依据；接兜底或人工复核分支。"),
    },
    "record": {"out": ("业务事件", "已写入事件时间线的业务事件。")},
    "count": {
        "out": ("计数通过", "每次计数都会输出；继续接累计、记录或报表逻辑。"),
        "threshold": ("达到阈值", "累计计数达到设置阈值时输出；接告警或通知。"),
    },
    "review": {"out": ("复核单", "已提交人工复核的数据；确认后继续后续动作。")},
    "alarm": {"out": ("告警", "已生成的告警；接通知或人工复核。")},
}


def _expand_output_types(outputs):
    """Resolve a node's output kinds, treating ``same`` as any known type.

    ``same`` is a transparent port: it forwards whatever concrete type arrived
    upstream.  Because the concrete type is only known at compile time, the
    static editor contract must stay permissive and accept every declared type.
    """
    expanded = set()
    for kind in outputs.values():
        expanded.update(ALL if kind == "same" else (kind,))
    return expanded


def _targets_for_kinds(kinds):
    """Node types whose input contract accepts any of ``kinds``."""
    return sorted(name for name, target in NODES.items() if kinds.intersection(target["input_types"]))


def _allowed_targets(outputs):
    """Node types that can legally receive any port of this node."""
    return _targets_for_kinds(_expand_output_types(outputs))


def _allowed_targets_by_port(outputs):
    """Per-port targets so the editor can flag an individual cable."""
    by_port = {}
    for port, kind in outputs.items():
        by_port[port] = _targets_for_kinds(set(ALL) if kind == "same" else {kind})
    return by_port


def _port_label(name, port):
    entry = PORT_HELP.get(name, {}).get(port)
    return entry[0] if entry else port


def _type_description(kind):
    return f"{kind}（{INPUT_HELP.get(kind, kind)}）"


def _next_step_examples(kind, *, exclude=None, limit=3):
    """Human-readable sample targets that accept ``kind``."""
    labels = []
    for name, target in NODES.items():
        if name == exclude or kind not in target["input_types"]:
            continue
        labels.append(f"{target['label']}({name})")
        if len(labels) >= limit:
            break
    return "、".join(labels)


for _node_name, _node_definition in NODES.items():
    _node_definition["palette"] = _node_name in PALETTE_NODES
    _node_definition["description"] = NODE_HELP.get(_node_name, "")
    _node_definition["detail"] = NODE_DETAIL.get(_node_name, "")
    _node_definition["output_help"] = {
        port: {"label": label, "detail": detail}
        for port, (label, detail) in PORT_HELP.get(_node_name, {}).items()
    }
    _node_definition["input_help"] = {
        kind: INPUT_HELP.get(kind, kind) for kind in _node_definition["input_types"]
    }
    _node_definition["allowed_targets"] = _allowed_targets(_node_definition["outputs"])
    _node_definition["allowed_targets_by_port"] = _allowed_targets_by_port(_node_definition["outputs"])

EXTENSIONS = {}


def register_node(name, definition, handler, *, terminal=False, needs_image=False, external=False):
    """Register a trusted, installed Python node; canvas users configure data only."""
    if name in NODES or not _ID.fullmatch(name) or not callable(handler):
        raise ValueError(f"Invalid or duplicate node: {name}")
    if external and not definition.get("deferred"):
        raise ValueError("External nodes must be deferred")
    definition.setdefault("palette", False)
    definition.setdefault("compile_only", False)
    NODES[name] = definition
    EXTENSIONS[name] = dict(handler=handler, terminal=terminal, needs_image=needs_image, external=external)

_ID = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]{0,63}\Z")
_PATH = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]*(?:\.[a-zA-Z_0-9][a-zA-Z0-9_-]*){0,7}\Z")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})\Z")
_RESOURCE = {"model", "vlm", "connector", "dataset"}
_MAPPABLE = {"text", "textarea", "key", "path", "value"}


@dataclass
class Compiled:
    graph: dict
    order: list
    nodes: dict
    inputs: dict
    boundary: set
    deferred: set
    geometry: dict
    groups: list
    children: dict


def _fail(message, node=None):
    raise GraphError(message, node)


def _json_size(value):
    try:
        return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())
    except (TypeError, ValueError, OverflowError, RecursionError):
        _fail("配置不是合法 JSON")


def _field(value, spec, strict):
    kind = spec["kind"]
    if value is None or value == "":
        if strict and spec.get("required"):
            _fail("需要填写")
        if kind in _RESOURCE or kind in {"text", "textarea", "path", "key", "ref", "collection", "value",
                                          "mapping", "metadata"}:
            return value
    if kind in {"int", "number"}:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not spec["min"] <= value <= spec["max"] or (kind == "int" and not isinstance(value, int))):
            _fail("数值超出范围或格式不正确")
    elif kind in _RESOURCE:
        if type(value) is not int or value < 1 or value > 2**63 - 1:
            _fail("请选择有效资源")
    elif kind == "bool":
        if type(value) is not bool:
            _fail("需要布尔值")
    elif kind == "select":
        if not isinstance(value, str) or value not in spec["choices"]:
            _fail("未知选项")
    elif kind == "tags":
        if (not isinstance(value, list) or len(value) > spec.get("max_items", 64)
                or any(not isinstance(item, str) or not item.strip() or len(item) > 80 for item in value)):
            _fail("需要有限的文本列表")
        value = list(dict.fromkeys(item.strip() for item in value))
    elif kind == "scenes":
        if not isinstance(value, list) or len(value) > 16:
            _fail("最多允许 16 个场景")
        keys = set()
        for item in value:
            if (not isinstance(item, dict) or set(item) != {"key", "prompt"} or not isinstance(item["key"], str)
                    or not _ID.fullmatch(item["key"]) or item["key"] in keys or not isinstance(item["prompt"], str)
                    or not item["prompt"].strip() or len(item["prompt"]) > 400):
                _fail("场景必须有唯一标识和判定描述")
            keys.add(item["key"])
    elif kind == "value":
        if isinstance(value, (dict, list)) or _json_size(value) > 1000:
            _fail("比较值仅支持文本、数值、布尔值或 null")
    elif kind == "clock":
        if not isinstance(value, str) or len(value) > 200:
            _fail("时刻格式不正确")
        parts = [part.strip() for part in value.split(",") if part.strip()]
        if len(parts) > 24:
            _fail("每天时刻最多 24 个时间点")
        minutes = set()
        for part in parts:
            match = _CLOCK.fullmatch(part)
            if not match:
                _fail("时刻格式应为 HH:MM（24 小时制）")
            hour, minute = int(match.group(1)), int(match.group(2))
            if hour > 23 or minute > 59:
                _fail("时刻超出范围")
            minutes.add(hour * 60 + minute)
        value = ",".join(f"{item // 60:02d}:{item % 60:02d}" for item in sorted(minutes))
    elif kind in {"mapping", "metadata"}:
        if not isinstance(value, dict) or len(value) > 32:
            _fail("字段映射格式不正确")
        cleaned = {}
        for target, path in value.items():
            if (not isinstance(target, str) or not _PATH.fullmatch(target)
                    or not isinstance(path, str) or not _PATH.fullmatch(path)):
                _fail("映射目标或来源字段格式不正确")
            cleaned[target] = path
        value = cleaned
    else:
        maximum = 8000 if kind == "textarea" else 160 if kind in {"text", "path"} else 100
        if not isinstance(value, str) or len(value) > maximum:
            _fail("文本格式或长度不正确")
        value = value.strip()
        if strict and spec.get("required") and not value:
            _fail("需要填写")
        if value and kind in {"key", "ref"} and not _ID.fullmatch(value):
            _fail("标识仅接受英文字母、数字、下划线和连字符")
        if value and kind == "path" and not _PATH.fullmatch(value):
            _fail("字段路径格式错误")
    return value


_DETECT_EXPAND_FIELDS = ("track", "scope", "min_size", "fps")
_ZONE_RULE_TARGETS = {
    "intrusion": "intrusion",
    "line_crossing": "line_crossing",
    "dwell": "dwell",
    "density": "density",
    "absence": "absence",
    "count_gate": "count_gate",
}


def _unique_node_id(ident, suffix, used):
    """Deterministic child id for compile-time expansion."""
    base = f"{ident}__{suffix}"
    if len(base) > 64:
        digest = blake2b(f"{ident}:{suffix}".encode(), digest_size=6).hexdigest()
        base = f"{ident[:48]}__{digest}"
    candidate, index = base, 2
    while candidate in used:
        tail = f"_{index}"
        candidate = f"{base[:64 - len(tail)]}{tail}"
        index += 1
    used.add(candidate)
    return candidate


def _clean_new_config(ident, name, config, strict):
    """Validate fields of a compile-only node before it is rewritten."""
    spec = NODES[name]
    if not isinstance(config, dict) or config.keys() - spec["fields"].keys():
        _fail(f"{ident} 存在未知参数", node=ident)
    clean = {}
    for key, definition in spec["fields"].items():
        try:
            clean[key] = _field(config.get(key, definition["default"]), definition, strict)
        except GraphError as exc:
            _fail(f"{ident} · {definition['label']}：{exc}", node=ident)
    return clean


def _new_partial_field(ident, name, config, key, strict):
    definition = NODES[name]["fields"][key]
    try:
        return _field(config.get(key, definition["default"]), definition, strict)
    except GraphError as exc:
        _fail(f"{ident} · {definition['label']}：{exc}", node=ident)


def _expand_detect(raw, used, strict):
    ident = raw["id"]
    config = raw.get("config", {})
    extras = {key: _new_partial_field(ident, "detect", config, key, strict)
              for key in _DETECT_EXPAND_FIELDS}
    base = {key: value for key, value in config.items() if key not in _DETECT_EXPAND_FIELDS}
    nodes = [{**raw, "config": base}]
    edges, head, tail = [], ident, ident
    if extras["scope"] == "upstream":
        crop_id = _unique_node_id(ident, "crop", used)
        nodes.append(dict(id=crop_id, type="crop", x=raw.get("x", 0) - 250, y=raw.get("y", 0),
                          config={"padding": 0.15, "limit": 8}))
        edges.append((crop_id, "out", ident))
        head = crop_id
    if extras["min_size"] > 0:
        filter_id = _unique_node_id(ident, "filter", used)
        nodes.append(dict(id=filter_id, type="filter", x=raw.get("x", 0) + 250, y=raw.get("y", 0),
                          config={"labels": base.get("labels") or [],
                                  "min_score": base.get("min_score", 0.25),
                                  "min_size": extras["min_size"]}))
        edges.append((tail, "out", filter_id))
        tail = filter_id
    if extras["track"]:
        track_id = _unique_node_id(ident, "track", used)
        nodes.append(dict(id=track_id, type="track", x=raw.get("x", 0) + 500, y=raw.get("y", 0),
                          config={"iou": 0.3, "missed": 8}))
        edges.append((tail, "out", track_id))
        tail = track_id
    return nodes, head, tail, edges


def _expand_zone_rule(raw, used, strict, upstream_kind):
    ident, config = raw["id"], raw.get("config", {})
    clean = _clean_new_config(ident, "zone_rule", config, strict)
    target = _ZONE_RULE_TARGETS[clean["rule"]]
    mapped = {}
    if target in {"dwell", "absence"}:
        mapped["seconds"] = clean["seconds"]
    elif target == "density":
        mapped["count"] = clean["count"]
    if target == "intrusion":
        mapped.update(region=clean["region"], labels=clean["labels"], scope=clean["scope"],
                      grace=clean["grace"],
                      iou=clean["sensitivity"], missed=clean["missed"])
    elif target == "line_crossing":
        mapped.update(line=clean["line"], region=clean["region"], labels=clean["labels"],
                      direction=clean["direction"], once=clean["once"],
                      iou=clean["sensitivity"], missed=clean["missed"])
    if target not in {"dwell", "density", "absence"}:
        return [{**raw, "type": target, "config": mapped}], ident, []
    nodes, edges, head = [], [], ident
    if upstream_kind != "presence":
        presence_id = _unique_node_id(ident, "presence", used)
        nodes.append(dict(id=presence_id, type="presence", x=raw.get("x", 0) - 250,
                          y=raw.get("y", 0),
                          config={"region": clean["region"], "labels": clean["labels"]}))
        if upstream_kind == "tracks":
            head = presence_id
        else:
            track_id = _unique_node_id(ident, "track", used)
            nodes.append(dict(id=track_id, type="track", x=raw.get("x", 0) - 500,
                              y=raw.get("y", 0),
                              config={"iou": clean["sensitivity"], "missed": clean["missed"]}))
            edges.append((track_id, "out", presence_id))
            head = track_id
        edges.append((presence_id, "out", ident))
    nodes.append(dict(id=ident, type=target, x=raw.get("x", 0), y=raw.get("y", 0),
                      config=mapped))
    return nodes, head, edges


def _upstream_kind(ident, edges, by_id, seen=None):
    """Best-effort concrete input kind for compile-time chain insertion."""
    seen = set() if seen is None else seen
    if ident in seen:
        return None
    seen.add(ident)
    incoming = [edge for edge in edges
                if isinstance(edge, dict) and edge.get("target") == ident]
    if len(incoming) != 1:
        return None
    source, port = incoming[0].get("source"), incoming[0].get("output")
    raw = by_id.get(source)
    if not isinstance(raw, dict):
        return None
    name, config = raw.get("type"), raw.get("config") or {}
    spec = NODES.get(name)
    if spec is None:
        return None
    kind = spec["outputs"].get(port)
    if kind == "same":
        return _upstream_kind(source, edges, by_id, seen)
    if name == "detect" and config.get("track") is True:
        return "tracks"
    return kind


def _expand_output(raw, used, strict):
    ident, config = raw["id"], raw.get("config", {})
    clean = _clean_new_config(ident, "output", config, strict)
    selected = [name for name in ("record", "alarm", "notify", "review", "sample") if clean[name]]
    if not selected:
        _fail(f"{ident} · 事件输出至少需要勾选一个动作", node=ident)
    if clean["notify"] and not clean["alarm"]:
        _fail(f"{ident} · 推送通知需要同时勾选「生成告警」", node=ident)
    mapping = clean.get("input_map") or {}
    nodes, built, edges = [], {}, []

    def make(name, action_config):
        ident_new = _unique_node_id(ident, name, used)
        action_config = dict(action_config)
        inherited = {key: path for key, path in mapping.items()
                     if key in NODES[name]["fields"] and key != "input_map"}
        if inherited:
            action_config["input_map"] = inherited
        nodes.append(dict(id=ident_new, type=name, x=raw.get("x", 0), y=raw.get("y", 0),
                          config=action_config))
        built[name] = ident_new
        return ident_new

    if clean["record"]:
        make("record", {"kind": clean["kind"], "title": clean["title"],
                        "status": clean["status"], "evidence": clean["evidence"]})
    if clean["alarm"]:
        make("alarm", {"kind": clean["kind"], "title": clean["title"],
                       "severity": clean["severity"], "require_review": clean["require_review"]})
    if clean["notify"]:
        make("notify", {"policy": clean["policy"]})
    if clean["review"]:
        make("review", {})
    if clean["sample"]:
        make("sample", {"dataset": clean["dataset"], "reason": clean["reason"],
                        "metadata": clean["metadata"]})

    head, carrier = None, None
    for name in ("record", "alarm"):
        if name not in built:
            continue
        if carrier:
            edges.append((carrier, "out", built[name]))
        else:
            head = built[name]
        carrier = built[name]
    if "notify" in built:
        # 通知没有输出端口，只能作为告警之后的终止分支。
        edges.append((built["alarm"], "out", built["notify"]))
    for name in ("review", "sample"):
        if name not in built:
            continue
        if carrier:
            edges.append((carrier, "out", built[name]))
        else:
            head = built[name]
        carrier = built[name]
    return nodes, head, edges


def _expand_graph(graph, strict):
    """Expand V2 business nodes into the legacy runtime contract."""
    used = {raw.get("id") for raw in graph["nodes"]
            if isinstance(raw, dict) and isinstance(raw.get("id"), str)}
    by_id = {raw.get("id"): raw for raw in graph["nodes"] if isinstance(raw, dict)}
    nodes, internal, input_alias, output_alias = [], [], {}, {}
    for raw in graph["nodes"]:
        if not isinstance(raw, dict):
            nodes.append(raw)
            continue
        name, ident = raw.get("type"), raw.get("id")
        if name == "zone_rule" and isinstance(ident, str) and isinstance(raw.get("config", {}), dict):
            expanded, head, expanded_edges = _expand_zone_rule(
                raw, used, strict, _upstream_kind(ident, graph["edges"], by_id))
            nodes.extend(expanded)
            input_alias[ident] = head
            internal.extend(expanded_edges)
        elif name == "output" and isinstance(ident, str) and isinstance(raw.get("config", {}), dict):
            expanded, head, expanded_edges = _expand_output(raw, used, strict)
            nodes.extend(expanded)
            input_alias[ident] = head
            internal.extend(expanded_edges)
        elif name == "detect" and isinstance(ident, str) and isinstance(raw.get("config", {}), dict):
            expanded, head, tail, expanded_edges = _expand_detect(raw, used, strict)
            nodes.extend(expanded)
            input_alias[ident] = head
            output_alias[ident, "out"] = tail
            internal.extend(expanded_edges)
        else:
            nodes.append(raw)
    edges = []
    for raw in graph["edges"]:
        if not isinstance(raw, dict):
            edges.append(raw)
            continue
        edge = dict(raw)
        source, output, target = edge.get("source"), edge.get("output"), edge.get("target")
        if isinstance(source, str) and isinstance(output, str):
            edge["source"] = output_alias.get((source, output), source)
        if isinstance(target, str):
            edge["target"] = input_alias.get(target, target)
        edges.append(edge)
    edges.extend(dict(source=source, output=output, target=target)
                 for source, output, target in internal)
    return {"schema": graph.get("schema", 1), "nodes": nodes, "edges": edges}


def compile_graph(graph, *, strict=True):
    from app.workflows.extensions import load_extensions

    load_extensions()
    if (not isinstance(graph, dict) or set(graph) - {"schema", "nodes", "edges"}
            or graph.get("schema", 1) != 1
            or not isinstance(graph.get("nodes"), list) or not isinstance(graph.get("edges"), list)):
        _fail("流程需要节点列表和连线列表")
    if len(graph["nodes"]) > 64 or len(graph["edges"]) > 128 or _json_size(graph) > 160_000:
        _fail("流程大小超出限制")
    graph = _expand_graph(graph, strict)
    if len(graph["nodes"]) > 512 or len(graph["edges"]) > 2048 or _json_size(graph) > 1_000_000:
        _fail("流程展开后大小超出限制")
    nodes, edges, geometry = {}, [], {}
    for raw in graph["nodes"]:
        if not isinstance(raw, dict):
            _fail("节点格式错误")
        ident, name = raw.get("id"), raw.get("type")
        if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in nodes:
            _fail("节点标识无效或重复")
        if not isinstance(name, str) or name not in NODES:
            _fail("未知节点类型")
        spec = NODES[name]
        config = raw.get("config", {})
        if not isinstance(config, dict) or config.keys() - spec["fields"].keys():
            _fail(f"{ident} 存在未知参数")
        clean = {}
        for key, definition in spec["fields"].items():
            try:
                clean[key] = _field(config.get(key, definition["default"]), definition, strict)
            except GraphError as exc:
                if strict and key == "model" and name in {"detect", "detect_async"}:
                    _fail(f"「{spec['label']}」({ident}) 未选择检测模型（model），请在节点配置里选择模型",
                          node=ident)
                _fail(f"{ident} · {definition['label']}：{exc}", node=ident)
            if definition.get("geometry") and clean[key]:
                previous = geometry.setdefault(clean[key], definition["geometry"])
                if previous != definition["geometry"]:
                    _fail(f"布控参数 {clean[key]} 的几何类型冲突", node=ident)
        for target, path in (clean.get("input_map") or {}).items():
            definition = spec["fields"].get(target)
            if definition is None:
                _fail(f"{ident} · 输入映射：未知参数 {target}", node=ident)
            if definition["kind"] not in _MAPPABLE:
                _fail(f"{ident} · 输入映射：{definition['label']} 不支持从上游字段映射", node=ident)
        if name == "detect":
            # 这些是面板契约字段，已经展开成独立节点，运行时检测节点不再保留。
            for key in _DETECT_EXPAND_FIELDS:
                clean.pop(key, None)
        pos = []
        for axis in ("x", "y"):
            coord = raw.get(axis, 0)
            if type(coord) not in (int, float) or not -20000 <= coord <= 20000:
                _fail(f"{ident} 坐标不合法", node=ident)
            pos.append(round(coord))
        nodes[ident] = dict(id=ident, type=name, config=clean, x=pos[0], y=pos[1])
    if strict:
        frames = sum(item["type"] in {"frame", "observe"} for item in nodes.values())
        if frames > 1:
            _fail("流程只能包含一个视频输入或连续视频输入节点")
        if not frames and not any(item["type"] == "interval" for item in nodes.values()):
            _fail("流程至少需要一个视频输入、连续视频输入或定时触发入口")
    incoming, outgoing, seen = defaultdict(list), defaultdict(list), set()
    input_ports = set()
    for edge in graph["edges"]:
        if not isinstance(edge, dict):
            _fail("连线格式错误")
        source, output, target = (edge.get(key) for key in ("source", "output", "target"))
        if any(not isinstance(key, str) for key in (source, target, output)) or source not in nodes or target not in nodes:
            _fail("连线指向未知节点")
        if output not in NODES[nodes[source]["type"]]["outputs"]:
            _fail(f"{source} 没有输出端口 {output}")
        if nodes[target]["type"] in {"frame", "observe"}:
            _fail(f"「{NODES[nodes[target]['type']]['label']}」({target}) 是流程入口，不能有输入",
                  node=target)
        if nodes[target]["type"] != "merge":
            if target in input_ports:
                _fail(f"「{NODES[nodes[target]['type']]['label']}」({target}) 只能连接一个输入，"
                      f"请先使用「分支汇合」(merge) 节点", node=target)
            input_ports.add(target)
        if (source, output, target) in seen:
            _fail("连线重复")
        seen.add((source, output, target))
        edges.append(dict(source=source, output=output, target=target))
        incoming[target].append((source, output))
        outgoing[source].append(target)
    order = []
    degree = {ident: len(incoming[ident]) for ident in nodes}
    ready = deque(ident for ident, count in degree.items() if not count)
    while ready:
        ident = ready.popleft()
        order.append(ident)
        for target in outgoing[ident]:
            degree[target] -= 1
            if degree[target] == 0:
                ready.append(target)
    if len(order) != len(nodes):
        _fail("流程不能包含循环")
    ports, boundary, deferred, conditional = {}, set(), set(), set()
    for ident in order:
        item = nodes[ident]
        name, config = item["type"], item["config"]
        spec = NODES[name]
        sources = incoming[ident]
        if strict and name not in {"frame", "observe", "interval"} and not sources:
            _fail(f"「{spec['label']}」({ident}) 未连接输入", node=ident)
        if name != "merge" and len(sources) > 1:
            _fail(f"「{spec['label']}」({ident}) 有多个输入，请先使用「分支汇合」(merge) 节点", node=ident)
        if strict and name == "merge" and len(sources) < 2:
            _fail(f"「{spec['label']}」({ident}) 至少需要两个输入，把两路以上分支汇合后再继续", node=ident)
        source_types = {ports.get((source, port)) for source, port in sources} - {None}
        mismatches = [(source, port, ports.get((source, port))) for source, port in sources
                      if ports.get((source, port)) is not None
                      and ports.get((source, port)) not in spec["input_types"]]
        if strict and mismatches:
            source, port, kind = mismatches[0]
            source_name = nodes[source]["type"]
            expected = "、".join(_type_description(item) for item in spec["input_types"]) or "无输入"
            examples = _next_step_examples(kind, exclude=source_name)
            message = (f"节点 {source}（{NODES[source_name]['label']}）的端口 {port}"
                       f"（{_port_label(source_name, port)}，输出类型 {_type_description(kind)}）"
                       f"不能接入 {ident}（{spec['label']}）：该节点只接受 {expected}")
            hint = _INPUT_HINTS.get(name)
            if hint:
                message += f"；{hint}"
            if examples:
                message += f"。可改接：{examples}"
            _fail(message, node=ident)
        after_async = any(source in deferred for source, _ in sources)
        if spec["deferred"] or after_async:
            if spec["continuous"] or name == "track":
                _fail(f"「{spec['label']}」({ident}) 需要有序采样，请放在异步节点之前", node=ident)
            deferred.add(ident)
            if spec["deferred"] or any(source not in deferred for source, _ in sources):
                boundary.add(ident)
        if any(source in conditional or (nodes[source]["type"] in {"motion", "object_gate", "condition", "interval", "cooldown"})
               for source, _ in sources):
            conditional.add(ident)
        if strict and name in {"dwell", "absence", "density", "area", "track", "line", "direction",
                               "intrusion", "zone_density", "zone_dwell", "zone_absence", "line_crossing"} \
                and ident in conditional:
            _fail(f"「{spec['label']}」({ident}) 需要连续观测，不能接在抽样或条件过滤之后", node=ident)
        if strict and name == "vlm" and any(not _ID.fullmatch(key) for key in config["fields_out"]):
            _fail(f"「{spec['label']}」({ident}) 提取字段须使用英文标识", node=ident)
        if strict and name in {"dwell", "absence", "density", "area"} and source_types == {"presence"}:
            source = sources[0][0]
            if nodes[source]["type"] == "presence" and any(ports.get(item) != "tracks" for item in incoming[source]):
                _fail(f"「{spec['label']}」({ident}) 需要多帧跟踪后的区域在场数据", node=ident)
        if strict and name == "area" and config["scope"] == "track" and source_types == {"presence"}:
            source = sources[0][0]
            if nodes[source]["type"] == "presence" and any(ports.get(item) != "tracks" for item in incoming[source]):
                _fail(f"「{spec['label']}」({ident}) 的逐目标去重需要多帧跟踪", node=ident)
        for port, kind in spec["outputs"].items():
            ports[ident, port] = next(iter(source_types), None) if kind == "same" else kind
    if strict and not any(nodes[ident]["type"] in {"record", "count", "alarm", "sample"}
                          or EXTENSIONS.get(nodes[ident]["type"], {}).get("terminal") for ident in order):
        _fail("流程至少需要一个记录、计数、告警或采样动作")
    if strict:
        for ident, item in nodes.items():
            if item["type"] == "line" and item["config"]["once"]:
                count_input = next((edge["target"] for edge in edges if edge["source"] == ident
                                    and edge["output"] == "out" and nodes[edge["target"]]["type"] == "count"), None)
                if count_input:
                    _fail("越线计数需每次穿越计数，不能启用越线单次告警去重", node=ident)
    lane_by_node = {ident: ("external" if nodes[ident]["type"] in {"vlm", "lookup", "knowledge", "detect", "detect_async"}
                            or EXTENSIONS.get(nodes[ident]["type"], {}).get("external") else "local")
                    for ident in deferred}
    groups, group_by_node, remaining = [], {}, set(deferred)
    for ident in order:
        if ident not in remaining:
            continue
        lane = lane_by_node[ident]
        component, pending = set(), [ident]
        while pending:
            current = pending.pop()
            if current not in remaining or lane_by_node[current] != lane:
                continue
            remaining.remove(current)
            component.add(current)
            pending.extend(target for target in outgoing[current]
                           if target in deferred and lane_by_node[target] == lane)
            pending.extend(source for source, _ in incoming[current]
                           if source in deferred and lane_by_node[source] == lane)
        members = [item for item in order if item in component]
        group_id = "g_" + blake2b("\0".join(members).encode(), digest_size=12).hexdigest()
        groups.append(dict(id=group_id, nodes=members, lane=lane))
        group_by_node.update({item: group_id for item in component})
    for group in groups:
        component = set(group["nodes"])
        group["entries"] = [(source, port, target) for target in component
                            for source, port in incoming[target] if source not in component]
        group["exits"] = [(edge["source"], edge["output"], edge["target"]) for edge in edges
                          if edge["source"] in component and edge["target"] in deferred
                          and edge["target"] not in component]
        group["next"] = list(dict.fromkeys(group_by_node[target] for _, _, target in group["exits"]))
        group["root_entries"] = [item for item in group["entries"] if item[0] not in deferred]
    by_id = {group["id"]: group for group in groups}
    for group in groups:
        reachable, pending = {group["id"]}, list(group["next"])
        while pending:
            current = pending.pop()
            if current in reachable:
                continue
            reachable.add(current)
            pending.extend(by_id[current]["next"])
        members = [ident for key in reachable for ident in by_id[key]["nodes"]]
        group["needs_image"] = any(nodes[ident]["type"] in {"vlm", "alarm", "sample", "detect", "detect_async"}
                                    or EXTENSIONS.get(nodes[ident]["type"], {}).get("needs_image")
                                    or nodes[ident]["type"] == "record" and nodes[ident]["config"]["evidence"]
                                    for ident in members)
        merge_modes = {nodes[ident]["config"]["mode"] for key in reachable for ident in by_id[key]["nodes"]
                       if nodes[ident]["type"] == "merge"}
        group["join_mode"] = "any" if "any" in merge_modes and "all" not in merge_modes else "all"
        group["join_required"] = "all" in merge_modes
    return Compiled({"schema": 1, "nodes": list(nodes.values()), "edges": edges}, order, nodes,
                    dict(incoming), boundary, deferred, geometry, groups, dict(outgoing))


def validate_graph(graph):
    """Read-only contract check for the editor's "validate before save" action.

    Runs the same strict compiler the runtime uses and reports the first
    user-actionable problem together with the node it belongs to.  The graph is
    never normalized, mutated or persisted.
    """
    try:
        compile_graph(graph, strict=True)
    except GraphError as exc:
        return {"ok": False, "errors": [{"node": exc.node or "", "message": str(exc)}],
                "warnings": []}
    return {"ok": True, "errors": [], "warnings": []}


MAX_SLOT_AREAS = 8
OVERRIDE_KEYS = {"min_score", "seconds", "grace", "iou", "count", "tolerance", "displacement",
                 "angle", "direction", "once"}


def slot_shapes(value):
    """Return one slot's shapes. A slot holds one shape or a list of shapes."""
    if not isinstance(value, list) or not value:
        return []
    first = value[0]
    if isinstance(first, list) and first and isinstance(first[0], (int, float)):
        return [value]
    return [item for item in value if isinstance(item, list) and item]


def _clean_points(points, shape, key):
    valid = isinstance(points, list) and (len(points) == 2 if shape == "line" else 3 <= len(points) <= 32)
    if not valid or any(not isinstance(point, list) or len(point) != 2 or
                        any(type(value) not in (float, int) or not 0 <= value <= 1 for value in point)
                        for point in points):
        _fail(f"{key} 需要有效的{('方向线' if shape == 'line' else '区域')}")
    if len({tuple(point) for point in points}) != len(points):
        _fail(f"{key} 不可包含重合坐标")
    if shape == "polygon":
        pairs = zip(points, points[1:] + points[:1])
        area = abs(sum(left[0] * right[1] - right[0] * left[1] for left, right in pairs))
        if not math.isfinite(area) or area < 1e-6:
            _fail(f"{key} 区域面积过小")
    return [[round(value, 6) for value in point] for point in points]


def inspect_geometry(required, geometry):
    """Validate the drawn slots and report the ones left blank.

    Blank slots are allowed: the node that needs them is simply not evaluated
    for that camera. Malformed shapes still raise so typos never reach runtime.
    """
    if geometry is None:
        geometry = {}
    if not isinstance(geometry, dict) or len(geometry) > 32:
        _fail("布控区域配置无效")
    clean, missing = {}, []
    for key, shape in required.items():
        value = geometry.get(key)
        if not isinstance(value, list) or not value:
            missing.append(key)
            continue
        multiple = isinstance(value[0], list) and bool(value[0]) and isinstance(value[0][0], list)
        if not multiple:
            clean[key] = _clean_points(value, shape, key)
            continue
        if len(value) > MAX_SLOT_AREAS:
            _fail(f"{key} 最多支持 {MAX_SLOT_AREAS} 个区域")
        clean[key] = [_clean_points(item, shape, key) for item in value]
    return clean, missing


def check_geometry(required, geometry):
    clean, missing = inspect_geometry(required, geometry)
    if missing:
        _fail(f"{missing[0]} 需要有效的{'方向线' if required[missing[0]] == 'line' else '区域'}")
    return clean


def check_overrides(compiled, overrides):
    """Validate binding-level parameter overrides against the published graph.

    Supported shapes:

    * ``{"node_id": {"field": value}}`` — per-node override, the only shape the
      editor writes.  Two nodes of the same type can therefore carry different
      thresholds on the same camera.
    * ``{"field": value}`` — legacy global override, expanded to every node that
      declares the field.  Kept so old published bindings keep working.
    """
    if overrides is None:
        return {}
    if not isinstance(overrides, dict) or len(overrides) > 64:
        _fail("布控级参数无效")
    clean = {}
    for key, value in overrides.items():
        if key in compiled.nodes and isinstance(value, dict):
            if len(value) > 16:
                _fail("布控级参数过多")
            spec_fields = NODES[compiled.nodes[key]["type"]]["fields"]
            node_clean = {}
            for field_key, field_value in value.items():
                if field_key not in OVERRIDE_KEYS:
                    _fail(f"不支持覆盖参数 {field_key}")
                definition = spec_fields.get(field_key)
                if definition is None:
                    _fail(f"节点 {key} 没有参数 {field_key}")
                try:
                    node_clean[field_key] = _field(field_value, definition, strict=True)
                except GraphError as exc:
                    _fail(f"布控级参数 {definition['label']}：{exc}")
            if node_clean:
                clean[key] = node_clean
            continue
        if key not in OVERRIDE_KEYS:
            _fail(f"不支持覆盖参数 {key}")
        targets = [ident for ident, item in compiled.nodes.items()
                   if key in NODES[item["type"]]["fields"]]
        if not targets:
            _fail(f"当前流程没有节点使用参数 {key}")
        for ident in targets:
            definition = NODES[compiled.nodes[ident]["type"]]["fields"][key]
            try:
                clean.setdefault(ident, {})[key] = _field(value, definition, strict=True)
            except GraphError as exc:
                _fail(f"布控级参数 {definition['label']}：{exc}")
    return clean
