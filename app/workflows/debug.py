"""Single-frame workflow debugger with per-node input/output traces."""

import json
import time
from types import SimpleNamespace

from app.workflows.engine import Evaluator, Frame, NODES, read_path, resolve_config, stable_id
from app.workflows.annotation import annotate_image
from app.workflows.graph import EXTENSIONS, GraphError, compile_graph, inspect_geometry, slot_shapes


def debug_models(compiled):
    from app.models import AlgorithmModel
    from app.services.model_revisions import EXECUTION_FIELDS

    ids = set()
    for item in compiled.nodes.values():
        for key, spec in NODES[item["type"]]["fields"].items():
            if spec["kind"] == "model" and item["config"].get(key):
                ids.add(item["config"][key])
    models = {}
    for model in AlgorithmModel.objects.filter(pk__in=ids, state=1, task_type="detect"):
        from app.analysis.worker_pool import resolve_model_path

        model_file = resolve_model_path(model.model_file)
        if not model_file:
            raise GraphError(f"检测模型 {model.name} 的权重文件不存在")
        labels = model.labels
        try:
            labels = json.loads(labels) if isinstance(labels, str) else labels
            if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
                raise ValueError
        except (TypeError, ValueError):
            raise GraphError(f"检测模型 {model.name} 的类别定义不正确") from None
        spec = {field: getattr(model, field) for field in EXECUTION_FIELDS if field != "model_file_size"}
        spec.update(id=model.pk, name=model.name, model_file=model_file, labels=labels)
        models[str(model.pk)] = spec
    missing = ids.difference(int(key) for key in models)
    if missing:
        raise GraphError("检测模型已停用或不存在，请重新选择")
    return models


def decode_image(payload, *, max_side=1920):
    import cv2
    import numpy as np

    pixels = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
    if pixels is None or not pixels.size:
        raise GraphError("图片无法解码，请上传 JPG/PNG 图片")
    height, width = pixels.shape[:2]
    scale = min(1.0, float(max_side) / max(width, height))
    if scale < 1.0:
        pixels = cv2.resize(pixels, (max(1, int(width * scale)), max(1, int(height * scale))),
                            interpolation=cv2.INTER_AREA)
    return pixels


def capture_stream_frame(stream, *, timeout=5.0):
    import cv2

    from app.analysis.manager import AnalysisManager

    url = stream.analysis_stream_url or AnalysisManager.build_rtsp_url(stream)
    if not url:
        raise GraphError("这路摄像头没有可用的分析地址")
    deadline = time.monotonic() + timeout
    try:
        capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(timeout * 1000),
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(timeout * 1000),
        ])
    except Exception:
        capture = cv2.VideoCapture(url)
    pixels = None
    try:
        while time.monotonic() < deadline:
            ok, frame = capture.read()
            if ok and frame is not None and frame.size:
                pixels = frame
                break
    finally:
        capture.release()
    if pixels is None:
        raise GraphError("抓取摄像头画面超时，请确认这路流在线")
    return decode_image(cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes())


