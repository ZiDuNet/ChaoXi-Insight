"""Seed a repeatable multi-camera analysis test matrix.

The command is intentionally additive and idempotent:

- business rules and zones are prefixed with ``压测-``;
- existing production zones are never modified;
- re-running it updates the test zones instead of duplicating them;
- ``--clean`` removes only the test matrix.

It does not start analysis.  Starting is left to the normal analysis API so
the runtime owner (web proxy or standalone analysis service) remains the only
component that spawns pipelines.
"""

import json
import os

from django.core.management.base import BaseCommand, CommandError

from app.models import AlgorithmModel, BizAlgorithmModel, StreamModel, ZoneModel


TEST_PREFIX = "压测-"


_MODEL_FILES = {
    "yolo11_pt": "20260705130932_yolo11n.pt",
    "yolo11_onnx": "20260705205352_yolo11n.onnx",
    "dfine_ov": "dfine_n_coco_ov2024.6_fp32_static.xml",
    "dfine_onnx": "dfine_n_coco_opset17_fp32_static.onnx",
    "human": "20261122040359_4e45a87f_human-det-yolo26n.onnx",
    "smoke": "20261122040654_9c3418fc_pytorch_model.onnx",
}


_POLY_CENTER = [[0.10, 0.10], [0.90, 0.10], [0.90, 0.90], [0.10, 0.90]]
_POLY_MIDDLE = [[0.20, 0.25], [0.80, 0.25], [0.80, 0.85], [0.20, 0.85]]
_POLY_ENTRY = [[0.05, 0.50], [0.45, 0.50], [0.45, 0.95], [0.05, 0.95]]
_POLY_DESK = [[0.55, 0.55], [0.95, 0.55], [0.95, 0.95], [0.55, 0.95]]
_POLY_BAND = [[0.10, 0.35], [0.90, 0.35], [0.90, 0.70], [0.10, 0.70]]
_LINE_H = [[0.05, 0.55], [0.95, 0.55]]
_LINE_DIAG = [[0.10, 0.20], [0.90, 0.80]]
_LINE_V = [[0.50, 0.10], [0.50, 0.90]]


def _dump(value):
    return json.dumps(value, ensure_ascii=False)


def _zone_spec(name, rule, *, coords=None, line=None, is_required=1,
               interval=5, frames=1, loiter=0, density=0, absence=0):
    return {
        "name": name,
        "rule": rule,
        "coords": coords or [],
        "line": line,
        "is_required": is_required,
        "interval": interval,
        "frames": frames,
        "loiter": loiter,
        "density": density,
        "absence": absence,
    }


