"""Editable starting graphs; the runtime does not special-case templates."""


def make_graph(rows, links):
    return {
        "schema": 1,
        "nodes": [dict(id=ident, type=kind, x=32 + 250 * column, y=32 + 200 * row, config=config)
                  for ident, kind, column, row, config in rows],
        "edges": [dict(source=source, output=port, target=target) for source, port, target in links],
    }


_FRAME = ("camera", "frame", 0, 0, {})
_TRACKS = [_FRAME, ("detector", "detect", 1, 0, {"labels": ["person"]}), ("tracker", "track", 2, 0, {})]
_TRACK_LINKS = [("camera", "out", "detector"), ("detector", "out", "tracker")]


def rule(kind, title, *, count=False, threshold=False):
    rows, links = _TRACKS[:], _TRACK_LINKS[:]
    source, index = "tracker", 3
    if kind in {"area", "dwell", "density", "absence"}:
        rows.append(("region", "presence", index, 0, {}))
        links.append((source, "out", "region"))
        source, index = "region", index + 1
    rows.append(("rule", kind, index, 0, {}))
    links.append((source, "out", "rule"))
    source, port, index = "rule", "out", index + 1
    if kind in {"area", "dwell", "absence", "density"}:
        # 区域类告警按“同一布控”节流，避免同一区域反复进出时每分钟刷一条告警。
        rows.append(("throttle", "cooldown", index, 0, {"seconds": 300, "scope": "binding"}))
        links.append((source, port, "throttle"))
        source, port, index = "throttle", "out", index + 1
    if count:
        rows.append(("counter", "count", index, 0, {"metric": "passages", "forward": 50 if threshold else 0}))
        links.append((source, port, "counter"))
        source, port, index = "counter", "threshold", index + 1
    if not count or threshold:
        alarm_kind = {"area": "entered_zone", "line": "line_count" if count else "line_cross"}.get(kind, kind)
        rows += [("alarm", "alarm", index, 0, {"kind": alarm_kind, "title": title}),
                 ("notify", "notify", index + 1, 0, {})]
        links += [(source, port, "alarm"), ("alarm", "out", "notify")]
    return make_graph(rows, links)


_INTRUSION_SCENE = {
    "key": "intrusion",
    "prompt": "画面中的人员是否正在实施区域入侵（翻越围栏、闯入警戒区、破坏设施等）？",
}


def area_v2():
    """9 节点业务契约：检测 → 区域规则(入侵) → 大模型判定 → 事件输出。"""
    return make_graph(
        [_FRAME,
         ("detector", "detect", 1, 0, {"labels": ["person"]}),
         ("rule", "zone_rule", 2, 0, {"rule": "intrusion", "region": "region",
                                      "labels": ["person"], "grace": 3}),
         ("vision", "vlm", 3, 0, {
             "mode": "judge",
             "prompt": "只根据画面中可见的证据判断。人员进入划定区域本身不算入侵，"
                       "只有出现翻越、破坏、闯入禁区等明确行为才判 yes；看不清输出 unknown。",
             "scenes": [_INTRUSION_SCENE]}),
         ("output", "output", 4, 0, {"record": True, "alarm": True, "notify": True,
                                     "kind": "entered_zone", "title": "区域入侵"})],
        [("camera", "out", "detector"), ("detector", "out", "rule"),
         ("rule", "out", "vision"), ("vision", "out", "output")])


def people_count_v2():
    """9 节点业务契约：检测 → 区域规则(计数去重) → 事件输出。"""
    return make_graph(
        [_FRAME,
         ("detector", "detect", 1, 0, {"labels": ["person"]}),
         ("rule", "zone_rule", 2, 0, {"rule": "count_gate", "region": "region",
                                      "labels": ["person"]}),
         ("output", "output", 3, 0, {"record": True, "kind": "people_count",
                                     "title": "人员计数"})],
        [("camera", "out", "detector"), ("detector", "out", "rule"),
         ("rule", "out", "output")])