class DebugAdapter:
    """Runs deferred nodes without production side effects."""

    def __init__(self, frame, *, live_vlm=True, live_lookup=False, probe_vlm=True, geometry=None):
        self.frame = frame
        self.live_vlm = live_vlm
        self.live_lookup = live_lookup
        self.probe_vlm = probe_vlm
        self.geometry = geometry or {}
        self.pool = None
        self.cache = {}
        self.heartbeat = None

    def infer(self, spec, pixels):
        if self.pool is None:
            from app.analysis.worker_pool import DetectorWorkerPool

            self.pool = DetectorWorkerPool()
        detector = self.pool.get_detector(spec)
        if detector is None or not detector.ready():
            return {"status": "model_unavailable"}
        runner = getattr(detector, "infer_frame", None) or detector.detect
        return {"status": "ok", "detections": runner(pixels)}

    def execute(self, ident, name, config, packet, frame):
        if name == "vlm":
            key = stable_id(name, config, packet.crop)
            if key not in self.cache:
                self.cache[key] = self._vlm(config, packet)
            return self.cache[key]
        if name == "lookup":
            return self._lookup(config, packet)
        if name == "knowledge":
            return self._knowledge(config, packet)
        if name == "record":
            return self._record(ident, config, packet)
        if name == "alarm":
            return self._alarm(ident, config, packet)
        if name == "count":
            return self._count(config, packet)
        if name == "sample":
            return self._sample(ident, config, packet, frame)
        if name == "review":
            return {"out": [packet]}
        if name == "notify":
            return {}
        if name in EXTENSIONS:
            return {"error": [packet.alter("data", error={"source": name, "reason": "扩展节点不支持调试"})]}
        return {"out": [packet]}

    def _image(self, config, packet):
        import cv2

        source = config.get("image")
        if source in {"annotated", "annotated_input"}:
            presence = packet.data.get("presence") or {}
            fact = packet.data.get("fact") or {}
            region_slot = presence.get("region") or fact.get("region")
            line_slot = fact.get("line")
            pixels = annotate_image(
                self.frame.image(None),
                packet.data.get("objects") or [],
                slot_shapes(self.geometry.get(region_slot)) if region_slot else [],
                slot_shapes(self.geometry.get(line_slot)) if line_slot else [],
            )
            if source == "annotated_input" and packet.crop:
                left, top, right, bottom = packet.crop
                pixels = pixels[top:bottom, left:right]
        else:
            pixels = self.frame.image(packet.crop if source != "original" else None)
        if pixels is None or not pixels.size:
            return None
        ok, encoded = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 94])
        return encoded.tobytes() if ok else None

    def _vlm(self, config, packet):
        from app.models import LLMModel
        from app.workflows.providers import analyze_vision, probe_vision, vision_mode, vision_requests

        model = LLMModel.objects.filter(pk=config.get("model"), state=1, inference_tool="OpenAI").first()
        image = self._image(config, packet)
        mode = vision_mode(config)
        fields_requested, scenes_requested = vision_requests(config)
        if not self.live_vlm:
            return {"out": [packet.alter("data", vision={
                "summary": "调试未调用视觉大模型",
                "scenes": {scene["key"]: {"status": "unknown", "score": 0, "reason": "调试开关未开启"}
                           for scene in scenes_requested},
                "fields": {key: None for key in fields_requested}, "mode": mode}, debug_skipped=True)]}
        if not model or not image:
            return {"error": [packet.alter("data", error={"source": "vlm", "reason": "模型或图片不可用"},
                                          vision={"summary": "", "scenes": {}, "fields": {}, "mode": mode})]}
        references = list(packet.data.get("knowledge", {}).get("references") or [])[:8]
        try:
            needs_probe = ((mode in {"understand", "both"} and not fields_requested)
                           or (mode in {"judge", "both"} and not scenes_requested))
            if self.probe_vlm and needs_probe:
                vision = probe_vision(model, config, image, references)
            else:
                vision = analyze_vision(model, config, image, references)
        except Exception as exc:
            return {"error": [packet.alter("data", error={"source": "vlm", "reason": type(exc).__name__[:64]},
                                          vision={"summary": "", "scenes": {}, "fields": {}, "mode": mode})]}
        return {"out": [packet.alter("data", vision=vision)]}

    def _lookup(self, config, packet):
        from app.workflows.models import WorkflowConnector
        from app.workflows.providers import ProviderError, read_connector

        value = read_path(packet.data, config.get("path", ""))
        if not isinstance(value, str) or not value.strip() or len(value) > 120:
            return {"unknown": [packet.alter("data", lookup={"status": "unknown", "reason": "invalid_code",
                                                              config["query"]: value})]}
        if not self.live_lookup:
            return {"unknown": [packet.alter("data", lookup={"status": "unknown", "reason": "debug_disabled",
                                                              config["query"]: value})]}
        connector = WorkflowConnector.objects.filter(pk=config.get("connector"), enabled=True).first()
        if not connector:
            return {"unknown": [packet.alter("data", lookup={"status": "unknown", "reason": "connector_disabled"})]}
        try:
            result = read_connector(connector, config["query"], value.strip())
            flag = read_path(result, config["flag"])
            if type(flag) is not bool:
                raise ProviderError("invalid_business_response")
            if flag:
                selected = {key: read_path(result, key) for key in config.get("select", [])
                            if read_path(result, key) is not None}
                return {"found": [packet.alter("data", lookup={"status": "found", config["query"]: value,
                                                               "record": selected})]}
            return {"missing": [packet.alter("data", lookup={"status": "missing", config["query"]: value})]}
        except Exception as exc:
            return {"unknown": [packet.alter("data", lookup={"status": "unknown",
                                                              "reason": type(exc).__name__[:48]})]}

    def _knowledge(self, config, packet):
        query = config.get("query") or self._knowledge_query(packet)
        if config.get("path"):
            query = read_path(packet.data, config["path"], "") or query
        words = list(dict.fromkeys(word.casefold() for word in str(query).split() if len(word) > 1))
        items = []
        if words:
            from django.db.models import Q

            from app.workflows.models import WorkflowKnowledge

            condition = Q()
            for word in words[:8]:
                condition |= Q(title__icontains=word) | Q(text__icontains=word)
            items = list(WorkflowKnowledge.objects.filter(collection=config.get("collection"), enabled=True)
                         .filter(condition).order_by("-updated_at").values("title", "text")[:config.get("limit", 3)])
        if not items:
            return {"empty": [packet.alter("data", knowledge={"query": query, "references": []})]}
        return {"out": [packet.alter("data", knowledge={"query": query, "references": items})]}

    @staticmethod
    def _knowledge_query(packet):
        return str(packet.data.get("vision", {}).get("summary") or packet.data.get("fact", {}).get("kind")
                   or packet.data.get("subject", {}).get("label") or "")[:300]

    @staticmethod
    def _record(ident, config, packet):
        key = "debug-" + stable_id(ident, config.get("kind"), packet.key)
        event = {"id": key, "kind": config.get("kind", ""), "title": config.get("title", ""),
                 "status": config.get("status", "observed"), "dry_run": True}
        return {"out": [packet.alter("event", event=event)]}

    @staticmethod
    def _alarm(ident, config, packet):
        key = "debug-" + stable_id(ident, config.get("kind"), packet.key)
        alarm = {"id": key, "alarm_id": key, "kind": config.get("kind", ""), "title": config.get("title", ""),
                 "severity": config.get("severity", "warning"), "dry_run": True}
        return {"out": [packet.alter("alarm", event=alarm, alarm=alarm)]}

    @staticmethod
    def _count(config, packet):
        fact = packet.data.get("fact") or {}
        objects = packet.data.get("objects") or []
        labels = {str(item.casefold()) for item in config.get("labels", [])}
        candidates = [item for item in objects if not labels or str(item.get("label", "")).casefold() in labels]
        total = 1 if fact else len(candidates)
        result = {"metric": config.get("metric", "passages"), "total": total,
                  "direction": fact.get("direction", ""), "labels": {}, "dry_run": True}
        return {"out": [packet.alter("data", count=result)]}

    @staticmethod
    def _sample(ident, config, packet, frame):
        from app.workflows.datasets import annotations_from_objects

        metadata = {name: read_path(packet.data, path) for name, path in (config.get("metadata") or {}).items()}
        objects = packet.data.get("objects")
        if not isinstance(objects, list) or not objects:
            objects = packet.data.get("predictions") or []
        annotations = annotations_from_objects(objects, frame.width, frame.height)
        sample = {"id": "debug-" + stable_id(ident, packet.key), "status": "accepted", "dry_run": True,
                  "metadata": metadata, "annotations": annotations,
                  "summary": f"{len(annotations)} 个检测框，将写入 YOLO 标签"}
        return {"out": [packet.alter("data", sample=sample)]}