class Command(BaseCommand):
    help = "Create an idempotent multi-camera business-rule / zone stress-test matrix."

    def add_arguments(self, parser):
        parser.add_argument("--clean", action="store_true",
                            help="Delete only test zones/rules created by this command.")
        parser.add_argument("--dry-run", action="store_true",
                            help="Print what would be created without writing the database.")
        parser.add_argument("--streams", default="",
                            help="Comma-separated stream codes; default is every camera.")
        parser.add_argument("--skip-model-repair", action="store_true",
                            help="Do not reconcile ONNX input size/class names from model metadata.")

    def handle(self, *args, **options):
        if options["clean"]:
            zones, _ = ZoneModel.objects.filter(name__startswith=TEST_PREFIX).delete()
            rules, _ = BizAlgorithmModel.objects.filter(name__startswith=TEST_PREFIX).delete()
            self.stdout.write(self.style.SUCCESS(
                "已清理测试布控 %s 条、测试业务算法 %s 条" % (zones, rules)))
            return

        if not options["skip_model_repair"]:
            repaired = self._repair_model_metadata(dry_run=options["dry_run"])
            if repaired:
                self.stdout.write("已校正模型元数据: %s" % ", ".join(repaired))

        models = self._resolve_models()
        if "yolo11_pt" not in models and "yolo11_onnx" not in models:
            raise CommandError("缺少 YOLO11 模型，无法建立压测矩阵")

        streams = self._select_streams(options["streams"])
        if not streams:
            raise CommandError("没有可用的摄像头")

        if options["dry_run"]:
            self.stdout.write("dry-run: %d 路摄像头，将按画像创建布控" % len(streams))
            for stream, profile_name, specs in self._assign_profiles(streams, models):
                self.stdout.write("  #%s %s -> %s (%d 条)" % (
                    stream.id, stream.nickname or stream.name, profile_name, len(specs)))
            return

        rules = self._ensure_rules(models)
        created_zones = updated_zones = 0
        for stream, profile_name, specs in self._assign_profiles(streams, models):
            for spec in specs:
                rule = rules.get(spec["rule"])
                if rule is None:
                    continue
                zone, created = ZoneModel.objects.update_or_create(
                    stream=stream,
                    name=TEST_PREFIX + spec["name"],
                    defaults={
                        "coordinates": _dump(spec["coords"]),
                        "is_required": int(bool(spec["is_required"])),
                        "loiter_threshold": int(spec["loiter"] or 0),
                        "detect_interval_sec": float(spec["interval"] or 5),
                        "detect_frames": int(spec["frames"] or 1),
                        "color": "#E67E22",
                        "line_a": _dump(spec["line"][0]) if spec["line"] else "",
                        "line_b": _dump(spec["line"][1]) if spec["line"] else "",
                        "density_threshold": int(spec["density"] or 0),
                        "absence_threshold": int(spec["absence"] or 0),
                        "state": 1,
                    },
                )
                zone.algorithms.set([rule])
                if created:
                    created_zones += 1
                else:
                    updated_zones += 1
            StreamModel.objects.filter(pk=stream.pk).update(analysis_enabled=1)

        self.stdout.write(self.style.SUCCESS(
            "压测矩阵完成：%d 路摄像头，%d 条业务算法，新增布控 %d 条，更新布控 %d 条"
            % (len(streams), len(rules), created_zones, updated_zones)))
        self.stdout.write("下一步：调用 /control/openBatchAnalysis (action=start) 启动全部分析")

    @staticmethod
    def _select_streams(raw):
        qs = StreamModel.objects.order_by("id")
        codes = [item.strip() for item in (raw or "").split(",") if item.strip()]
        if codes:
            qs = qs.filter(code__in=codes)
        return list(qs)

    @staticmethod
    def _resolve_models():
        models = {}
        for key, basename in _MODEL_FILES.items():
            item = AlgorithmModel.objects.filter(
                model_file__endswith=basename, state=1,
            ).order_by("id").first()
            if item is not None:
                models[key] = item
        return models

    def _repair_model_metadata(self, dry_run=False):
        """Use the ONNX artifact itself as the source of truth.

        The database can lag behind a replaced model file.  Feeding the stale
        size into ONNX Runtime yields an InvalidArgument on every frame and
        marks the whole camera degraded, so reconcile it before a bulk run.
        """
        try:
            import onnxruntime as ort
        except ImportError:
            self.stdout.write(self.style.WARNING("onnxruntime 未安装，跳过模型元数据校正"))
            return []
        from app.analysis.worker_pool import resolve_model_path

        repaired = []
        for algorithm in AlgorithmModel.objects.filter(inference_engine="onnxruntime"):
            path = resolve_model_path(algorithm.model_file)
            if not path or not path.lower().endswith(".onnx"):
                continue
            try:
                session = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
            except Exception as exc:
                self.stdout.write(self.style.WARNING(
                    "模型 %s 无法探测: %s" % (algorithm.name, exc)))
                continue
            changes = {}
            try:
                shape = list(session.get_inputs()[0].shape or [])
                if len(shape) == 4 and isinstance(shape[2], int) and isinstance(shape[3], int):
                    width, height = int(shape[3]), int(shape[2])
                    if width > 0 and height > 0:
                        if (algorithm.input_width, algorithm.input_height) != (width, height):
                            changes["input_width"] = width
                            changes["input_height"] = height
                metadata = session.get_modelmeta().custom_metadata_map or {}
                labels = self._parse_names(metadata.get("names"))
                if labels:
                    current = algorithm.labels
                    try:
                        current = json.loads(current or "[]")
                    except (TypeError, ValueError):
                        current = []
                    if current != labels:
                        changes["labels"] = _dump(labels)
            except Exception as exc:
                self.stdout.write(self.style.WARNING(
                    "模型 %s 元数据读取失败: %s" % (algorithm.name, exc)))
                continue
            if changes:
                repaired.append("%s(%s)" % (algorithm.name, ", ".join(sorted(changes))))
                if not dry_run:
                    AlgorithmModel.objects.filter(pk=algorithm.pk).update(**changes)
        return repaired

    @staticmethod
    def _parse_names(raw):
        if not raw:
            return []
        try:
            import ast
            names = ast.literal_eval(str(raw))
        except (ValueError, SyntaxError):
            return []
        if isinstance(names, dict):
            try:
                return [str(names[key]) for key in sorted(names, key=lambda item: int(item))]
            except (TypeError, ValueError):
                return [str(names[key]) for key in sorted(names)]
        if isinstance(names, (list, tuple)):
            return [str(item) for item in names]
        return []

    def _ensure_rules(self, models):
        specs = [
            ("人员区域-PT", dict(flow_type=1, post_process="AREA", model="yolo11_pt",
                               targets=["person"])),
            ("人员密度-PT", dict(flow_type=1, post_process="DENSITY", model="yolo11_pt",
                               targets=["person"])),
            ("人员滞留-PT", dict(flow_type=1, post_process="DWELL", model="yolo11_pt",
                               targets=["person"])),
            ("岗位离岗-PT", dict(flow_type=1, post_process="ABSENCE", model="yolo11_pt",
                               targets=["person"])),
            ("人员越线-PT", dict(flow_type=1, post_process="LINE_CROSS", model="yolo11_pt",
                               targets=["person"])),
            ("人员方向-PT", dict(flow_type=1, post_process="DIRECTION", model="yolo11_pt",
                               targets=["person"], ref_angle=90.0, angle_tolerance=45.0)),
            ("车辆区域-ONNX", dict(flow_type=1, post_process="AREA", model="yolo11_onnx",
                                targets=["car", "truck", "bus", "motorcycle"])),
            ("人员区域-ONNX", dict(flow_type=1, post_process="AREA", model="yolo11_onnx",
                                targets=["person"])),
            ("人员越线-ONNX", dict(flow_type=1, post_process="LINE_CROSS", model="yolo11_onnx",
                                targets=["person"])),
            ("车辆越线计数-ONNX", dict(flow_type=1, post_process="LINE_COUNT", model="yolo11_onnx",
                                  targets=["car", "truck", "bus", "motorcycle"],
                                  forward_count_threshold=1, reverse_count_threshold=1)),
            ("人体区域-Y26", dict(flow_type=1, post_process="AREA", model="human",
                               targets=["human"])),
            ("人体越线计数-Y26", dict(flow_type=1, post_process="LINE_COUNT", model="human",
                                 targets=["human"], forward_count_threshold=1,
                                 reverse_count_threshold=1)),
            ("烟火区域", dict(flow_type=1, post_process="AREA", model="smoke",
                            targets=["fire", "smoke"])),
            ("D-FINE通用", dict(flow_type=1, post_process="AREA", model="dfine_ov",
                              targets=None)),
            ("公交车", dict(flow_type=1, post_process="AREA", model="dfine_onnx",
                         targets=["公交车"])),
            ("自行车", dict(flow_type=1, post_process="AREA", model="dfine_onnx",
                         targets=["自行车"])),
            ("大模型复核", dict(flow_type=3, post_process="AREA", model="yolo11_onnx",
                            targets=["person"], use_llm=True)),
        ]
        rules = {}
        llm = None
        try:
            from app.models import LLMModel
            llm = LLMModel.objects.filter(state=1).order_by("id").first()
        except Exception:
            pass
        for name, spec in specs:
            model = models.get(spec["model"])
            if model is None:
                continue
            targets = spec.get("targets")
            if targets is None:
                try:
                    targets = json.loads(model.labels or "[]")
                except (TypeError, ValueError):
                    targets = []
            defaults = {
                "flow_type": spec["flow_type"],
                "small_model": model,
                "target_labels": _dump(targets),
                "post_process": spec["post_process"],
                "notification_mode": "after_review",
                "state": 1,
                "llm": None,
                "llm_prompt": "",
                "llm_validate": "",
                "ref_angle": float(spec.get("ref_angle", 90.0)),
                "angle_tolerance": float(spec.get("angle_tolerance", 45.0)),
                "forward_count_threshold": int(spec.get("forward_count_threshold", 0)),
                "reverse_count_threshold": int(spec.get("reverse_count_threshold", 0)),
            }
            if spec.get("use_llm") and llm is not None:
                defaults.update({
                    "llm": llm,
                    "llm_prompt": "判断画面中是否有人，只回答有或没有",
                    "llm_validate": "人",
                })
            rule, _ = BizAlgorithmModel.objects.update_or_create(
                name=TEST_PREFIX + name, defaults=defaults)
            rules[name] = rule
        return rules

    @staticmethod
    def _assign_profiles(streams, models):
        profiles = []
        if "yolo11_pt" in models:
            profiles.append(("A-人员单模型", [
                _zone_spec("人员入侵-大厅", "人员区域-PT", coords=_POLY_CENTER),
                _zone_spec("人员密度-大厅", "人员密度-PT", coords=_POLY_MIDDLE,
                           interval=3, density=3),
                _zone_spec("人员滞留-门口", "人员滞留-PT", coords=_POLY_ENTRY,
                           loiter=20),
                _zone_spec("岗位离岗-值班台", "岗位离岗-PT", coords=_POLY_DESK,
                           absence=30),
                _zone_spec("人员越线-通道", "人员越线-PT", coords=[], line=_LINE_H,
                           is_required=0, interval=1),
                _zone_spec("人员方向-通道", "人员方向-PT", coords=_POLY_BAND,
                           interval=3),
            ]))
        if "yolo11_onnx" in models and "human" in models:
            profiles.append(("B-车辆与人体", [
                _zone_spec("车辆入侵-门口", "车辆区域-ONNX", coords=_POLY_ENTRY),
                _zone_spec("人员入侵-作业区", "人员区域-ONNX", coords=_POLY_CENTER),
                _zone_spec("车辆越线-道路", "车辆越线计数-ONNX", coords=[],
                           line=_LINE_DIAG, is_required=0, interval=1),
                _zone_spec("人体越线-通道", "人体越线计数-Y26", coords=[],
                           line=_LINE_V, is_required=0, interval=1),
                _zone_spec("人体区域-作业区", "人体区域-Y26", coords=_POLY_MIDDLE),
            ]))
        if "yolo11_pt" in models and "smoke" in models:
            profiles.append(("C-烟火与人员", [
                _zone_spec("烟火-作业区", "烟火区域", coords=_POLY_CENTER, interval=3),
                _zone_spec("人员入侵-作业区", "人员区域-PT", coords=_POLY_MIDDLE),
                _zone_spec("人员滞留-门口", "人员滞留-PT", coords=_POLY_ENTRY,
                           loiter=30),
                _zone_spec("岗位离岗-值班台", "岗位离岗-PT", coords=_POLY_DESK,
                           absence=40),
                _zone_spec("人员密度-大厅", "人员密度-PT", coords=_POLY_BAND,
                           interval=3, density=4),
                _zone_spec("人员越线-通道", "人员越线-PT", coords=[], line=_LINE_H,
                           is_required=0, interval=1),
            ]))
        if "yolo11_onnx" in models:
            profiles.append(("D-大模型复核", [
                _zone_spec("大模型复核-大厅", "大模型复核", coords=_POLY_CENTER),
                _zone_spec("人员入侵-大厅", "人员区域-ONNX", coords=_POLY_MIDDLE),
                _zone_spec("人员越线-通道", "人员越线-ONNX", coords=[], line=_LINE_DIAG,
                           is_required=0, interval=1),
            ]))
        if "dfine_ov" in models or "dfine_onnx" in models:
            dfine_zones = []
            if "dfine_ov" in models:
                dfine_zones.append(_zone_spec("D-FINE通用-大厅", "D-FINE通用",
                                              coords=_POLY_CENTER))
            if "dfine_onnx" in models:
                dfine_zones.extend([
                    _zone_spec("公交车-道路", "公交车", coords=_POLY_ENTRY),
                    _zone_spec("自行车-道路", "自行车", coords=_POLY_BAND),
                ])
            if dfine_zones:
                profiles.append(("E-D-FINE", dfine_zones))
        mixed = []
        if "yolo11_pt" in models:
            mixed.append(_zone_spec("人员入侵-混合", "人员区域-PT", coords=_POLY_CENTER))
            mixed.append(_zone_spec("人员越线-混合", "人员越线-PT", coords=[],
                                    line=_LINE_V, is_required=0, interval=1))
        if "human" in models:
            mixed.append(_zone_spec("人体越线-混合", "人体越线计数-Y26", coords=[],
                                    line=_LINE_DIAG, is_required=0, interval=1))
        if "smoke" in models:
            mixed.append(_zone_spec("烟火-混合", "烟火区域", coords=_POLY_MIDDLE,
                                    interval=3))
        if mixed:
            profiles.append(("F-三模型混合", mixed))

        if not profiles:
            raise CommandError("没有匹配到任何可用模型，无法建立画像")
        for index, stream in enumerate(streams):
            name, specs = profiles[index % len(profiles)]
            yield stream, name, specs
