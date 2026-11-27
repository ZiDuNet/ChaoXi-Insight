"""Frame-local DAG evaluation with typed packets and explicit observation gaps."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import blake2b
import json
import math
import re
import time
from types import SimpleNamespace
from uuid import uuid4

from app.analysis.biz_rules import cross_line_direction, direction_match
from app.analysis.tracker import IoUTracker
from app.workflows.graph import EXTENSIONS, NODES, check_overrides, compile_graph, slot_shapes


def stable_id(*parts):
    return blake2b(json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                              default=str).encode(), digest_size=16).hexdigest()


def read_path(value, path, default=None):
    for part in (path or "").split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isascii() and part.isdecimal() and int(part) < len(value):
            value = value[int(part)]
        else:
            return default
    return value


_TEMPLATE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_-]*(?:\.[a-zA-Z_0-9][a-zA-Z0-9_-]*){0,7})\s*\}\}")
_MISSING = object()


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def render_template(value, data, missing=None):
    if not isinstance(value, str) or "{{" not in value:
        return value

    def replace(match):
        path = match.group(1)
        found = read_path(data, path, _MISSING)
        if found is _MISSING:
            if missing is not None:
                missing.append(path)
            return ""
        return _text(found)

    return _TEMPLATE.sub(replace, value)


def has_template(value):
    if isinstance(value, str):
        return "{{" in value
    if isinstance(value, list):
        return any(has_template(item) for item in value)
    if isinstance(value, dict):
        return any(has_template(item) for item in value.values())
    return False


def resolve_config(name, config, data, missing=None):
    result = dict(config)
    for key, path in (config.get("input_map") or {}).items():
        found = read_path(data, path, _MISSING)
        if found is _MISSING:
            if missing is not None:
                missing.append(path)
            continue
        spec = NODES[name]["fields"].get(key)
        result[key] = found if spec and spec["kind"] == "value" else _text(found)
    for key, value in list(result.items()):
        if key in {"input_map", "metadata"}:
            continue
        if isinstance(value, str):
            result[key] = render_template(value, data, missing)
        elif isinstance(value, list) and value and all(isinstance(item, str) for item in value):
            result[key] = [render_template(item, data, missing) for item in value]
        elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            result[key] = [{name: render_template(item, data, missing) for name, item in row.items()}
                           for row in value]
    return result


@dataclass(frozen=True)
class Packet:
    kind: str
    key: str
    crop: tuple | None = None
    scope: str = ""
    lineage: str = ""
    data: dict = field(default_factory=dict)

    def alter(self, kind=None, **data):
        return replace(self, kind=kind or self.kind, data={**self.data, **data})

    def dump(self):
        return dict(kind=self.kind, key=self.key, crop=self.crop, scope=self.scope, lineage=self.lineage, data=self.data)

    @classmethod
    def load(cls, item):
        return cls(item["kind"], item["key"], tuple(item["crop"]) if item["crop"] else None,
                   item["scope"], item["lineage"], item["data"])


@dataclass
class Frame:
    id: str
    timestamp: float
    width: int
    height: int
    pixels: object = None
    cache: dict = field(default_factory=dict)

    @classmethod
    def capture(cls, pixels, timestamp):
        height, width = pixels.shape[:2]
        return cls(uuid4().hex, timestamp, width, height, pixels)

    def image(self, crop=None):
        if self.pixels is None:
            return None
        if not crop:
            return self.pixels
        left, top, right, bottom = crop
        return self.pixels[top:bottom, left:right]


def within(point, polygon):
    inside = False
    previous = polygon[-1]
    for current in polygon:
        if ((current[1] > point[1]) != (previous[1] > point[1]) and
                point[0] < (previous[0] - current[0]) * (point[1] - current[1]) /
                (previous[1] - current[1]) + current[0]):
            inside = not inside
        previous = current
    return inside


def center(item, frame):
    left, top, right, bottom = item["box"]
    return ((left + right) / (2 * frame.width), (top + bottom) / (2 * frame.height))


def filter_objects(objects, labels, score=0):
    names = {item.casefold() for item in labels}
    return [item for item in objects if item.get("score", 1) >= score and
            (not names or item.get("label", "").casefold() in names)]


def prediction_rows(data):
    return data.get("predictions", data.get("objects", []))


def compare(data, config):
    value = read_path(data, config["path"])
    operand, operation = config["value"], config["op"]
    if operation == "exists":
        return "yes" if value is not None and value != "" else "no"
    if value is None:
        return "unknown"
    try:
        if operation == "eq":
            answer = value == operand and (isinstance(value, bool) == isinstance(operand, bool))
        elif operation == "ne":
            answer = not (value == operand and (isinstance(value, bool) == isinstance(operand, bool)))
        elif operation == "contains":
            answer = operand in value
        else:
            if type(value) not in (int, float) or type(operand) not in (int, float):
                return "unknown"
            answer = {"gt": value > operand, "ge": value >= operand, "lt": value < operand,
                      "le": value <= operand}[operation]
        return "yes" if answer else "no"
    except (ValueError, TypeError):
        return "unknown"


# Business nodes are one-stop compositions of the low-level building blocks:
# track → presence → rule.  Users pick a business scenario (intrusion, density,
# dwell, absence, line crossing) instead of wiring the three implementation
# nodes by hand.  The engine keeps the same state machines underneath.
_BUSINESS_RULES = {
    "intrusion": "area",
    "zone_density": "density",
    "zone_dwell": "dwell",
    "zone_absence": "absence",
}

# YOLO 解码阶段保留足够低的候选框，真正的业务阈值由每个「目标检测」节点的
# min_score（布控里还能按摄像头覆盖）在 filter_objects 里执行。否则模型自带的
# conf_threshold=0.4 会变成硬上限，节点里把 min_score 调到 0 也永远拿不到
# 0.2~0.4 的目标，表现为“灵敏度差”。
DETECT_CONF_FLOOR = 0.05


class Evaluator:
    def __init__(self, graph, geometry, models, infer, *, fps=2, trackers=None, overrides=None,
                 force_timers=False, strict=True):
        self.compiled = compile_graph(graph, strict=strict)
        self.overrides = check_overrides(self.compiled, overrides or {})
        for ident, values in self.overrides.items():
            item = self.compiled.nodes.get(ident)
            if item is not None:
                item["config"] = {**item["config"], **values}
        self.geometry = geometry
        self.models = {}
        for key, spec in (models or {}).items():
            try:
                floor = float(spec.get("conf_threshold", 0.4))
            except (TypeError, ValueError):
                floor = 0.4
            # 同一个权重只加载一份引擎；不同业务节点用各自的 min_score 做后过滤。
            self.models[key] = ({**spec, "conf_threshold": min(floor, DETECT_CONF_FLOOR)}
                                if floor > DETECT_CONF_FLOOR else spec)
        self.infer = infer
        self.fps = fps
        self.force_timers = bool(force_timers)
        self.missing_slots = [name for name in self.compiled.geometry if not self._shapes(name)]
        self.state = {}
        self.trackers = trackers if trackers is not None else {}
        self.track_nodes = defaultdict(dict)
        self.gap = max(1.0, 2.5 / fps)

    def _shapes(self, name):
        return slot_shapes(self.geometry.get(name)) if name else []

    def fast(self, frame, *, trace=False):
        result = self._run(frame, {}, deferred=False, trace=trace)
        entries = {(source, port) for group in self.compiled.groups for source, port, _ in group["root_entries"]}
        entries.update((source, port) for group in self.compiled.groups for source, port, _ in group["entries"]
                       if source not in self.compiled.deferred)
        result.carry = [dict(source=source, port=port, packets=[packet.dump() for packet in packets])
                        for (source, port), packets in result.outputs.items()
                        if (source, port) in entries]
        return result

    def slow(self, frame, carry, adapter, *, trace=False, members=None):
        inputs = {(item["source"], item["port"]): [Packet.load(packet) for packet in item["packets"]]
                  for item in carry}
        return self._run(frame, inputs, deferred=True, adapter=adapter, trace=trace, members=members)

    def needs_image(self, members=None):
        return any(item["type"] in {"vlm", "alarm", "sample", "detect", "detect_async"} or
                   EXTENSIONS.get(item["type"], {}).get("needs_image") or
                   (item["type"] == "record" and item["config"]["evidence"])
                   for ident, item in self.compiled.nodes.items()
                   if ident in self.compiled.deferred and (members is None or ident in members))

    def debug(self, frame, adapter, *, until=None, trace=True):
        if until is not None and until not in self.compiled.nodes:
            raise ValueError("调试节点不存在")
        missing = []
        result = self._run(frame, {}, deferred=False, adapter=adapter, trace=trace,
                           members=self._ancestors(until) if until else None, mixed=True,
                           stop_after=until, missing=missing)
        result.missing = list(dict.fromkeys(missing))
        return result

    def _ancestors(self, until):
        members, pending = {until}, [until]
        while pending:
            current = pending.pop()
            for source, _ in self.compiled.inputs.get(current, ()):
                if source not in members:
                    members.add(source)
                    pending.append(source)
        return members

    def _run(self, frame, outputs, *, deferred, adapter=None, trace=False, members=None,
             mixed=False, stop_after=None, missing=None):
        states, failed = [], set()
        allowed = set(members) if members is not None else None
        for ident in self.compiled.order:
            item = self.compiled.nodes[ident]
            if ((not mixed and (ident in self.compiled.deferred) != deferred)
                    or (allowed is not None and ident not in allowed)):
                continue
            name, config = item["type"], item["config"]
            sources = self.compiled.inputs.get(ident, ())
            inputs = [outputs.get((source, port), []) for source, port in sources]
            packets = [packet for group in inputs for packet in group]
            complete = True
            error_text = ""
            started = time.perf_counter()
            resolve = bool(config.get("input_map")) or has_template(config)
            try:
                if name == "frame":
                    result = {"out": [Packet("image", frame.id)]}
                elif name == "observe":
                    result = {"out": [Packet("image", frame.id)]}
                elif name == "merge" and allowed is not None and not packets and self._merge_waiting(sources, outputs):
                    continue
                elif name == "merge" and config["mode"] == "all" and (allowed is not None or mixed):
                    joined = self._merge(inputs, sources, config["mode"])
                    result = {"out": joined}
                elif not packets and not (name == "interval" and not sources):
                    result = ({port: [] for port in NODES[name]["outputs"]}
                              if all((source, port) in outputs for source, port in sources) else {})
                    complete = False
                elif name == "merge":
                    result = {"out": self._merge(inputs, sources, config["mode"])}
                else:
                    if name == "interval" and not sources:
                        # A timer can be a real standalone trigger.  The bound
                        # camera still supplies the frame; the node only decides
                        # whether this moment is due.
                        packets = [Packet("image", frame.id)]
                    result = defaultdict(list)
                    for packet in packets[:64]:
                        effective = resolve_config(name, config, packet.data, missing) if resolve else config
                        heartbeat = getattr(adapter, "heartbeat", None) if ident in self.compiled.deferred else None
                        if heartbeat:
                            heartbeat()
                        use_adapter = (name in EXTENSIONS or self._uses_adapter(name)) and (
                            mixed or ident in self.compiled.deferred)
                        if use_adapter and adapter is None:
                            raise RuntimeError("调试适配器不可用")
                        if use_adapter:
                            values = adapter.execute(ident, name, effective, packet, frame)
                        else:
                            values = self._run_node(ident, name, effective, packet, frame)
                        for port, items in values.items():
                            result[port].extend(items[:64 - len(result[port])])
            except Exception as exc:
                if not mixed:
                    raise
                result = {port: [] for port in NODES[name]["outputs"]}
                failed.add(ident)
                error_text = f"{type(exc).__name__}: {str(exc)[:180]}"
            for port, produced in result.items():
                outputs[ident, port] = produced
            if packets or result:
                for port in NODES[name]["outputs"]:
                    outputs.setdefault((ident, port), [])
            if result.get("error"):
                failed.add(ident)
                if not deferred and not mixed:
                    self._invalidate(ident, [packet.scope for packet in result["error"]])
            if trace:
                first_error = next((packet.data.get("error") for packet in result.get("error", ())
                                    if packet.data.get("error")), None)
                if isinstance(first_error, dict):
                    first_error = json.dumps(first_error, ensure_ascii=False, separators=(",", ":"))[:300]
                states.append(dict(node=ident, type=name, state="error" if ident in failed else
                                   "ran" if complete else "skipped", input=len(packets),
                                   inputs={f"{source}:{port}": [self._inspect(packet) for packet in group[:3]]
                                           for (source, port), group in zip(sources, inputs) if group},
                                   outputs={port: len(produced) for port, produced in result.items() if produced},
                                   detail={port: [self._inspect(packet) for packet in produced[:3]]
                                           for port, produced in result.items() if produced},
                                   error=error_text or (first_error if isinstance(first_error, str) else ""),
                                   ms=round((time.perf_counter() - started) * 1000, 1)))
            if stop_after is not None and ident == stop_after:
                break
        return SimpleNamespace(outputs=outputs, trace=states, failed=failed)

    def _merge_waiting(self, sources, outputs):
        return any(source in self.compiled.deferred and (source, port) not in outputs
                   for source, port in sources)

    def _invalidate(self, source, scopes):
        affected, pending = set(), list(self.compiled.children.get(source, ()))
        while pending:
            current = pending.pop()
            if current in affected:
                continue
            affected.add(current)
            pending.extend(self.compiled.children.get(current, ()))
        for key in list(self.state):
            if key and key[0] in affected and (len(key) < 3 or "" in scopes or key[1] in scopes):
                self.state.pop(key, None)
        for node_id in affected:
            for scope, signature in list(self.track_nodes.get(node_id, {}).items()):
                if "" in scopes or scope in scopes:
                    self.trackers.pop(signature, None)
                    self.track_nodes[node_id].pop(scope, None)

    @staticmethod
    def _inspect(packet):
        data = packet.data
        result = {key: data[key] for key in
                  ("fact", "vision", "lookup", "knowledge", "error", "event", "alarm", "count", "sample",
                   "action", "subject", "region", "references", "branches") if key in data}
        if "objects" in data:
            result["objects"] = [{key: item[key] for key in ("label", "score", "box", "track_id") if key in item}
                                 for item in data["objects"][:8]]
        if packet.crop:
            result["crop"] = list(packet.crop)
        result["_kind"] = packet.kind
        result["_scope"] = packet.scope
        return result

    @staticmethod
    def _uses_adapter(name):
        return name in {"vlm", "lookup", "knowledge", "record", "count", "review", "alarm", "notify", "sample"}

    @staticmethod
    def _merge(inputs, sources, mode):
        groups = defaultdict(dict)
        for index, packets in enumerate(inputs):
            for packet in packets:
                groups[packet.scope][index] = packet
        output = []
        for group in groups.values():
            if mode == "all" and len(group) != len(inputs):
                continue
            packets = [group[index] for index in sorted(group)]
            data = {key: value for packet in packets for key, value in packet.data.items()}
            data["branches"] = {f"{sources[index][0]}:{sources[index][1]}":
                                {key: value for key, value in packet.data.items() if key in
                                 {"fact", "vision", "lookup", "error", "event", "count"}}
                                for index, packet in group.items()}
            output.append(replace(packets[0], kind="data", data=data, key=stable_id(*[packet.key for packet in packets])))
        return output

    def _run_node(self, ident, name, config, packet, frame):
        if name in {"detect", "detect_async"}:
            return self._detect(config, packet, frame)
        if name == "filter":
            return {"out": [replace(packet.alter(objects=filter_objects(packet.data["objects"], config["labels"],
                                                                        config["min_score"])),
                                    lineage=stable_id(packet.lineage, config))]}
        if name == "object_gate":
            return {"yes" if packet.data.get("objects") else "no": [packet]}
        if name == "appear":
            objects = packet.data.get("objects") or []
            key = (ident, packet.scope)
            state = self.state.get(key)
            if not isinstance(state, dict) or "armed" not in state:
                state = {"armed": True, "last_seen": None}
                self.state[key] = state
            if objects:
                state["last_seen"] = frame.timestamp
                if state["armed"]:
                    state["armed"] = False
                    return {"out": [packet]}
                return {}
            last_seen = state.get("last_seen")
            if not state["armed"] and (last_seen is None or frame.timestamp - last_seen >= config["grace"]):
                state["armed"] = True
            return {}
        if name == "condition":
            return {compare(packet.data, config): [packet]}
        if name == "scene":
            scene = packet.data.get("vision", {}).get("scenes", {}).get(config["key"], {})
            result = scene.get("status", "unknown")
            if result in ("hit", "miss") and scene.get("score", 0) < config["min_score"]:
                result = "unknown"
            return {result: [packet.alter(scene={"key": config["key"], **scene, "status": result})]}
        if name == "crop":
            objects = packet.data.get("objects", []) if packet.kind != "fact" else [packet.data.get("fact", {})]
            return {"out": self._crop(packet, config, objects, frame)}
        if name == "motion":
            return self._motion(ident, packet, config, frame)
        if name == "interval" and self.force_timers:
            return {"out": [packet]}
        if name == "interval" and config.get("mode") == "daily":
            return {"out": [packet]} if self._daily_due(ident, "", config, frame.timestamp) else {}
        if name in {"interval", "cooldown", "count_gate"}:
            scope = packet.scope if config.get("scope") == "target" else ""
            if name == "count_gate":
                scope = packet.scope or stable_id(packet.lineage, packet.key)
                key = ident, scope
                if self.state.get(key):
                    return {}
                self.state[key] = frame.timestamp
                if len(self.state) > 3000:
                    cutoff = frame.timestamp - 86400
                    for item, stamp in list(self.state.items()):
                        if item[0] == ident and isinstance(stamp, (int, float)) and stamp < cutoff:
                            del self.state[item]
                return {"out": [packet]}
            key = ident, scope
            if frame.timestamp - self.state.get(key, -math.inf) < config["seconds"]:
                return {}
            self.state[key] = frame.timestamp
            if len(self.state) > 3000:
                expired = [item for item, stamp in self.state.items() if item[0] == ident and
                           frame.timestamp - stamp > config["seconds"]]
                for item in expired:
                    del self.state[item]
                if len(self.state) > 5000:
                    self.state.pop(next(iter(self.state)))
            return {"out": [packet]}
        if name == "track":
            return {"out": [self._track(ident, packet, config, frame)]}
        if name == "count_gate":
            return {"out": [packet]}
        if name == "presence":
            zoned = self._apply_presence(ident, packet, config, frame)
            return {} if zoned is None else {"out": [zoned]}
        if name == "line_crossing":
            current = packet
            if current.kind != "tracks":
                current = self._track(f"{ident}~track", current,
                                      {"iou": config["iou"], "missed": config["missed"]}, frame)
            return {"out": self._trajectory(f"{ident}~rule", "line", current, config, frame)}
        if name in {"intrusion", "zone_density", "zone_dwell", "zone_absence"}:
            return {"out": self._business(ident, name, packet, config, frame)}
        if name in {"line", "direction"}:
            return {"out": self._trajectory(ident, name, packet, config, frame)}
        if name in {"area", "density", "dwell", "absence"}:
            return {"out": self._presence(ident, name, packet, config, frame)}
        raise ValueError(f"No runtime for {name}")

    def _detect(self, config, packet, frame):
        if not (config.get("labels") or []):
            # Older published versions could still contain a detect node without
            # an explicit class list.  Never fall back to "every class the model
            # knows": that is indistinguishable from a random-object alarm.
            return {"error": [packet.alter("data", error={
                "source": "detect", "status": "labels_required",
                "message": "检测节点未选择目标类别，已停止该节点以避免误报"})]}
        spec = self.models[str(config["model"])]
        crop = None if config["image"] == "original" else packet.crop
        profile = inference_profile(spec)
        cache_key = ("inference", profile, crop)
        if cache_key not in frame.cache:
            try:
                pixels = frame.image(crop)
                if pixels is None or not pixels.size:
                    raise ValueError("empty image")
                outcome = frame.cache.get(("raw_inference", profile, crop))
                if outcome is None:
                    outcome = self.infer(spec, pixels)
                if outcome.get("status") != "ok":
                    frame.cache[cache_key] = (outcome.get("status", "inference_error"), [])
                else:
                    height, width = pixels.shape[:2]
                    offset_x, offset_y = crop[:2] if crop else (0, 0)
                    items = []
                    for item in outcome.get("detections", ())[:128]:
                        try:
                            left, top, right, bottom = map(float, item["box"])
                            score = float(item.get("score", 0))
                            if not math.isfinite(score) or not all(map(math.isfinite, (left, top, right, bottom))):
                                continue
                            box = [max(0, min(width, left)) + offset_x, max(0, min(height, top)) + offset_y,
                                   max(0, min(width, right)) + offset_x, max(0, min(height, bottom)) + offset_y]
                            if box[0] < box[2] and box[1] < box[3]:
                                items.append(dict(box=box, label=str(item.get("label", "unknown"))[:80], score=score,
                                                  model=spec["id"], revision=spec.get("revision"),
                                                  source_crop=list(crop) if crop else None))
                        except (ValueError, TypeError, KeyError):
                            continue
                    frame.cache[cache_key] = ("ok", items)
            except Exception:
                frame.cache[cache_key] = ("inference_error", [])
        status, items = frame.cache[cache_key]
        if status != "ok":
            return {"error": [packet.alter("data", error={"source": "detect", "status": status})]}
        items = [dict(item, model=spec["id"], revision=spec.get("revision")) for item in items]
        found = filter_objects(items, config["labels"], config["min_score"])
        lineage = stable_id(profile, config["labels"], config["min_score"], "crop" if crop else "original")
        history = packet.data.get("predictions", [])
        # 训练样本/标注只接收通过节点阈值和类别过滤的结果，避免 0.05~0.25
        # 的噪声框被写进数据集。
        return {"out": [replace(packet.alter("objects", objects=found, predictions=(history + found)[-128:]),
                                crop=crop, lineage=lineage)]}

    def _track(self, ident, packet, config, frame):
        signature = stable_id(packet.lineage, packet.scope, config, self.fps)
        self.track_nodes[ident][packet.scope] = signature
        if len(self.track_nodes[ident]) > 256:
            self.track_nodes[ident].pop(next(iter(self.track_nodes[ident])))
        key = ("tracks", signature)
        if key not in frame.cache:
            entry = self.trackers.get(signature)
            if not entry or frame.timestamp - entry[2] > self.gap:
                entry = (IoUTracker(config["iou"], config["missed"]), uuid4().hex[:12], frame.timestamp)
            tracker, namespace, _ = entry
            tracks, _, _, _ = tracker.update(packet.data["objects"], 0)
            self.trackers[signature] = tracker, namespace, frame.timestamp
            if len(self.trackers) > 48:
                for old in list(self.trackers):
                    if frame.timestamp - self.trackers[old][2] > max(30, self.gap):
                        del self.trackers[old]
            if len(self.trackers) > 256:
                self.trackers.pop(min(self.trackers, key=lambda item: self.trackers[item][2]))
            frame.cache[key] = [dict(item, track_id=f"{namespace}-{item['track_id']}") for item in tracks]
        return replace(packet.alter("tracks", objects=frame.cache[key]), lineage=signature)

    @staticmethod
    def _crop(packet, config, objects, frame):
        outgoing = []
        for index, item in enumerate(objects[:config["limit"]]):
            if not item.get("box"):
                continue
            left, top, right, bottom = item["box"]
            pad_x, pad_y = (right - left) * config["padding"], (bottom - top) * config["padding"]
            crop = (max(0, math.floor(left - pad_x)), max(0, math.floor(top - pad_y)),
                    min(frame.width, math.ceil(right + pad_x)), min(frame.height, math.ceil(bottom + pad_y)))
            if crop[0] >= crop[2] or crop[1] >= crop[3]:
                continue
            scope = item.get("track_id") or packet.scope or stable_id(packet.key, index, crop)
            outgoing.append(replace(packet.alter("image", subject=item), crop=crop, scope=scope,
                                    key=stable_id(packet.key, crop, scope)))
        return outgoing

    def _motion(self, ident, packet, config, frame):
        import cv2

        key = ("gray", packet.crop)
        if key not in frame.cache:
            thumbnail = cv2.resize(frame.image(packet.crop), (96, 54), interpolation=cv2.INTER_AREA)
            frame.cache[key] = cv2.cvtColor(thumbnail, cv2.COLOR_BGR2GRAY)
        gray = frame.cache[key]
        previous = self.state.get((ident, "motion"))
        self.state[ident, "motion"] = gray, frame.timestamp
        changed = previous is None or frame.timestamp - previous[1] > self.gap
        if not changed:
            changed = float((cv2.absdiff(gray, previous[0]) > 18).mean()) >= config["sensitivity"]
        return {"changed" if changed else "still": [packet]}

    def _state(self, ident, scope, now):
        key = ident, scope, "continuous"
        value = self.state.get(key)
        if value is None:
            value = (now, {})
        self.state[key] = now, value[1]
        return value[1]

    def _daily_due(self, ident, scope, config, now):
        """Fire once per scheduled local time, with a short late-arrival grace.

        If the camera was offline for longer than the grace window, leave the
        occurrence unconsumed instead of silently marking it done.  The next
        day's occurrence still fires normally, and operators can see the gap
        in coverage/events rather than assuming the check ran.
        """
        minutes = []
        for part in str(config.get("at") or "").split(","):
            part = part.strip()
            if not part or ":" not in part:
                continue
            try:
                hour, minute = part.split(":", 1)
                minutes.append(int(hour) * 60 + int(minute))
            except ValueError:
                continue
        if not minutes:
            return False
        try:
            midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
        except (OverflowError, OSError, ValueError):
            return False
        candidates = [(midnight + timedelta(days=offset, minutes=value), value)
                      for offset in (-1, 0) for value in minutes]
        candidates = [item for item in candidates if item[0].timestamp() <= now]
        if not candidates:
            return False
        scheduled = max(candidates, key=lambda item: item[0].timestamp())[0].timestamp()
        key = ident, scope, "daily"
        last = self.state.get(key)
        if last is None or scheduled > last:
            # Ten minutes covers a brief stream reconnect or scheduler jitter;
            # a longer outage must not consume the occurrence.
            if now - scheduled > 600:
                return False
            self.state[key] = scheduled
            return True
        return False

    def _trajectory(self, ident, name, packet, config, frame):
        lines = self._shapes(config["line"]) if name == "line" else []
        regions = self._shapes(config["region"]) if config.get("region") else []
        if name == "line" and not lines:
            return []
        if name == "direction" and not regions:
            return []
        state = self._state(ident, packet.scope, frame.timestamp)
        previous = state.get("points", {})
        points, output = {}, []
        seen_direction = state.setdefault("direction", {})
        fired = state.setdefault("fired", {})
        selected = filter_objects(packet.data["objects"], config["labels"])
        for item in selected:
            track_id = item["track_id"]
            point = center(item, frame)
            points[track_id] = point
            if track_id not in previous:
                continue
            if name == "line":
                if regions and not any(within(point, polygon) for polygon in regions):
                    continue
                for index, line in enumerate(lines):
                    key = ("cross", index, track_id, tuple(line[0]), tuple(line[1]),
                           previous[track_id], point)
                    if key not in frame.cache:
                        frame.cache[key] = cross_line_direction(previous[track_id], point, *line)
                    direction = frame.cache[key]
                    if not direction or (config["direction"] != "both" and direction != config["direction"]):
                        continue
                    firing_key = index, track_id, direction
                    if config["once"] and firing_key in fired:
                        fired[firing_key] = frame.timestamp
                        continue
                    if config["once"]:
                        fired[firing_key] = frame.timestamp
                    output.append(self._fact(packet, item, "line_cross", direction=direction,
                                             line=config["line"], line_index=index))
            else:
                delta_x = (point[0] - previous[track_id][0]) * frame.width
                delta_y = (point[1] - previous[track_id][1]) * frame.height
                inside = [index for index, polygon in enumerate(regions) if within(point, polygon)]
                for stale in [key for key in seen_direction if key[1] == track_id and key[0] not in inside]:
                    seen_direction.pop(stale, None)
                for index in inside:
                    key = index, track_id
                    if (key not in seen_direction and
                            math.hypot(delta_x, delta_y) >= config["displacement"] * min(frame.width, frame.height) and
                            direction_match(delta_x, delta_y, config["angle"], config["tolerance"])):
                        seen_direction[key] = True
                        details = {"region": config["region"]}
                        if len(regions) > 1:
                            details["area_index"] = index
                        output.append(self._fact(packet, item, "direction", **details))
                    if key in seen_direction:
                        fired[key] = frame.timestamp
        for track_id in list(fired):
            if track_id[1] in points:
                fired[track_id] = frame.timestamp
            elif frame.timestamp - fired[track_id] > max(10, 10 / self.fps):
                fired.pop(track_id, None)
                seen_direction.pop(track_id, None)
        state["points"] = points
        return output

    def _apply_presence(self, ident, packet, config, frame):
        """Filter objects to the drawn region(s) and tag the packet as presence."""
        polygons = self._shapes(config["region"])
        if not polygons:
            return None
        key = ("presence", packet.lineage, packet.scope,
               tuple(tuple(map(tuple, polygon)) for polygon in polygons), tuple(config["labels"]))
        if key not in frame.cache:
            selected = filter_objects(packet.data["objects"], config["labels"])
            seen, objects = set(), []
            for index, polygon in enumerate(polygons):
                for item in selected:
                    if not within(center(item, frame), polygon):
                        continue
                    marker = item.get("track_id") or tuple(item.get("box") or ()) or id(item)
                    if (index, marker) in seen:
                        continue
                    seen.add((index, marker))
                    objects.append(dict(item, area_index=index) if len(polygons) > 1 else item)
            frame.cache[key] = objects
        return packet.alter("presence", objects=frame.cache[key], region=config["region"])

    def _business(self, ident, name, packet, config, frame):
        """Compose track → presence → rule for one-stop business nodes."""
        current = packet
        if current.kind != "presence":
            if name != "zone_absence" and current.kind != "tracks":
                current = self._track(f"{ident}~track", current,
                                      {"iou": config["iou"], "missed": config["missed"]}, frame)
            current = self._apply_presence(f"{ident}~presence", current, config, frame)
            if current is None:
                return []
        return self._presence(f"{ident}~rule", _BUSINESS_RULES[name], current, config, frame)

    def _presence(self, ident, name, packet, config, frame):
        now = frame.timestamp
        state = self._state(ident, packet.scope, now)
        objects = packet.data["objects"]
        region = packet.data["region"]
        if name == "absence":
            if objects:
                state.clear()
            else:
                start = state.setdefault("empty_since", now)
                if now - start >= config["seconds"] and not state.get("fired"):
                    state["fired"] = True
                    return [self._fact(packet, {}, "absence", region=region, seconds=now - start)]
            return []
        if name == "density":
            unique = {item.get("track_id") or tuple(item.get("box") or ()) or id(item) for item in objects}
            present = len(unique) >= config["count"]
            changed = present and not state.get("active")
            state["active"] = present
            return [self._fact(packet, {}, "density", region=region, count=len(unique))] if changed else []
        if name == "area" and config["scope"] == "region":
            grouped = {}
            for item in objects:
                grouped.setdefault(item.get("area_index", 0), []).append(item)
            areas = state.setdefault("areas", {})
            output = []
            for index in sorted(set(areas) | set(grouped)):
                entered = grouped.get(index, [])
                previous = areas.get(index, {})
                if not entered:
                    if now - previous.get("last", -math.inf) >= config["grace"]:
                        areas.pop(index, None)
                    continue
                # ``last`` is only removed after we actually observed the area
                # empty for ``grace`` seconds.  Keeping occupancy across a
                # decoder/process gap prevents a deployment from re-alerting on
                # a person who never left the zone.
                seen = "last" in previous
                previous["last"] = now
                areas[index] = previous
                if not seen:
                    item = entered[0]
                    details = {"region": region}
                    if item.get("area_index") is not None:
                        details["area_index"] = index
                    output.append(self._fact(packet, item, "entered_zone", **details))
            return output
        by_track = state.setdefault("by_track", {})
        output = []
        for item in objects:
            key = item.get("track_id")
            if not key:
                continue
            start, old, fired = by_track.get(key, (now, now, False))
            tolerance = max(1 / self.fps + 1e-6, config.get("grace", self.gap))
            if now - old > tolerance:
                start, fired = now, False
            if not fired and (name == "area" or now - start >= config["seconds"]):
                output.append(self._fact(packet, item, "dwell" if name == "dwell" else "entered_zone",
                                         region=region, seconds=now - start))
                fired = True
            by_track[key] = start, now, fired
        for key, (_, last, _) in list(by_track.items()):
            if now - last > max(self.gap, config.get("grace", 0)):
                del by_track[key]
        return output

    @staticmethod
    def _fact(packet, item, kind, **details):
        target = item.get("track_id", packet.scope)
        fact = {"kind": kind, "track_id": target, "label": item.get("label", ""), **details}
        if "box" in item:
            fact["box"] = item["box"]
        return replace(packet.alter("fact", fact=fact), scope=target, key=stable_id(packet.key, kind, target, details))


def inference_profile(spec):
    from app.analysis.inference_pool import _engine_key

    key = _engine_key(spec)
    digest = spec.get("artifact_digest")
    return tuple(key._replace(model_file=digest, revision=None) if digest else key)


def bindings_stamp(rows):
    return stable_id([(row["id"], row["version"], row["updated"]) for row in rows])