def smoking_v2():
    """9 节点业务契约：检测(人) → 检测(裁剪, 抽烟) → 大模型判定 → 事件输出。"""
    return make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("smoke", "detect", 2, 0, {"labels": ["smoking"], "scope": "upstream",
                                    "min_score": 0.3}),
         ("vision", "vlm", 3, 0, {
             "mode": "judge",
             "prompt": "只根据画面中人物手部、口部附近的可见证据判断是否正在吸烟；电子烟也算。"
                       "看不清时输出 unknown，不猜测。",
             "scenes": [{"key": "smoking", "prompt": "画面中的人是否正在吸烟？仅手持烟盒不算。"}]}),
         ("output", "output", 4, 0, {"record": True, "alarm": True, "notify": True,
                                     "kind": "smoking", "title": "抽烟识别"})],
        [("camera", "out", "person"), ("person", "out", "smoke"),
         ("smoke", "out", "vision"), ("vision", "out", "output")])


def templates():
    items = [
        ("blank", "空白流程", make_graph([_FRAME], [])),
        ("area", "区域入侵", area_v2()),
        ("people_count", "人员计数", people_count_v2()),
        ("smoking", "抽烟识别", smoking_v2()),
        ("line", "越线告警", rule("line", "正向越线")),
        ("count", "通行计数", rule("line", "通行计数", count=True)),
        ("count_alarm", "计数超限", rule("line", "通行量超限", count=True, threshold=True)),
        ("direction", "方向入侵", rule("direction", "方向入侵")),
        ("density", "密度报警", rule("density", "区域人数超限")),
        ("dwell", "滞留报警", rule("dwell", "区域滞留")),
        ("absence", "离岗检测", rule("absence", "持续无人")),
    ]
    line_template = next(item for item in items if item[0] == "line")
    line_template[2]["nodes"][3]["config"]["direction"] = "forward"
    line_template[2]["nodes"][3]["config"]["once"] = True
    items.insert(6, ("vehicle_count", "车辆进出计数", make_graph(
        [_FRAME,
         ("vehicle", "detect", 1, 0, {"labels": ["car", "truck", "bus"]}),
         ("tracker", "track", 2, 0, {}),
         ("crossing", "line", 3, 0, {"direction": "forward"}),
         ("counter", "count", 4, 0, {"metric": "vehicle_passages",
                                     "labels": ["car", "truck", "bus"]})],
        [("camera", "out", "vehicle"), ("vehicle", "out", "tracker"),
         ("tracker", "out", "crossing"), ("crossing", "out", "counter")])))
    smoke = {"key": "smoking", "prompt": "画面中目标是否有明确的吸烟动作？仅手靠近嘴不算，无法确定标 unknown。"}
    vision = ("vision", "vlm", 4, 1, {"prompt": "仅根据可见证据分析。", "mode": "judge", "scenes": [smoke]})
    items.append(("vlm", "画面变化后多场景识别", make_graph(
        [_FRAME, ("motion", "motion", 1, 0, {}), ("vision", "vlm", 2, 0, {
            **vision[4], "scenes": [smoke, {"key": "blocked_exit", "prompt": "画面是否有清晰可见的物品堵塞应急通道？"}]}),
         ("scene", "scene", 3, 0, {"key": "smoking"}),
         ("record", "record", 4, 0, {"kind": "smoking", "title": "吸烟线索"}),
         ("exit_scene", "scene", 3, 1, {"key": "blocked_exit"}),
         ("exit_record", "record", 4, 1, {"kind": "blocked_exit", "title": "通道堵塞线索"})],
        [("camera", "out", "motion"), ("motion", "changed", "vision"), ("vision", "out", "scene"),
         ("scene", "hit", "record"), ("vision", "out", "exit_scene"), ("exit_scene", "hit", "exit_record")])))
    items.append(("event_timer", "事件触发 + 定时巡检", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("present", "appear", 2, 0, {"grace": 5}),
         ("event_vision", "vlm", 3, 0, {
             "mode": "judge",
             "prompt": "只根据画面中可见的证据判断场景是否成立，看不清输出 unknown，不猜测。",
             "scenes": [{"key": "unsafe", "prompt": "画面中是否存在需要立即处置的违规或危险情况？"}]}),
         ("event_scene", "scene", 4, 0, {"key": "unsafe"}),
         ("event_alarm", "alarm", 5, 0, {"kind": "event_trigger", "title": "事件触发告警", "require_review": True}),
         ("event_notify", "notify", 6, 0, {}),
         ("timer", "interval", 1, 1, {"mode": "interval", "seconds": 600}),
         ("patrol_vision", "vlm", 2, 1, {
             "mode": "judge",
             "prompt": "这是一次定时巡检，请只根据当前画面给出结论，看不清输出 unknown。",
             "scenes": [{"key": "patrol_issue", "prompt": "现场是否存在需要记录的异常（通道堵塞、人员未戴安全帽、明火烟雾等）？"}]}),
         ("patrol_scene", "scene", 3, 1, {"key": "patrol_issue"}),
         ("patrol_record", "record", 4, 1, {"kind": "patrol", "title": "定时巡检记录", "evidence": True})],
        [("camera", "out", "person"), ("person", "out", "present"), ("present", "out", "event_vision"),
                        ("event_vision", "out", "event_scene"), ("event_scene", "hit", "event_alarm"),
                        ("event_alarm", "out", "event_notify"),
                        ("timer", "out", "patrol_vision"),
         ("patrol_vision", "out", "patrol_scene"), ("patrol_scene", "hit", "patrol_record")])))
    items.append(("timer_patrol", "仅定时巡检", make_graph(
        [("timer", "interval", 0, 0, {"mode": "interval", "seconds": 600}),
         ("vision", "vlm", 1, 0, {
             "mode": "judge",
             "prompt": "这是一次定时巡检，请只根据当前画面给出结论，看不清输出 unknown。",
             "scenes": [{"key": "patrol_issue", "prompt": "现场是否存在需要记录的异常（通道堵塞、人员未戴安全帽、明火烟雾等）？"}]}),
         ("scene", "scene", 2, 0, {"key": "patrol_issue"}),
         ("record", "record", 3, 0, {"kind": "patrol", "title": "定时巡检记录", "evidence": True})],
        [("timer", "out", "vision"), ("vision", "out", "scene"), ("scene", "hit", "record")])))
    items.append(("dual_trigger", "双触发汇合：事件 + 定时巡检", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("present", "appear", 2, 0, {"grace": 5}),
         ("timer", "interval", 2, 1, {"mode": "interval", "seconds": 600}),
         ("join", "merge", 3, 0, {"mode": "any"}),
         ("vision", "vlm", 4, 0, {
             "mode": "judge",
             "prompt": "画面可能来自事件触发，也可能来自定时巡检。只根据画面中可见的证据判断，看不清输出 unknown。",
             "scenes": [{"key": "issue", "prompt": "画面中是否存在需要处置的异常（违规、危险或通道堵塞）？"}]}),
         ("scene", "scene", 5, 0, {"key": "issue", "min_score": 0.7}),
         ("record", "record", 6, 0, {"kind": "event_or_patrol", "title": "事件／巡检命中",
                                      "status": "observed", "evidence": True})],
        [("camera", "out", "person"), ("person", "out", "present"), ("present", "out", "join"),
         ("timer", "out", "join"), ("join", "out", "vision"),
         ("vision", "out", "scene"), ("scene", "hit", "record")])))
    items.append(("cascade", "人员计数与多级吸烟复核", make_graph(
        _TRACKS + [("crossing", "line", 3, 0, {}), ("counter", "count", 4, 0, {"metric": "people_passages"}),
                   ("crops", "crop", 2, 1, {}),
                   ("throttle", "cooldown", 3, 1, {"scope": "target", "seconds": 20}),
                   ("smoke_model", "detect_async", 4, 1, {}),
                   ("candidates", "object_gate", 5, 1, {}),
                   ("vision", "vlm", 6, 1, vision[4]), ("scene", "scene", 7, 1, {"key": "smoking"}),
                   ("alarm", "alarm", 8, 1, {"kind": "smoking", "title": "吸烟复核命中", "require_review": True}),
                   ("notify", "notify", 9, 1, {}),
                   ("interval", "interval", 1, 2, {"seconds": 300}), ("sample", "sample", 2, 2, {"reason": "常态采样"})],
        _TRACK_LINKS + [("tracker", "out", "crossing"), ("crossing", "out", "counter"),
                        ("tracker", "out", "crops"), ("crops", "out", "throttle"),
                        ("throttle", "out", "smoke_model"), ("smoke_model", "out", "candidates"),
                        ("candidates", "yes", "vision"), ("vision", "out", "scene"), ("scene", "hit", "alarm"),
                        ("alarm", "out", "notify"), ("camera", "out", "interval"), ("interval", "out", "sample")])))
    items.append(("office_smoking", "办公室禁烟复核", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("tracker", "track", 2, 0, {}),
         ("crops", "crop", 3, 0, {"limit": 4}),
         ("smoke_model", "detect_async", 4, 0, {"labels": ["smoking"]}),
         ("candidates", "object_gate", 5, 0, {}),
         ("vision", "vlm", 6, 0, {
             "mode": "judge",
             "prompt": "只根据画面中人物手部、口部附近的可见证据判断是否正在吸烟；电子烟也算。看不清时输出 unknown，不猜测。",
             "scenes": [{"key": "smoking", "prompt": "画面中的人是否正在吸烟？仅手持烟盒不算。"}]}),
         ("smoking_scene", "scene", 7, 0, {"key": "smoking", "min_score": 0.7}),
         ("alarm", "alarm", 8, 0, {"kind": "office_smoking", "title": "办公室吸烟", "require_review": False}),
         ("notify", "notify", 9, 0, {}),
         ("sample", "sample", 9, 1, {"reason": "办公室吸烟复核命中"})],
        [("camera", "out", "person"), ("person", "out", "tracker"), ("tracker", "out", "crops"),
         ("crops", "out", "smoke_model"), ("smoke_model", "out", "candidates"),
         ("candidates", "yes", "vision"), ("vision", "out", "smoking_scene"),
         ("smoking_scene", "hit", "alarm"), ("alarm", "out", "notify"), ("alarm", "out", "sample")])))
    items.append(("confidence_review", "置信度分流：自动报警 + 人工复核", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("vision", "vlm", 2, 0, {
             "mode": "judge",
             "prompt": "只根据画面中人物手部、口部附近的可见证据判断是否正在吸烟；看不清时输出 unknown，不猜测。",
             "scenes": [{"key": "smoking", "prompt": "画面中的人是否正在吸烟？仅手持烟盒不算。"}]}),
         ("smoking_scene", "scene", 3, 0, {"key": "smoking", "min_score": 0.5}),
         ("confidence", "condition", 4, 0, {"path": "vision.scenes.smoking.score",
                                            "op": "ge", "value": 0.85}),
         ("alarm", "alarm", 5, 0, {"kind": "smoking_high", "title": "高置信度吸烟告警",
                                   "require_review": False}),
         ("notify", "notify", 6, 0, {"policy": "confirmed"}),
         ("merge", "merge", 4, 1, {"mode": "any"}),
         ("pending", "record", 5, 1, {"kind": "smoking_review", "title": "吸烟待人工复核",
                                      "status": "pending"})],
        [("camera", "out", "person"), ("person", "out", "vision"), ("vision", "out", "smoking_scene"),
         ("smoking_scene", "hit", "confidence"), ("confidence", "yes", "alarm"), ("alarm", "out", "notify"),
         ("confidence", "no", "merge"), ("smoking_scene", "unknown", "merge"), ("merge", "out", "pending")])))
    items.append(("warehouse", "搬箱出库核验", make_graph(
        _TRACKS + [("exit", "line", 3, 0, {"direction": "forward"}),
                   ("vision", "vlm", 4, 0, {"prompt": "只识别实际可见的箱码。看不清填 null，不猜测。", "mode": "both",
                                            "scenes": [{"key": "carrying", "prompt": "目标是否抱着纸箱出门？"}],
                                            "fields_out": ["box_code"]}),
                   ("carrying", "scene", 5, 0, {"key": "carrying"}), ("orders", "lookup", 6, 0, {}),
                   ("verified", "record", 7, 0, {"kind": "dispatch", "title": "有效出库单", "status": "confirmed"}),
                   ("alarm", "alarm", 7, 1, {"kind": "dispatch_missing", "title": "没有有效出库单", "require_review": True}),
                   ("notify", "notify", 8, 1, {}), ("merge", "merge", 7, 2, {}),
                   ("pending", "record", 8, 2, {"kind": "dispatch_pending", "title": "出库待核验", "status": "pending"})],
        _TRACK_LINKS + [("tracker", "out", "exit"), ("exit", "out", "vision"), ("vision", "out", "carrying"),
                        ("carrying", "hit", "orders"), ("orders", "found", "verified"), ("orders", "missing", "alarm"),
                        ("alarm", "out", "notify"), ("orders", "unknown", "merge"), ("vision", "error", "merge"),
                        ("carrying", "unknown", "merge"), ("merge", "out", "pending")])))
    items.append(("area_interpret", "区域入侵：有人才解读", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"], "min_score": 0.35}),
         ("present", "appear", 2, 0, {"grace": 5}),
         ("vision", "vlm", 3, 0, {
             "mode": "understand",
             "prompt": "画面中出现了人员。请用一句话描述这个人正在做什么、位于画面什么位置、是否进入受控区域或存在异常行为。"
                       "只描述看得见的内容，看不清就说看不清。",
             "fields_out": ["behavior", "location", "risk"]}),
         ("alarm", "alarm", 4, 0, {"kind": "entered_zone", "title": "区域入侵", "require_review": False}),
         ("notify", "notify", 5, 0, {})],
        [("camera", "out", "person"), ("person", "out", "present"), ("present", "out", "vision"),
         ("vision", "out", "alarm"), ("alarm", "out", "notify")])))
    items.append(("people_entries", "进出人数统计", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("crossing", "line_crossing", 2, 0, {"line": "line", "direction": "forward"}),
         ("counter", "count", 3, 0, {"metric": "people_entries", "direction": "forward",
                                     "period": "day", "once": True})],
        [("camera", "out", "person"), ("person", "out", "crossing"),
         ("crossing", "out", "counter")])))
    items.append(("area_vlm_judge", "区域入侵：VLM 判定", make_graph(
        [_FRAME,
         ("person", "detect", 1, 0, {"labels": ["person"]}),
         ("intrusion", "intrusion", 2, 0, {"region": "intrusion", "labels": ["person"],
                                            "scope": "track", "grace": 3}),
         ("vision", "vlm", 3, 0, {
             "mode": "judge",
             "prompt": "只根据画面中可见的证据判断。人员进入划定区域本身不算入侵，"
                       "只有出现翻越、破坏、闯入禁区等明确行为才判 yes；看不清输出 unknown。",
             "scenes": [{"key": "intrusion",
                         "prompt": "画面中的人员是否正在实施区域入侵（翻越围栏、闯入警戒区、破坏设施等）？"}]}),
         ("verdict", "scene", 4, 0, {"key": "intrusion", "min_score": 0.6}),
         ("alarm", "alarm", 5, 0, {"kind": "entered_zone", "title": "区域入侵", "require_review": False}),
         ("notify", "notify", 6, 0, {})],
        [("camera", "out", "person"), ("person", "out", "intrusion"),
         ("intrusion", "out", "vision"), ("vision", "out", "verdict"),
         ("verdict", "hit", "alarm"), ("alarm", "out", "notify")])))
    return [dict(key=key, label=label, description=TEMPLATE_HELP.get(key, ""),
                 tags=TEMPLATE_TAGS.get(key, []), graph=graph)
            for key, label, graph in items]