def _warnings(compiled, trace, missing):
    items = []
    probed_fields, probed_scenes = set(), set()
    for state in trace:
        for packets in (state.get("detail") or {}).values():
            for packet in packets or []:
                vision = packet.get("vision") or {}
                if not vision.get("probe"):
                    continue
                if vision.get("fields"):
                    probed_fields.add(state["node"])
                if vision.get("scenes"):
                    probed_scenes.add(state["node"])
    for ident, node in compiled.nodes.items():
        config = node["config"]
        if node["type"] == "detect_async" and config.get("image") != "original":
            ancestors, pending = set(), [ident]
            while pending:
                for source, _port in compiled.inputs.get(pending.pop(), ()):
                    if source not in ancestors:
                        ancestors.add(source)
                        pending.append(source)
            ancestor_types = {compiled.nodes[source]["type"] for source in ancestors}
            if "crop" not in ancestor_types and ancestor_types & {"detect", "detect_async", "filter", "object_gate"}:
                items.append({"node": ident, "message": "二级检测前没有「逐目标裁剪」，当前会在整帧运行；"
                                                         "如果要按上游目标框复核，请加入逐目标裁剪节点"})
        if node["type"] == "vlm":
            from app.workflows.providers import vision_mode

            mode = vision_mode(config)
            if mode in {"understand", "both"} and not config.get("fields_out") and ident not in probed_fields:
                items.append({"node": ident, "message": "画面理解模式没有提取字段，后续节点无法选择结构化字段"})
            if mode in {"judge", "both"} and not config.get("scenes") and ident not in probed_scenes:
                items.append({"node": ident, "message": "场景判定模式没有场景定义，不会输出命中结果"})
        if node["type"] == "detect" and not config.get("labels"):
            items.append({"node": ident, "message": "YOLO 未限定类别，会输出模型全部目标"})
        if node["type"] == "sample" and not config.get("metadata"):
            items.append({"node": ident, "message": "样本没有业务字段映射，元数据里只会有检测框和来源信息"})
        if node["type"] == "notify" and not any(edge["target"] == ident for edge in compiled.graph["edges"]):
            items.append({"node": ident, "message": "通知节点没有输入"})
    for path in missing[:12]:
        items.append({"node": "", "message": f"上游字段未命中：{path}"})
    for state in trace:
        if state["state"] == "error" and state.get("error"):
            items.append({"node": state["node"], "message": state["error"]})
    return items