TEMPLATE_TAGS = {
    "event_timer": ["双触发"],
    "dual_trigger": ["双触发", "汇合"],
    "confidence_review": ["置信度分流"],
}


TEMPLATE_HELP = {
    "blank": "只有一个视频输入节点，适合完全自定义。",
    "area": "检测 → 区域规则(入侵) → 视觉大模型判定 → 事件输出，适合周界、危险区域；"
            "区域按摄像头各自绘制。",
    "people_count": "检测人 → 区域规则(计数去重) → 事件输出，只记录人员计数，不重复告警。",
    "smoking": "检测人 → 对目标裁剪图做抽烟检测 → 视觉大模型判定 → 事件输出，"
               "适合办公室、禁烟区复核。",
    "line": "检测目标跨越警戒线并告警，适合出入口和通道。",
    "count": "按方向统计过线数量，只计数不告警。",
    "count_alarm": "过线计数超过阈值后告警。",
    "vehicle_count": "车辆过线计数：识别 car/truck/bus，按方向累计进入或离开数量，只计数不告警。",
    "direction": "按目标运动方向判定入侵。",
    "density": "区域内人数超过阈值时告警。",
    "dwell": "目标在区域内停留超过阈值时告警。",
    "absence": "岗位持续无人时告警。",
    "vlm": "画面变化后交给视觉大模型做多场景识别，并记录线索。",
    "event_timer": "两个独立触发入口：视频输入链在目标首次出现时走 YOLO + 大模型复核告警，"
                   "目标持续存在不会重复调用；定时触发链每 10 分钟把当前画面直接送大模型做巡检记录。",
    "timer_patrol": "只有定时触发入口：每 10 分钟把当前摄像头画面直接送视觉大模型巡检，命中后写入事件。",
    "dual_trigger": "YOLO 识别到人（目标出现触发）和定时触发都汇合到同一个视觉大模型：任一触发都会分析，"
                    "汇合节点负责把两路接到一起；后续判定、记录只有一份。目标持续存在时不会每帧重复调用。",
    "cascade": "人员计数 + 裁剪 + 二级吸烟检测 + 视觉大模型复核。",
    "office_smoking": "YOLO 找人 + 逐人裁剪 + 二级吸烟检测 + 视觉大模型判定；命中后告警、通知并收集训练样本。",
    "confidence_review": "高置信度命中自动告警并通知；置信度不足或无法判定时转人工复核，避免误报直接打扰。",
    "warehouse": "抱箱出门 + 视觉大模型读箱码 + 第三方出库单核验，缺单告警。",
    "area_interpret": "YOLO 检测到人后只触发一次，把画面交给视觉大模型解读行为，再报警通知。"
                       "不做区域判定、不重复调用大模型，适合先跑通「有人就解读」的最简链路。",
    "people_entries": "检测人 + 多帧跟踪 + 越线 + 计数：按正向跨过警戒线累计进入人数，只计数不告警。",
    "area_vlm_judge": "检测人 + 多帧跟踪 + 区域在场 + 区域入侵，命中后交给视觉大模型判定是否真的入侵，"
                      "判定为是才告警并通知，区域按摄像头各自绘制。",
}