def _missing_inputs(compiled, until):
    """Report nodes on the ``until`` path that have no upstream connection."""
    if not until:
        return []
    members, pending = set(), [until]
    while pending:
        current = pending.pop()
        if current in members:
            continue
        members.add(current)
        pending.extend(source for source, _port in compiled.inputs.get(current, ()))
    items = []
    for ident in compiled.order:
        if ident not in members or compiled.nodes[ident]["type"] in {"frame", "observe", "interval"}:
            continue
        if not compiled.inputs.get(ident):
            items.append({"node": ident, "message": f"节点 {ident} 缺少上游输入"})
    return items


def run_debug(graph, geometry, pixels, *, fps=2, until=None, live_vlm=True, live_lookup=False,
              probe_vlm=True, overrides=None, force_timers=False):
    started = time.perf_counter()
    completed = True
    try:
        compiled = compile_graph(graph, strict=True)
    except GraphError as exc:
        completed = False
        compile_error = str(exc)
        compiled = compile_graph(graph, strict=False)
    if until is not None and until not in compiled.nodes:
        raise GraphError("调试节点不存在")
    clean_geometry, missing_slots = inspect_geometry(compiled.geometry, geometry)
    models = debug_models(compiled)
    frame = Frame.capture(pixels, time.time())
    adapter = DebugAdapter(frame, live_vlm=live_vlm, live_lookup=live_lookup, probe_vlm=probe_vlm,
                           geometry=clean_geometry)
    evaluator = Evaluator(compiled.graph, clean_geometry, models, adapter.infer, fps=fps,
                          overrides=overrides or {}, force_timers=force_timers, strict=completed)
    result = evaluator.debug(frame, adapter, until=until)
    warnings = _warnings(compiled, result.trace, getattr(result, "missing", []))
    if not completed:
        warnings.insert(0, {"node": "",
                            "message": f"当前流程尚未完成：{compile_error}；调试按已连接部分执行"})
    warnings.extend(_missing_inputs(compiled, until))
    return dict(trace=result.trace, failed=sorted(result.failed),
                warnings=warnings,
                width=frame.width, height=frame.height,
                duration=round((time.perf_counter() - started) * 1000, 1),
                geometry=clean_geometry, missing_slots=missing_slots, until=until)
