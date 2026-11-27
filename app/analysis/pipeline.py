"""单摄像头分析流水线（实时解码 + 实时分析）

架构：
- 解码线程 _decode_loop：持续从 FrameSource 抓帧，写入有界 deque(maxlen=2)。
  队列满时自动丢弃最旧帧（deque 特性），绝不阻塞解码、也不阻塞分析。
- 分析循环 run()：从 deque 取最新帧，按 analyze_fps 节流跳帧，运行
  布控计划 → 到期模型 → IoUTracker → 布控检测；仅业务算法规则命中时截图并报警。
- FPS 计数：每秒滚动刷新 self._analysis_fps，供 openStatus 实时展示。

事件通过 callback 上报给上层服务层（review/timeline/tracking），本模块不直接访问 ORM。
"""
import collections
import logging
import math
import os
import threading
import time
from uuid import uuid4

from app.analysis.ffmpeg_frames import build_frame_source
from app.analysis.execution_plan import CameraExecutionPlan
from app.analysis.motion import MotionDetector
from app.analysis.remote_detector import RemoteDetector
from app.analysis.tracker import IoUTracker

logger = logging.getLogger("analysis.pipeline")

try:
    import cv2
    _CV2_AVAILABLE = True
except Exception:
    cv2 = None
    _CV2_AVAILABLE = False

# 快照保存目录（相对项目根/static/storage/snapshots/）
_SNAPSHOT_DIRNAME = "snapshots"


class CameraPipeline(object):
    """单摄像头分析流水线（解码线程 + 分析线程分离）"""

    def __init__(self, stream_id, stream_code, rtsp_url,
                 detector=None,
                 detectors=None,
                 motion=None,
                 target_fps=5,
                 analyze_fps=None,
                 on_event=None,
                 on_track_snapshot=None,
                 zone_polygons=None,
                 storage_alarm_dir=None,
                 static_dir=None,
                 queue_size=2, alarm_sink=None, source_options=None, stream_model_results=False, config_revision=None,
                 workflows=None):
        self.stream_id = stream_id
        self.stream_code = stream_code
        self.rtsp_url = rtsp_url
        # 子进程内不可 import GlobalUtils/Django，路径由 AnalysisManager 注入
        self._storage_alarm_dir = storage_alarm_dir or ""
        self._static_dir = static_dir or ""
        self.target_fps = target_fps
        # analyze_fps：算法分析频率（帧/秒），支持小于 1（如 2 秒 1 帧 = 0.5）
        fps = float(analyze_fps if analyze_fps is not None else target_fps)
        self.analyze_fps = fps if fps > 0 else 1.0
        self._analyze_interval = 1.0 / self.analyze_fps
        self._workflows = workflows

        # 多检测器：list[dict(algorithm_id, algorithm_name, engine)]
        self._detectors = list(detectors or [])
        # 兼容旧调用：单 detector 入参也并入 _detectors
        if detector is not None and not self._detectors:
            self._detectors = [{"algorithm_id": 0, "algorithm_name": "legacy", "engine": detector}]
        # _detector 指向首个引擎，便于 info() / 兼容外部访问
        self._detector = self._detectors[0]["engine"] if self._detectors else None
        self._algorithm_name = (", ".join(d["algorithm_name"] for d in self._detectors)
                                if self._detectors else "motion-only")

        self._motion = motion or MotionDetector()
        self._tracker = IoUTracker()
        decode_fps = max(2, int(math.ceil(max(self.analyze_fps, workflows.max_fps if workflows else 0))))
        self._frame_source = build_frame_source(rtsp_url, decode_fps, source_options)
        self._on_event = on_event or (lambda *a, **kw: None)
        self._alarm_sink = alarm_sink
        self._alarm_counts = collections.Counter()
        self._visual_candidate_at = {}
        self._stream_model_results = stream_model_results
        self._on_track_snapshot = on_track_snapshot or (lambda *a, **kw: None)
        self.zone_polygons = zone_polygons or []
        self._config_lock = threading.Lock()
        self._pending_config = None
        self._config_revision = config_revision
        self._model_health = {}
        self._zone_health = {}
        self._build_execution_plan()

        # 解码/分析分离
        self._frame_queue = collections.deque(maxlen=max(1, int(queue_size)))
        self._queue_lock = threading.Lock()
        self._decode_thread = None
        self._decode_running = False

        # 帧计数与 FPS
        self._frame_index = 0
        self._decoded_count = 0
        self._analyzed_count = 0
        self._dropped_count = 0
        self._analysis_fps = 0.0
        self._decode_fps = 0.0
        self._fps_window_ts = time.time()
        self._fps_window_analyzed = 0
        self._fps_window_decoded = 0
        # 推理过载退避：调度器返回 shed 时暂时停止送帧，避免无效排队
        self._shed_until = 0.0
        self._shed_level = 0
        self._shed_count = 0
        self._shed_frame_index = -1

        self._running = False
        self._started = threading.Event()
        self._last_zone_state = {}  # track_id -> set(zone_ids)
        self._track_enter_ts = {}   # (track_id, zone_id) -> ts（滞留计时）
        self._last_w = 0
        self._last_h = 0
        self._last_frame = None     # 最近一帧（供事件触发时绘制快照）
        # 快照节流：每路每分钟上限
        self._llm_zone_last_ts = {}     # (zone_id, biz_id) -> ts
        self._llm_track_last_ts = {}    # (track_id, biz_id) -> ts
        self._llm_pending = set()       # keys with an in-flight LLM verification
        self._loiter_fired = set()      # (track_id, zone_id, biz_id) 本次停留已报滞留（按算法独立）
        # 扩展后处理运行时状态
        self._track_centers = {}        # track_id -> (cx, cy) 上一帧中心，用于越线/方向判断
        self._line_cross_fired = set()  # (track_id, zone_id, biz_id) 本次已报越线（避免重复）
        self._line_count_state = {}     # (zone_id, biz_id) -> {forward, reverse}
        self._line_count_alert_ts = {}  # (zone_id, biz_id, direction) -> last alert ts
        self._count_fired = set()       # (track_id, zone_id, biz_id, direction) 已计过数
        self._rule_cooldown = {}        # (zone_id, biz_id, event_type) -> last alarm ts
        self._density_fired = set()     # (zone_id, biz_id) 本次密度已报警（按算法独立，目标数降回前不重复）
        self._direction_fired = set()   # (track_id, zone_id, biz_id) 方向报警去重
        self._area_alarm_last_ts = {}   # (track_id, zone_id, biz_id) -> ts 区域入侵持续报警节流
        # (zone_id, biz_id) -> 最近一次确认区域被占用的 ts。AREA 是“区域占用
        # 事件”，不是“每目标事件”：处于占用期间不重复报警，真正清空并超过
        # 滞回时间后才重新武装。这样静态目标即使轨迹 ID 抖动也只报一次。
        self._area_episode = {}
        # (track_id, zone_id) -> 最近一次确认在区域内的 ts。检测器对静态小目标
        # 会间歇漏检；没有这个滞回，一次漏检就被当成“离开区域”，下一轮再
        # 检测到又算“重新进入”，静态场景会每 5 秒刷一批 entered_zone。
        self._zone_present_ts = {}
        # 离岗检测运行时状态
        self._zone_last_present_ts = {}  # (zone_id, biz_id) -> 最近一次区域内出现匹配目标的 ts
        self._absence_fired = set()      # (zone_id, biz_id) 本次离岗已报警（回岗后自动重新武装）
        self._zone_config_warned = set()
        self._zone_added_at = {}
        self._start_ts = 0.0
        self._last_frame_ts = 0.0
        self._validate_zones()

    def _validate_zones(self):
        for z in self.zone_polygons or []:
            coords = z.get("coords") or []
            zid = z.get("id")
            for r in (z.get("biz_algorithms") or []):
                flow = int(r.get("flow_type") or 0)
                post = r.get("post_process") or ""
                if flow not in (1, 3, 4):
                    continue
                if post in ("AREA", "DWELL", "DENSITY", "LINE_CROSS", "LINE_COUNT", "DIRECTION", "ABSENCE"):
                    if len(coords) < 3 and post in ("AREA", "DWELL", "DENSITY", "ABSENCE"):
                        key = (zid, post)
                        if key not in self._zone_config_warned:
                            self._zone_config_warned.add(key)
                            logger.warning(
                                "pipeline[%s] 布控 #%s「%s」缺少有效区域(≥3点)，%s 不会触发",
                                self.stream_code, zid, z.get("name") or "—", post,
                            )

    def set_zone_polygons(self, zones, analyze_fps=None, config_revision=None, workflows=None):
        with self._config_lock:
            self._pending_config = (zones or [], analyze_fps, config_revision, workflows)

    def _apply_pending_config(self):
        with self._config_lock:
            config, self._pending_config = self._pending_config, None
        if config is None:
            return
        self.zone_polygons, fps, revision, workflows = config
        if workflows is not None and self._workflows is not None:
            self._workflows.configure(workflows)
        if fps is not None or workflows is not None:
            self._set_analyze_fps(self.analyze_fps if fps is None else fps)
        self._build_execution_plan(reset_scope=True)
        self._validate_zones()
        self._config_revision = revision

    def _build_execution_plan(self, reset_scope=False):
        """Rebuild timing/model routing for the current zone set.

        ``reset_scope=True`` is the hot-reload path.  It must only discard
        runtime state that belongs to rules which changed; wiping every zone
        made unrelated cameras' rules blink into "starting" whenever a single
        rule was edited, and made bulk imports look like a permanent warm-up.
        """
        old_signatures = getattr(self, "_zone_signatures", {})
        new_polygons = list(self.zone_polygons or [])
        new_signatures = {str(zone.get("id")): self._zone_signature(zone) for zone in new_polygons}
        added = set(new_signatures) - set(old_signatures)
        changed = {key for key in new_signatures if key in old_signatures
                   and old_signatures[key] != new_signatures[key]}
        removed = set(old_signatures) - set(new_signatures)
        now = time.monotonic()
        self._zone_signatures = new_signatures
        added_at = dict(getattr(self, "_zone_added_at", {}))
        for key in removed:
            added_at.pop(key, None)
        for key in added:
            added_at[key] = now
        self._zone_added_at = added_at
        reset_ids = removed | changed
        if reset_scope and reset_ids:
            self._forget_zone_runtime_state(reset_ids)
        elif reset_scope and not old_signatures:
            self._forget_zone_runtime_state(set(new_signatures))
        # Preserve runtime health for zones that did not change.  Adding one
        # new rule used to wipe ``_zone_health`` for the whole camera, so every
        # existing zone briefly reported "starting" and the console looked
        # stuck after a bulk import.
        live_zones = set(new_signatures)
        self._zone_health = {key: value for key, value in self._zone_health.items()
                             if key in live_zones and key not in reset_ids}
        self._execution_plan = CameraExecutionPlan(new_polygons,
            [detector["algorithm_id"] for detector in self._detectors], self.analyze_fps)
        live_models = {str(detector["algorithm_id"]) for detector in self._detectors}
        self._model_health = {key: value for key, value in self._model_health.items() if key in live_models}
        self._last_zone_observation = {}
        self._model_order = collections.deque(detector["algorithm_id"] for detector in self._detectors)
        self._needs_motion = (bool(self._execution_plan.fallback_ids)
                              or bool(self._execution_plan.motion_only_ids)
                              or any(rule.get("flow_type") == 2 for zone in new_polygons
                                     for rule in zone.get("biz_algorithms", ())))

    @staticmethod
    def _zone_signature(zone):
        rules = sorted(
            (rule.get("id"), rule.get("small_model_id") or rule.get("detector_model_id"),
             rule.get("post_process"), rule.get("rule_version"), rule.get("flow_type"),
             rule.get("cooldown_sec"), rule.get("dwell_threshold"),
             rule.get("density_threshold"), rule.get("absence_threshold"),
             rule.get("count_mode"), rule.get("count_direction"),
             rule.get("count_period"), rule.get("count_shift_start"),
             rule.get("min_displacement_ratio"),
             rule.get("forward_count_threshold"), rule.get("reverse_count_threshold"),
             rule.get("ref_angle"), rule.get("angle_tolerance"))
            for rule in (zone.get("biz_algorithms") or ())
        )
        return (zone.get("coordinates") or zone.get("coords") or "",
                zone.get("line_a") or "", zone.get("line_b") or "",
                zone.get("is_required"), zone.get("loiter_threshold"),
                zone.get("density_threshold"), zone.get("absence_threshold"),
                zone.get("detect_interval_sec"), zone.get("detect_frames"),
                zone.get("enabled"), tuple(rules))

    def reset_zone_runtime_state(self):
        """热更新/重启布控后清空运行时状态，使进入区域报警可重新触发。"""
        self._forget_zone_runtime_state(None)

    def _forget_zone_runtime_state(self, zone_ids):
        """Forget tracking/dedup state, optionally limited to given zone IDs.

        Tracker-level state (``_last_zone_state``, ``_track_enter_ts`` …) is
        shared across zones, so it is only cleared when the whole pipeline is
        rebuilt.  Per-zone cooldowns can be removed surgically, which is what
        keeps the rest of the camera's rules reporting normal health.
        """
        whole = zone_ids is None
        ids = {str(key) for key in (zone_ids or ())}

        if whole:
            self._last_zone_state = {}
            self._track_enter_ts = {}
            self._track_centers = {}
            self._loiter_fired = set()
            self._line_cross_fired = set()
            self._direction_fired = set()
            self._density_fired = set()
            self._absence_fired = set()
            self._area_alarm_last_ts = {}
            self._area_episode = {}
            self._zone_present_ts = {}
            self._line_count_state = {}
            self._line_count_alert_ts = {}
            self._count_fired = set()
            self._rule_cooldown = {}
            self._zone_last_present_ts = {}
        else:
            def prune(keyed, index):
                return str(keyed[index]) not in ids

            self._last_zone_state = {tid: members - {int(zone) for zone in ids if str(zone).isdigit()}
                                     for tid, members in self._last_zone_state.items()}
            for attr in ("_loiter_fired", "_line_cross_fired", "_direction_fired"):
                setattr(self, attr, {key for key in getattr(self, attr) if prune(key, 1)})
            for attr in ("_area_alarm_last_ts", "_track_enter_ts", "_track_centers", "_zone_present_ts"):
                setattr(self, attr, {key: value for key, value in getattr(self, attr).items()
                                     if prune(key, 1)})
            self._count_fired = {key for key in self._count_fired if prune(key, 1)}
            self._rule_cooldown = {key: value for key, value in self._rule_cooldown.items()
                                   if prune(key, 0)}
            for attr in ("_density_fired", "_absence_fired"):
                setattr(self, attr, {key for key in getattr(self, attr) if prune(key, 0)})
            self._area_episode = {key: value for key, value in self._area_episode.items()
                                  if prune(key, 0)}
            for attr in ("_line_count_state", "_line_count_alert_ts", "_zone_last_present_ts"):
                setattr(self, attr, {key: item for key, item in getattr(self, attr).items()
                                     if prune(key, 0)})
        self._llm_zone_last_ts = {key: ts for key, ts in self._llm_zone_last_ts.items()
                                  if not (whole or str(key[0]) in ids)}
        if whole:
            self._llm_track_last_ts = {}
            self._llm_pending = set()
            self._visual_candidate_at = {}
            try:
                self._tracker.reset()
            except Exception:
                pass
        else:
            for attr in ("_llm_track_last_ts", "_visual_candidate_at"):
                value = getattr(self, attr)
                setattr(self, attr, {key: item for key, item in value.items() if prune(key, 1)})
            self._llm_pending = {key for key in self._llm_pending if prune(key, 0)}

    def _set_analyze_fps(self, analyze_fps):
        fps = float(analyze_fps)
        if fps <= 0:
            fps = 1.0
        self.analyze_fps = fps
        self._analyze_interval = 1.0 / fps
        try:
            self._frame_source.set_target_fps(max(2, math.ceil(max(fps, self._workflows.max_fps if self._workflows else 0))))
        except Exception:
            pass
        logger.info("pipeline[%s] 分析频率调整为 %.3f fps (间隔 %.2fs)",
                    self.stream_code, fps, self._analyze_interval)

    def _frame_size(self, frame_index):
        return self._last_h, self._last_w

    @staticmethod
    def _scale_zone(coords, w, h):
        if not coords or w <= 0 or h <= 0:
            return coords
        out = []
        for p in coords:
            try:
                nx, ny = float(p[0]), float(p[1])
            except Exception:
                continue
            if nx > 1.0 or ny > 1.0:
                return coords
            out.append((nx * w, ny * h))
        return out

    # ============ 解码线程 ============
    def _decode_loop(self):
        logger.info("pipeline[%s] 解码线程启动", self.stream_code)
        while self._decode_running and self._running:
            try:
                ok, frame = self._frame_source.read()
                if not ok or frame is None:
                    time.sleep(0.2)
                    continue
                self._last_frame_ts = time.time()
                with self._queue_lock:
                    if len(self._frame_queue) >= self._frame_queue.maxlen:
                        self._dropped_count += 1
                    self._frame_queue.append((frame, time.monotonic()))
                self._decoded_count += 1
                self._fps_window_decoded += 1
            except Exception as e:
                logger.warning("pipeline[%s] 解码异常: %s" % (self.stream_code, str(e)))
                time.sleep(0.5)
        try:
            self._frame_source.close()
        except Exception:
            pass
        logger.info("pipeline[%s] 解码线程退出 (decoded=%d dropped=%d)"
                    % (self.stream_code, self._decoded_count, self._dropped_count))

    def _pop_latest_frame(self):
        """取队列里最新一帧，丢弃中间帧（保证分析总是处理最近画面）"""
        with self._queue_lock:
            if not self._frame_queue:
                return None
            # 取最右（最新），清空其余
            frame = self._frame_queue[-1]
            self._dropped_count += len(self._frame_queue) - 1
            self._frame_queue.clear()
            return frame

    # ============ 分析循环 ============
    def run(self):
        self._running = True
        self._started.set()
        self._start_ts = time.time()
        self._decode_running = True
        self._decode_thread = threading.Thread(
            target=self._decode_loop, name="decode-%s" % self.stream_id, daemon=True)
        self._decode_thread.start()
        logger.info("pipeline[%s] 分析循环启动 analyze_fps=%.3f interval=%.2fs detectors=%d"
                    % (self.stream_code, self.analyze_fps, self._analyze_interval, len(self._detectors)))
        try:
            while self._running:
                self._apply_pending_config()
                sample = self._pop_latest_frame()
                if sample is None:
                    if self._workflows and self._frame_source.health_snapshot().get("stream_health") in (
                            "disconnected", "reconnecting", "stalled"):
                        self._workflows.gap(time.time(), "camera_disconnected")
                    self._refresh_fps()
                    time.sleep(0.02)
                    continue
                frame, captured_at = sample
                self._frame_index += 1
                try:
                    self._last_h, self._last_w = frame.shape[:2]
                except Exception:
                    pass
                self._last_frame = frame
                if time.monotonic() < self._shed_until:
                    if self._workflows:
                        self._workflows.gap(time.time(), "inference_throttled")
                    self._dropped_count += 1
                    self._refresh_fps()
                    time.sleep(0.05)
                    continue
                try:
                    if self._process_frame(frame, captured_at):
                        self._analyzed_count += 1
                        self._fps_window_analyzed += 1
                except Exception as e:
                    logger.warning("pipeline[%s] 处理帧异常: %s" % (self.stream_code, str(e)))
                    if self._workflows:
                        self._workflows.gap(time.time(), "frame_processing_failed")
                self._refresh_fps()
        except Exception as e:
            logger.exception("pipeline[%s] 异常: %s" % (self.stream_code, str(e)))
        finally:
            self._running = False
            self._decode_running = False
            if self._workflows is not None:
                self._workflows.close()
            try:
                if self._decode_thread and self._decode_thread.is_alive():
                    self._decode_thread.join(timeout=6.5)
            except Exception:
                pass
            logger.info("pipeline[%s] 已停止 (analyzed=%d)" % (self.stream_code, self._analyzed_count))

    def _refresh_fps(self):
        """每 1 秒滚动刷新一次解码/分析 FPS"""
        now = time.time()
        elapsed = now - self._fps_window_ts
        if elapsed >= 1.0:
            self._analysis_fps = self._fps_window_analyzed / elapsed
            self._decode_fps = self._fps_window_decoded / elapsed
            self._fps_window_analyzed = 0
            self._fps_window_decoded = 0
            self._fps_window_ts = now

    def _infer_models(self, frame, model_ids, captured_at, on_result=None):
        outcomes = {model_id: {"status": "model_unavailable"} for model_id in model_ids}
        remote = []
        for detector in self._detectors:
            model_id = detector["algorithm_id"]
            if model_id not in model_ids:
                continue
            engine = detector.get("engine")
            if isinstance(engine, RemoteDetector):
                remote.append(engine)
            elif engine and engine.ready():
                try:
                    infer = getattr(engine, "infer_frame", None) or engine.detect
                    outcomes[model_id] = {"status": "ok", "detections": infer(frame)}
                except Exception:
                    logger.exception("pipeline[%s] 模型 %s 推理失败", self.stream_code, model_id)
                    outcomes[model_id] = {"status": "inference_error"}
        if remote:
            groups = collections.defaultdict(list)
            for detector in self._detectors:
                engine = detector.get("engine")
                if engine not in remote:
                    continue
                spec = detector.get("spec") or engine._spec
                signature = (spec.get("artifact_digest") or spec.get("model_file"),
                             spec.get("input_width"), spec.get("input_height"), spec.get("device"))
                groups[signature].append(engine)
            for engines in groups.values():
                outcomes.update(engines[0].detect_frame(frame, engines, captured_at, on_result=on_result))
        return outcomes

    @staticmethod
    def _record_observation(health, key, status, missed_slots=0, target_fps=None):
        record = dict(health.get(key, {}))
        record["status"] = status
        record["updated_at"] = time.time()
        if status == "ok":
            record["last_success_at"] = record["updated_at"]
        if target_fps is not None:
            record["target_fps"] = target_fps
        counts = dict(record.get("counts", {}))
        counts[status] = counts.get(status, 0) + 1
        if missed_slots:
            counts["missed_slots"] = counts.get("missed_slots", 0) + missed_slots
        record["counts"] = counts
        health[key] = record

    def _process_frame(self, frame, captured_at=None):
        captured_at = time.monotonic() if captured_at is None else captured_at
        observed_at = time.time() - max(0.0, time.monotonic() - captured_at)
        motion_boxes = self._motion.detect(frame) if self._needs_motion else []
        has_motion = len(motion_boxes) > 0
        due, model_ids = self._execution_plan.select(captured_at, has_motion)
        if not due and not model_ids:
            return bool(self._workflows and self._workflows.tick(frame, captured_at, observed_at))
        if self._stream_model_results:
            processed = set()

            def process_model(model_id, result):
                if model_id not in processed:
                    self._apply_model_outcomes(frame, captured_at, observed_at, due, {model_id: result}, partial=True)
                    processed.add(model_id)

            outcomes = self._infer_models(frame, model_ids, captured_at, on_result=process_model)
            for model_id, result in outcomes.items():
                process_model(model_id, result)
        else:
            outcomes = self._infer_models(frame, model_ids, captured_at)
        if not self._stream_model_results:
            self._apply_model_outcomes(frame, captured_at, observed_at, due, outcomes)
        for entry in due:
            if not entry.requires_detection:
                continue
            statuses = {outcomes[model_id]["status"] for model_id in entry.model_ids}
            zone_status = "ok" if statuses == {"ok"} else ("disabled" if statuses == {"disabled"} else "unobserved")
            zone_id = entry.zone.get("id")
            self._record_observation(self._zone_health, str(zone_id), zone_status,
                                     self._execution_plan.missed_slots.get(zone_id, 0), 1 / entry.period)
        if has_motion:
            self._check_llm_zones(frame, motion_boxes, [entry.zone for entry in due], observed_at)
        if self._workflows:
            legacy = [(detector["spec"], outcomes[detector["algorithm_id"]]) for detector in self._detectors
                      if detector.get("spec") and detector["algorithm_id"] in outcomes]
            self._workflows.tick(frame, captured_at, observed_at, legacy)
        return bool(due or model_ids)

    def _apply_model_outcomes(self, frame, captured_at, observed_at, due, outcomes, partial=False):
        detections = []
        observed = set()
        shed = False
        for model_id, result in outcomes.items():
            status = result["status"]
            if status == "shed":
                shed = True
            self._record_observation(self._model_health, str(model_id), status)
            if status == "ok":
                observed.add(model_id)
                detections.extend(dict(detection, algorithm_id=model_id)
                                  for detection in result.get("detections", ()))
        if shed:
            self._note_shed()
        else:
            self._note_shed_recovered()
        active, ended, new_tracks, frame_index = self._tracker.update(detections, self._frame_index, observed)

        for tid in new_tracks:
            tr = next((t for t in active if t["track_id"] == tid), None)
            if tr:
                self._on_event({
                    "stream_id": self.stream_id,
                    "stream_code": self.stream_code,
                    "type": "object_start",
                    "track_id": tid,
                    "label": tr.get("label", "unknown"),
                    "box": tr.get("box"),
                    "score": tr.get("score", 0),
                    "timestamp": time.time(),
                })

        # 已停用每帧 on_track_snapshot 回调：
        # 原实现会每帧调 touch_tracks 写 DB（last_seen/duration/confidence），
        # 非报警却高频写库，是布控期间 SQLite 写锁与页面卡顿的主要来源。
        # 现仅保留 object_start/object_end 事件 + 业务报警事件写库，
        # 满足"仅业务算法报警才写入"的要求。
        # self._on_track_snapshot(self.stream_id, frame_index, active, has_motion)

        for tid in ended:
            self._forget_track(tid)
            self._on_event({
                "stream_id": self.stream_id,
                "stream_code": self.stream_code,
                "type": "object_end",
                "track_id": tid,
                "timestamp": time.time(),
            })

        track_models = None
        for entry in due:
            zid = entry.zone.get("id")
            if not entry.requires_detection:
                continue
            relevant = entry.model_ids & outcomes.keys() if partial else entry.model_ids
            successful = relevant & observed
            missing = relevant - successful
            gaps = set(missing)
            for model_id in relevant:
                key = (zid, model_id)
                previous = self._last_zone_observation.get(key)
                if model_id in missing:
                    self._last_zone_observation.pop(key, None)
                else:
                    if previous is not None and captured_at - previous > 2.5 * entry.period:
                        gaps.add(model_id)
                    self._last_zone_observation[key] = captured_at
            if gaps:
                if track_models is None:
                    track_models = {track.track_id: track.algorithm_id for track in self._tracker.all_active()}
                self._invalidate_zone_observation(zid, gaps, track_models,
                                                  self._execution_plan.rules_for_models(entry, gaps))
            if not successful:
                continue
            tracks = [track for track in active if track["algorithm_id"] in successful]
            zone = dict(entry.zone, biz_algorithms=self._execution_plan.rules_for_models(entry, successful))
            self._check_zones(tracks, frame_index, frame, [zone], successful, observed_at)

    def _note_shed(self):
        """Back off after the scheduler dropped a frame for capacity."""
        if self._shed_frame_index == self._frame_index:
            return
        self._shed_frame_index = self._frame_index
        self._shed_count += 1
        self._shed_level = min(4, self._shed_level + 1)
        pause = min(8.0, 0.5 * (2 ** self._shed_level))
        self._shed_until = time.monotonic() + pause
        logger.warning("pipeline[%s] 推理过载，暂停分析 %.1fs（第 %d 次）",
                       self.stream_code, pause, self._shed_count)

    def _note_shed_recovered(self):
        if self._shed_level and time.monotonic() >= self._shed_until:
            self._shed_level = max(0, self._shed_level - 1)

    def _invalidate_zone_observation(self, zone_id, model_ids, track_models, rules):
        for records in (self._track_enter_ts, self._track_centers):
            for key in list(records):
                if key[1] == zone_id and track_models.get(key[0]) in model_ids:
                    records.pop(key)
        for rule in rules:
            self._zone_last_present_ts.pop((zone_id, rule.get("id")), None)

    def _forget_track(self, track_id):
        self._last_zone_state.pop(track_id, None)
        for records in (self._track_enter_ts, self._track_centers, self._area_alarm_last_ts,
                        self._zone_present_ts,
                        self._llm_track_last_ts, self._visual_candidate_at):
            for key in list(records):
                if key[0] == track_id:
                    records.pop(key)
        for records in (self._loiter_fired, self._line_cross_fired, self._direction_fired):
            records.difference_update([key for key in records if key[0] == track_id])
        self._count_fired.difference_update([key for key in self._count_fired if key[0] == track_id])

    def _emit_biz_alarm(self, event_type, frame, tr, zone_cfg, biz_rule, track_id, zone_id, box, now, **extra):
        """Commit a candidate to the alarm spool, or use the legacy synchronous snapshot."""
        if not biz_rule:
            return False
        cooldown = 0
        try:
            cooldown = int(biz_rule.get("cooldown_sec") or 0)
        except (TypeError, ValueError):
            cooldown = 0
        cooldown_key = (zone_id, biz_rule.get("id"), event_type)
        if cooldown > 0:
            last = self._rule_cooldown.get(cooldown_key, 0)
            if last and now - last < cooldown:
                return False
        evt = {
            "event_id": uuid4().hex,
            "notification_mode": biz_rule.get("notification_mode", "auto"),
            "verification_status": "verified" if int(biz_rule.get("flow_type") or 0) in (2, 3) else "not_required",
            "stream_id": self.stream_id,
            "stream_code": self.stream_code,
            "type": event_type,
            "track_id": track_id,
            "zone_id": zone_id,
            "label": (tr or {}).get("label", ""),
            "timestamp": now,
            "box": box,
        }
        evt.update(extra)
        self._attach_alarm_context(evt, event_type, tr or {}, zone_cfg, biz_rule)
        if self._alarm_sink is not None:
            flow = int(biz_rule.get("flow_type") or 0)
            visual = flow == 2 or (flow == 3 and biz_rule.get("post_process") != "LINE_COUNT")
            key = (track_id, zone_id, biz_rule.get("id"), event_type)
            if visual and flow == 3 and now - self._visual_candidate_at.get(key, 0) < 6:
                return False
            evt.update(flow_type=flow, rule_version=biz_rule.get("rule_version"),
                       llm_version=biz_rule.get("llm_version"),
                       verification_status="pending" if visual else "verified" if flow == 3 else "not_required",
                       model_id=(tr or {}).get("algorithm_id"))
            evt["model_revision"] = next((item.get("revision") for item in self._detectors
                                          if item["algorithm_id"] == evt["model_id"]), None)
            track = {key: (tr or {}).get(key) for key in ("box", "label")}
            try:
                accepted = self._alarm_sink(evt, frame, (zone_cfg or {}).get("coords") or [], track)
            except Exception as exc:
                logger.warning("pipeline[%s] alarm spool error: %s", self.stream_code, type(exc).__name__)
                accepted = False
            # Async handoff only guarantees admission to a bounded queue; the
            # durable commit is reported separately as ``alarm_async.committed``.
            self._alarm_counts["accepted" if accepted else "rejected"] += 1
            if accepted and visual and flow == 3:
                self._visual_candidate_at[key] = now
            if accepted and cooldown > 0:
                self._rule_cooldown[cooldown_key] = now
            return accepted
        snap_path = self._save_alarm_snapshot(frame, tr, zone_cfg, event_type)
        if not snap_path:
            logger.warning("pipeline[%s] alarm snapshot failed (%s)", self.stream_code, event_type)
            return False
        evt["snapshot_path"] = snap_path
        self._on_event(evt)
        if cooldown > 0:
            self._rule_cooldown[cooldown_key] = now
        return True

    def _matched_area_rules(self, tr, zone_cfg):
        """旧名兼容：仅返回 AREA 后处理的匹配规则"""
        from app.analysis.biz_rules import matched_area_rules
        rules = (zone_cfg or {}).get("biz_algorithms") or []
        if not rules:
            return []
        return matched_area_rules(tr, zone_cfg)

    def _matched_rules(self, tr, zone_cfg):
        """统一调度：返回与当前目标匹配的所有后处理规则（AREA/LINE_CROSS/DIRECTION/DENSITY/DWELL）"""
        from app.analysis.biz_rules import matched_rules_for_track
        rules = (zone_cfg or {}).get("biz_algorithms") or []
        if not rules:
            return []
        return matched_rules_for_track(tr, zone_cfg)

    def _should_alarm_track_in_zone(self, tr, zone_cfg):
        """该目标在区域内是否需要被关注（命中任意后处理规则）"""
        rules = (zone_cfg or {}).get("biz_algorithms") or []
        if not rules:
            return False
        return len(self._matched_rules(tr, zone_cfg)) > 0

    def _attach_alarm_context(self, event, event_type, tr, zone_cfg, biz_rule=None):
        from app.analysis.biz_rules import build_alarm_context
        ctx = build_alarm_context(event_type, tr, zone_cfg, biz_rule)
        event.update(ctx)
        if ctx.get("alarm_reason"):
            event["description"] = ctx["alarm_reason"]
        return event

    def _llm_verify_track(self, frame, tr, biz_rule):
        """流程3：对大模型做二次校验"""
        llm = biz_rule.get("llm") or {}
        flow = int(biz_rule.get("flow_type") or 0)
        if flow == 3 and (not llm or not biz_rule.get("llm_prompt")):
            logger.warning("pipeline[%s] 流程3 缺少 LLM 配置，跳过报警" % self.stream_code)
            return False
        if not llm or not biz_rule.get("llm_prompt"):
            return True
        tid = tr.get("track_id")
        key = (tid, biz_rule.get("id"))
        now = time.time()
        if now - self._llm_track_last_ts.get(key, 0) < 6.0:
            return False
        if not _CV2_AVAILABLE or frame is None:
            return False
        box = tr.get("box") or []
        if len(box) < 4:
            return False
        try:
            h, w = frame.shape[:2]
            x1, y1, x2, y2 = [int(v) for v in box]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w, x2), min(h, y2)
            if x2 <= x1 or y2 <= y1:
                return False
            crop = frame[y1:y2, x1:x2]
            ok, buf = cv2.imencode('.jpg', crop)
            if not ok:
                return False
            from app.utils.LLMUtils import LLMUtils
            utils = LLMUtils(
                llm.get("api_url"), llm.get("api_key"), llm.get("timeout", 30),
                llm.get("inference_tool", "OpenAI"), llm.get("model_name"),
            )
            result = utils.infer(biz_rule.get("llm_prompt", ""), buf.tobytes())
            passed = LLMUtils.check_happen(result, biz_rule.get("llm_validate", ""))
            # 无论 LLM 判定是否通过，都更新冷却时间，避免每帧反复调用 LLM API
            self._llm_track_last_ts[key] = now
            return passed
        except Exception as e:
            logger.warning("pipeline[%s] LLM 校验失败: %s" % (self.stream_code, str(e)))
            return False

    def _verify_rule(self, frame, track, rule):
        """Decide whether a candidate may be admitted to the alarm spool.

        LLM verification for flow-3 rules is *not* performed here.  A single
        multimodal call is a network round trip with a 30s timeout; running it
        inline blocked the whole camera's sampling loop, so one slow API looked
        like a stalled pipeline (111: 250 frames decoded, 3 analysed).  The
        candidate is admitted with ``verification_status="pending"`` and the
        dedicated alarm consumer process performs the visual check off the
        analysis thread -- that is what ``verify_visual`` exists for.
        """
        if self._alarm_sink is not None:
            # 全部候选（含 LINE_COUNT）直接入队，LLM 复核由独立消费进程执行，
            # 分析线程绝不等待网络请求。
            return True
        return int(rule.get("flow_type") or 0) != 3 or self._llm_verify_track(frame, track, rule)

    def _check_llm_zones(self, frame, motion_boxes, zones, now):
        """流程2：纯大模型 + 区域运动触发"""
        if not _CV2_AVAILABLE or frame is None or not motion_boxes:
            return
        from app.analysis.biz_rules import llm_rules_for_zone
        from app.utils.LLMUtils import LLMUtils
        h, w = frame.shape[:2]
        for z in zones:
            for rule in llm_rules_for_zone(z):
                if int(rule.get("flow_type") or 0) != 2:
                    continue
                key = (z.get("id"), rule.get("id"))
                if now - self._llm_zone_last_ts.get(key, 0) < 8.0:
                    continue
                coords = self._scale_zone(z.get("coords", []), w, h)
                motion_in = False
                hit_box = None
                for mb in motion_boxes:
                    box = mb.get("box") or []
                    if len(box) >= 4:
                        cx = (box[0] + box[2]) / 2
                        cy = (box[1] + box[3]) / 2
                        if self._point_in_polygon((cx, cy), coords):
                            motion_in = True
                            hit_box = box
                            break
                if not motion_in:
                    continue
                if self._alarm_sink is not None:
                    track = {"box": hit_box, "label": "llm", "track_id": 0}
                    if self._emit_biz_alarm("entered_zone", frame, track, z, rule,
                                            track_id=0, zone_id=z.get("id"), box=hit_box, now=now):
                        self._llm_zone_last_ts[key] = now
                    continue
                self._start_llm_verification(key, frame, hit_box, z, rule, now)

    def _start_llm_verification(self, key, frame, hit_box, zone, rule, now):
        """Run a multimodal check off the analysis thread.

        The LLM call is a network round trip with a 30s default timeout. Doing it
        inline blocked frame sampling for the whole camera, which looked like a
        stalled pipeline and flipped ``healthy`` to false. At 50 cameras one
        slow API would freeze every stream that shares the analysis owner.
        """
        if key in self._llm_pending:
            return
        try:
            ok, buf = cv2.imencode('.jpg', frame)
        except Exception as exc:
            logger.warning("pipeline[%s] LLM 图像编码失败: %s", self.stream_code, type(exc).__name__)
            return
        if not ok:
            return
        payload = buf.tobytes()
        self._llm_pending.add(key)
        snapshot = (frame.copy() if hasattr(frame, "copy") else frame)

        def _worker():
            try:
                from app.utils.LLMUtils import LLMUtils

                llm = rule.get("llm") or {}
                utils = LLMUtils(
                    llm.get("api_url"), llm.get("api_key"), llm.get("timeout", 30),
                    llm.get("inference_tool", "OpenAI"), llm.get("model_name"),
                )
                result = utils.infer(rule.get("llm_prompt", ""), payload)
                happened = LLMUtils.check_happen(result, rule.get("llm_validate", ""))
            except Exception as exc:
                logger.warning("pipeline[%s] LLM 区域分析失败: %s", self.stream_code, type(exc).__name__)
                happened = False
            finally:
                self._llm_pending.discard(key)
                # Cooldown applies to both verdicts: a negative result must not
                # be retried on every following frame.
                self._llm_zone_last_ts[key] = now
            if not happened:
                return
            try:
                self._emit_biz_alarm(
                    "entered_zone", snapshot, {"box": hit_box, "label": "llm", "track_id": 0},
                    zone, rule, track_id=0, zone_id=zone.get("id"), box=hit_box, now=now,
                )
            except Exception as exc:
                logger.warning("pipeline[%s] LLM 报警提交失败: %s", self.stream_code, type(exc).__name__)

        threading.Thread(target=_worker, name="llm-verify-%s" % self.stream_id, daemon=True).start()

    def _process_line_rules(self, tr, zone_cfg, zid, tid, box, prev_center, cur_center, w, h, frame, now):
        """LINE_CROSS / LINE_COUNT 后处理（需 zone 已配置 line_a/line_b）。"""
        if not prev_center:
            return
        matched_rules = self._matched_rules(tr, zone_cfg)
        if not matched_rules:
            return
        line_a = (zone_cfg or {}).get("line_a")
        line_b = (zone_cfg or {}).get("line_b")
        if not line_a or not line_b:
            return
        ax = float(line_a[0]) * w
        ay = float(line_a[1]) * h
        bx = float(line_b[0]) * w
        by = float(line_b[1]) * h

        line_rules = [r for r in matched_rules if r.get("post_process") == "LINE_CROSS"]
        for lr in line_rules:
            key = (tid, zid, lr.get("id"))
            if key in self._line_cross_fired:
                continue
            if self._cross_line(prev_center, cur_center, (ax, ay), (bx, by)):
                if not self._verify_rule(frame, tr, lr):
                    continue
                if self._emit_biz_alarm(
                    "line_cross", frame, tr, zone_cfg, lr,
                    track_id=tid, zone_id=zid, box=box, now=now,
                ):
                    self._line_cross_fired.add(key)

        count_rules = [r for r in matched_rules if r.get("post_process") == "LINE_COUNT"]
        for cr in count_rules:
            direction = self._cross_line_direction(prev_center, cur_center, (ax, ay), (bx, by))
            if not direction:
                continue
            if not self._verify_rule(frame, tr, cr):
                continue
            counts = self._get_line_counts(zid, cr.get("id"))
            counts[direction] = int(counts.get(direction) or 0) + 1
            if int(cr.get("count_mode") or 0) == 1:
                # 统计模式：只记指标，不发报警；同一条轨迹同一方向只计一次，
                # 防止目标压线抖动被重复计数。
                key = (tid, zid, cr.get("id"), direction)
                if key in self._count_fired:
                    continue
                if self._emit_count(tr, zone_cfg, cr, direction, tid, zid, now):
                    self._count_fired.add(key)
            else:
                self._maybe_alert_line_count(frame, tr, zone_cfg, cr, direction, counts, tid, zid, box, now)

    def _emit_count(self, tr, zone_cfg, biz_rule, direction, track_id, zone_id, now):
        """统计事件：由主进程聚合落库，不占报警表。"""
        try:
            self._on_event({
                "type": "count",
                "stream_id": self.stream_id,
                "stream_code": self.stream_code,
                "zone_id": zone_id,
                "biz_id": biz_rule.get("id"),
                "direction": direction,
                "label": (tr or {}).get("label", ""),
                "track_id": track_id,
                "timestamp": now,
                "meta": {
                    "zone_name": (zone_cfg or {}).get("name", ""),
                    "rule_name": biz_rule.get("name", ""),
                    "algorithm_id": (tr or {}).get("algorithm_id"),
                },
            })
            return True
        except Exception as exc:
            logger.warning("pipeline[%s] count event error: %s", self.stream_code, exc)
            return False

    def _fire_area_alarms(self, tr, zid, zone_cfg, prev_zones, frame, box, now, tid):
        """区域入侵按目标、区域和业务算法维护冷却。

        A track that stays inside a zone must not re-alarm every sampling
        period.  Rewriting the cooldown every five seconds turned one person
        standing in front of a camera into thousands of rows, saturated the
        alarm spool and kept SQLite in a permanently locked state.  Only a
        genuine re-entry (the track left the polygon and came back) starts a
        new alarm episode.  Link the episode cooldown to the rule's dwell
        threshold when it has one; otherwise use a conservative floor.
        """
        matched_rules = self._matched_rules(tr, zone_cfg)
        if not matched_rules:
            return False
        is_new = zid not in prev_zones
        grace = self._zone_exit_grace(zone_cfg, zone_cfg.get("detect_frames") if zone_cfg else None)
        for rule in matched_rules:
            post = rule.get("post_process")
            key = (tid, zid, rule.get("id"))
            if post == "AREA":
                episode_key = (zid, rule.get("id"))
                last_present = self._area_episode.get(episode_key, 0)
                if last_present and now - last_present < grace:
                    self._area_episode[episode_key] = now
                    continue
                if self._verify_rule(frame, tr, rule) and self._emit_biz_alarm(
                        "entered_zone", frame, tr, zone_cfg, rule, track_id=tid, zone_id=zid,
                        box=box, now=now):
                    self._area_episode[episode_key] = now
                    self._area_alarm_last_ts[key] = now
                continue
            # DWELL 只在达到滞留阈值后由 _check_zones 的阈值循环触发；
            # 进入区域时先报一条 entered_zone 会造成一次滞留两条报警。
        self._track_enter_ts.setdefault((tid, zid), now)
        return True

    @staticmethod
    def _zone_exit_grace(zone_cfg, detect_frames=None):
        """How long a missing detection may still count as "inside".

        The grace scales with the rule's sampling period, because a 5s zone is
        simply not looked at between slots.  The floor covers detectors that
        intermittently miss small or occluded objects on consecutive slots.
        """
        try:
            period = float((zone_cfg or {}).get("detect_interval_sec") or 0)
        except (TypeError, ValueError):
            period = 0.0
        # ``detect_frames`` 的真实语义是“每个 detect_interval_sec 内抽 M 帧”，
        # 不是“连续 M 个采样点确认”。以前把它乘进滞回时间，低帧率大区
        # 会被放大成几十秒，目标离开后仍被当成在区域内。
        return max(15.0, 3.0 * period)

    def _leave_zone(self, tid, zid, label, now):
        self._on_event({
            "stream_id": self.stream_id, "stream_code": self.stream_code,
            "type": "left_zone", "track_id": tid, "zone_id": zid,
            "label": label, "timestamp": now,
        })
        self._track_enter_ts.pop((tid, zid), None)
        self._zone_present_ts.pop((tid, zid), None)
        # 清理该目标在该区域所有算法的滞留标记
        self._loiter_fired = {key for key in self._loiter_fired if key[:2] != (tid, zid)}
        # 清理该目标在该区域的所有越线/方向标记与阈值节流
        self._line_cross_fired = {key for key in self._line_cross_fired if key[:2] != (tid, zid)}
        self._direction_fired = {key for key in self._direction_fired if key[:2] != (tid, zid)}
        self._area_alarm_last_ts = {key: value for key, value in self._area_alarm_last_ts.items()
                                    if key[:2] != (tid, zid)}

    def _check_zones(self, active, frame_index, frame, zones, observed_models, now):
        from app.analysis.biz_rules import track_matches_density_rule

        h, w = self._frame_size(frame_index)
        cur_state = {}
        zone_tracks = collections.defaultdict(list)
        zone_by_id = {z.get("id"): z for z in zones}
        polygons = {zid: self._scale_zone(zone.get("coords", []), w, h)
                    for zid, zone in zone_by_id.items()}

        for tr in active:
            tid = tr["track_id"]
            box = tr["box"]
            cx = (box[0] + box[2]) / 2
            cy = (box[1] + box[3]) / 2
            physical_in = set()
            for zid, coords in polygons.items():
                if self._point_in_polygon((cx, cy), coords):
                    physical_in.add(zid)
                    zone_tracks[zid].append(tr)
            prev = self._last_zone_state.get(tid, set()) & zone_by_id.keys()
            confirmed = set(prev & physical_in)

            for zid in physical_in:
                zone_cfg = zone_by_id.get(zid)
                if not self._should_alarm_track_in_zone(tr, zone_cfg):
                    logger.debug(
                        "pipeline[%s] track %s in zone %s but no biz rule matched (label=%s algo=%s)",
                        self.stream_code, tid, zid, tr.get("label"), tr.get("algorithm_id"),
                    )
                    confirmed.add(zid)
                    continue
                self._fire_area_alarms(tr, zid, zone_cfg, prev, frame, box, now, tid)
                confirmed.add(zid)

            for zid in physical_in:
                self._zone_present_ts[(tid, zid)] = now

            for zid in prev - physical_in:
                # Intermittent detector misses must not end the episode.  Only
                # a sustained absence re-arms "entered_zone"; otherwise static
                # objects (chairs, TVs, keyboards) re-alarm every sampling slot.
                grace = self._zone_exit_grace(zone_by_id.get(zid))
                if now - self._zone_present_ts.get((tid, zid), 0) < grace:
                    confirmed.add(zid)
                    continue
                self._leave_zone(tid, zid, tr.get("label"), now)

            for zid in confirmed:
                ts = self._track_enter_ts.get((tid, zid))
                if not ts:
                    continue
                zone_cfg = zone_by_id.get(zid)
                matched_rules = self._matched_rules(tr, zone_cfg)
                if not matched_rules:
                    continue

                # —— DWELL / AREA 滞留报警：每个规则独立阈值（规则 > 区域） ——
                dwell_rules = [r for r in matched_rules if r.get("post_process") in ("AREA", "DWELL")]
                for matched in dwell_rules:
                    threshold = int(matched.get("dwell_threshold") or
                                    (zone_cfg or {}).get("loiter_threshold") or 0)
                    if not threshold or (now - ts) < threshold:
                        continue
                    biz_id = matched.get("id")
                    if (tid, zid, biz_id) in self._loiter_fired:
                        continue  # 该算法本次停留已报过，不重复
                    if not self._verify_rule(frame, tr, matched):
                        continue
                    tr_loiter = dict(tr)
                    tr_loiter["duration"] = now - ts
                    evt_type = "dwell" if matched.get("post_process") == "DWELL" else "loiter"
                    if self._emit_biz_alarm(
                        evt_type, frame, tr_loiter, zone_cfg, matched,
                        track_id=tid, zone_id=zid, box=box, now=now,
                        duration=now - ts,
                    ):
                        self._loiter_fired.add((tid, zid, biz_id))

                # —— DIRECTION 方向入侵 ——
                prev_center = self._track_centers.get((tid, zid))
                cur_center = (cx, cy)
                dir_rules = [r for r in matched_rules if r.get("post_process") == "DIRECTION"]
                for dr in dir_rules:
                    if prev_center:
                        dx = cur_center[0] - prev_center[0]
                        dy = cur_center[1] - prev_center[1]
                        # 画面轻微抖动不应判成方向事件；按画面尺寸取最小位移。
                        try:
                            min_ratio = float(dr.get("min_displacement_ratio") or 0.02)
                        except (TypeError, ValueError):
                            min_ratio = 0.02
                        if (dx * dx + dy * dy) ** 0.5 < max(1.0, min(w, h) * min_ratio):
                            continue
                        ref_angle = float(dr.get("ref_angle", 90.0))
                        tol = float(dr.get("angle_tolerance", 45.0))
                        if self._direction_match(dx, dy, ref_angle, tol):
                            # 方向匹配：去重节流（同目标同区域同算法 60 秒内只报一次）
                            dir_key = (tid, zid, dr.get("id"))
                            if dir_key in self._direction_fired:
                                continue
                            if not self._verify_rule(frame, tr, dr):
                                continue
                            if self._emit_biz_alarm(
                                "direction", frame, tr, zone_cfg, dr,
                                track_id=tid, zone_id=zid, box=box, now=now,
                            ):
                                self._direction_fired.add(dir_key)

                # 记录中心点供下一帧使用（移到循环外，避免多区域时覆盖 prev_center）
                # 见下方统一更新

            # —— 越线检测/计数：不依赖目标是否在多边形内 ——
            # 以前 is_required=1 时只有“中心点已确认在区域内”的目标才会判越线，
            # 目标从区域外斜穿、或线画在区域边缘时会漏计。
            cur_center = (cx, cy)
            for z in zones:
                zid = z.get("id")
                prev_center = self._track_centers.get((tid, zid))
                self._process_line_rules(
                    tr, z, zid, tid, box, prev_center, cur_center, w, h, frame, now)

            cur_state[tid] = confirmed
            for zid in zone_by_id:
                self._track_centers[(tid, zid)] = (cx, cy)

        # —— DENSITY 密度报警（区域级，每帧检查）：每个匹配的密度算法独立触发 ——
        for z in zones:
            zid = z.get("id")
            density_rules = [r for r in (z.get("biz_algorithms") or [])
                             if r.get("post_process") == "DENSITY" and int(r.get("flow_type") or 0) in (1, 3, 4)]
            if not density_rules:
                continue
            # 每个匹配的密度算法独立触发报警
            for dr in density_rules:
                biz_id = dr.get("id")
                threshold = int(dr.get("density_threshold") or z.get("density_threshold") or 0)
                count = sum(track_matches_density_rule(track, dr) for track in zone_tracks[zid])
                if not threshold or count < threshold:
                    self._density_fired.discard((zid, biz_id))
                    continue
                if (zid, biz_id) in self._density_fired:
                    continue  # 该算法本次密度已报过，不重复
                tr_stub = {"density_count": count, "label": "—", "track_id": 0}
                if self._emit_biz_alarm(
                    "density", frame, tr_stub, z, dr,
                    track_id=0, zone_id=zid, box=None, now=now,
                    density_count=count,
                ):
                    self._density_fired.add((zid, biz_id))

        # —— ABSENCE 离岗检测（区域级，每帧检查）：区域内连续 absence_threshold 秒
        #    无匹配目标则报警；目标回岗后自动重新武装，可再次触发 ——
        from app.analysis.biz_rules import track_matches_absence_rule
        for z in zones:
            zid = z.get("id")
            absence_rules = [r for r in (z.get("biz_algorithms") or [])
                             if r.get("post_process") == "ABSENCE" and int(r.get("flow_type") or 0) in (1, 3, 4)]
            if not absence_rules:
                continue
            coords = polygons[zid]
            if not coords or len(coords) < 3:
                continue
            for ar in absence_rules:
                biz_id = ar.get("id")
                key = (zid, biz_id)
                present = False
                for tr in active:
                    box = tr["box"]
                    cx = (box[0] + box[2]) / 2
                    cy = (box[1] + box[3]) / 2
                    if not self._point_in_polygon((cx, cy), coords):
                        continue
                    if track_matches_absence_rule(tr, ar):
                        present = True
                        break
                if present:
                    # 有人在场：刷新在场时间戳，并重新武装报警
                    self._zone_last_present_ts[key] = now
                    self._absence_fired.discard(key)
                    continue
                threshold = int(ar.get("absence_threshold") or z.get("absence_threshold") or 0)
                if not threshold:
                    continue
                last_present = self._zone_last_present_ts.get(key)
                if last_present is None:
                    # 首次观测：从当前时刻起算离岗计时
                    self._zone_last_present_ts[key] = now
                    continue
                gone = now - last_present
                if gone < threshold:
                    continue
                if key in self._absence_fired:
                    continue  # 本次离岗已报过，回岗后才会重新触发
                tr_stub = {"label": "—", "track_id": 0, "absence_seconds": gone}
                if self._emit_biz_alarm(
                    "absence", frame, tr_stub, z, ar,
                    track_id=0, zone_id=zid, box=None, now=now,
                    absence_seconds=gone,
                ):
                    self._absence_fired.add(key)

        untouched = {track.track_id for track in self._tracker.all_active()
                     if track.algorithm_id not in observed_models}
        for tid in (self._last_zone_state.keys() | cur_state.keys()) - untouched:
            confirmed = self._last_zone_state.get(tid, set()) - zone_by_id.keys()
            confirmed.update(cur_state.get(tid, ()))
            # The track may be missing from this sampling slot entirely.  Keep
            # its zone membership during the grace window so a later detection
            # is not misread as a fresh entry.
            for zid in (self._last_zone_state.get(tid, set()) & zone_by_id.keys()) - confirmed:
                if now - self._zone_present_ts.get((tid, zid), 0) < self._zone_exit_grace(zone_by_id.get(zid)):
                    confirmed.add(zid)
                else:
                    self._leave_zone(tid, zid, None, now)
            if confirmed:
                self._last_zone_state[tid] = confirmed
            else:
                self._last_zone_state.pop(tid, None)
        for records in (self._track_enter_ts, self._track_centers):
            for key in list(records):
                if key[1] in zone_by_id and key[0] not in cur_state and key[0] not in untouched:
                    records.pop(key)

    def _cross_line(self, prev_pt, cur_pt, line_a, line_b):
        from app.analysis.biz_rules import cross_line_segment
        return cross_line_segment(prev_pt, cur_pt, line_a, line_b)

    def _cross_line_direction(self, prev_pt, cur_pt, line_a, line_b):
        from app.analysis.biz_rules import cross_line_direction
        return cross_line_direction(prev_pt, cur_pt, line_a, line_b)

    def _line_count_key(self, zone_id, biz_id):
        return (int(zone_id or 0), int(biz_id or 0))

    def _get_line_counts(self, zone_id, biz_id):
        key = self._line_count_key(zone_id, biz_id)
        st = self._line_count_state.get(key)
        if not st:
            st = {"forward": 0, "reverse": 0}
            self._line_count_state[key] = st
        return st

    def _maybe_alert_line_count(self, frame, tr, zone_cfg, lr, direction, counts, track_id, zone_id, box, now):
        biz_id = lr.get("id")
        threshold = int(lr.get("forward_count_threshold" if direction == "forward" else "reverse_count_threshold") or 0)
        if threshold <= 0:
            return
        current = int(counts.get(direction) or 0)
        if current < threshold:
            return
        alert_key = (zone_id, biz_id, direction)
        last_ts = self._line_count_alert_ts.get(alert_key, 0)
        if now - last_ts < 30.0:
            return
        tr_count = dict(tr)
        tr_count["line_count_direction"] = direction
        tr_count["forward_count"] = counts.get("forward", 0)
        tr_count["reverse_count"] = counts.get("reverse", 0)
        if self._emit_biz_alarm(
            "line_count", frame, tr_count, zone_cfg, lr,
            track_id=track_id, zone_id=zone_id, box=box, now=now,
            forward_count=counts.get("forward", 0),
            reverse_count=counts.get("reverse", 0),
            line_count_direction=direction,
        ):
            self._line_count_alert_ts[alert_key] = now

    def _direction_match(self, dx, dy, ref_angle_deg, tolerance_deg):
        from app.analysis.biz_rules import direction_match
        return direction_match(dx, dy, ref_angle_deg, tolerance_deg)

    def _alarm_snapshot_dir(self):
        """返回当日报警快照目录绝对路径：{storageAlarmDir}/{stream_code}/{YYYYMMDD}/"""
        from datetime import datetime as _dt
        base = self._storage_alarm_dir or os.path.join(os.getcwd(), "static", "storage", "alarm")
        day = _dt.now().strftime("%Y%m%d")
        code = "".join(c for c in str(self.stream_code or "unknown") if c.isalnum() or c in "_-") or "unknown"
        d = os.path.join(base, code, day)
        try:
            os.makedirs(d, exist_ok=True)
        except Exception as e:
            logger.warning("pipeline[%s] 创建快照目录失败 %s: %s" % (self.stream_code, d, e))
        return d

    def _alarm_rel_path(self, fname):
        """根据绝对路径计算浏览器可访问的相对路径（相对 static/ 根目录）"""
        import datetime as _dt2
        code = "".join(c for c in str(self.stream_code or "unknown") if c.isalnum() or c in "_-") or "unknown"
        day = _dt2.datetime.now().strftime("%Y%m%d")
        static_root = self._static_dir or os.path.join(os.getcwd(), "static")
        abs_path = os.path.join(self._alarm_snapshot_dir(), fname)
        try:
            rel = os.path.relpath(abs_path, static_root).replace("\\", "/")
            if rel.startswith(".."):
                raise ValueError("snapshot outside static root")
            return rel
        except Exception:
            return "storage/alarm/%s/%s/%s" % (code, day, fname)

    def _save_alarm_snapshot(self, frame, track, zone_cfg, event_type):
        """绘制检测框 + 区域多边形 + 标签后保存 JPEG，返回相对 static/ 的路径；失败返回 ''

        说明：报警频率本身已由业务规则的 detect_interval_sec / 冷却期节流，
        快照不再单独限流，保证每条报警都有快照依据。
        """
        if not _CV2_AVAILABLE or frame is None:
            if not _CV2_AVAILABLE:
                logger.warning("pipeline[%s] OpenCV 不可用，无法保存报警快照" % self.stream_code)
            return ""
        now = time.time()
        try:
            import numpy as np
            img = frame.copy()
            h, w = img.shape[:2]
            # 画区域多边形（半透明填充 + 描边）
            if zone_cfg:
                coords = self._scale_zone(zone_cfg.get("coords", []), w, h)
                if coords and len(coords) >= 3:
                    pts = np.array([(int(p[0]), int(p[1])) for p in coords], dtype=np.int32)
                    overlay = img.copy()
                    cv2.fillPoly(overlay, [pts], (22, 159, 133))
                    cv2.addWeighted(overlay, 0.18, img, 0.82, 0, img)
                    cv2.polylines(img, [pts], True, (22, 159, 133), 2)
            # 画检测框 + 标签（区域级报警如密度/离岗无目标框，跳过绘制；
            # 标签走 DrawUtils，支持中文类别名，cv2.putText 会把中文画成 ???）
            box = track.get("box") or [0, 0, 0, 0]
            x1, y1, x2, y2 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
            if x2 > x1 and y2 > y1:
                from app.utils.DrawUtils import draw_box_label
                cv2.rectangle(img, (x1, y1), (x2, y2), (220, 38, 38), 2)
                label = str(track.get("label") or "")
                score = track.get("score")
                txt = label + (" %.2f" % score if isinstance(score, (int, float)) else "")
                img = draw_box_label(img, txt, [x1, y1, x2, y2], color=(220, 38, 38), font_px=18)
            # 事件类型角标（中文）
            tag = "滞留" if event_type == "loiter" else "报警"
            from app.utils.DrawUtils import put_text
            img = put_text(img, tag, (w - 64, 6), color=(255, 255, 255), font_px=18,
                           bg=(220, 38, 38), padding=4)
            fname = "%s_%s_%d_%s.jpg" % (self.stream_id, event_type, int(now * 1000), uuid4().hex)
            fpath = os.path.join(self._alarm_snapshot_dir(), fname)
            ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if not ok:
                logger.warning("pipeline[%s] 快照 JPEG 编码失败: %s" % (self.stream_code, fname))
                return ""
            buf.tofile(fpath)
            return self._alarm_rel_path(fname)
        except Exception as e:
            logger.warning("pipeline[%s] 保存快照失败: %s" % (self.stream_code, str(e)))
            # 兜底：带框绘制失败时保存原始帧，仍保证报警有快照依据
            try:
                fname = "%s_%s_%d_%s_raw.jpg" % (self.stream_id, event_type, int(now * 1000), uuid4().hex)
                fpath = os.path.join(self._alarm_snapshot_dir(), fname)
                ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                if ok:
                    buf.tofile(fpath)
                    return self._alarm_rel_path(fname)
            except Exception as e2:
                logger.warning("pipeline[%s] 兑底原始帧快照也失败: %s" % (self.stream_code, str(e2)))
            return ""

    @staticmethod
    def _point_in_polygon(pt, poly):
        if not poly or len(poly) < 3:
            return False
        x, y = pt
        inside = False
        n = len(poly)
        j = n - 1
        for i in range(n):
            xi, yi = poly[i]
            xj, yj = poly[j]
            if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-9) + xi):
                inside = not inside
            j = i
        return inside

    def _compute_stream_health(self):
        now = time.time()
        if not self._running:
            return "stopped", 0.0
        src = self._frame_source.health_snapshot() if self._frame_source else {}
        src_health = src.get("stream_health") or "connecting"
        stalled_sec = src.get("stalled_sec") or 0.0
        if self._last_frame_ts > 0:
            stalled_sec = max(stalled_sec, now - self._last_frame_ts)
        if src_health in ("reconnecting", "disconnected", "connecting"):
            if stalled_sec >= 12 or (self._decoded_count == 0 and now - self._start_ts >= 15):
                return src_health if src_health != "connecting" else "reconnecting", stalled_sec
            return src_health, stalled_sec
        if stalled_sec >= 15 and self._analysis_fps < 0.05:
            return "stalled", stalled_sec
        if self._decoded_count == 0 and now - self._start_ts >= 20:
            return "stalled", stalled_sec
        return "ok", stalled_sec

    # ============ 运行状态 ============
    def status(self):
        health, stalled_sec = self._compute_stream_health()
        src = self._frame_source.health_snapshot() if self._frame_source else {}
        try:
            from app.analysis.remote_detector import frame_transport_stats
            transport_stats = frame_transport_stats(self.stream_id)
        except Exception:
            transport_stats = {}
        # A disconnected source is still an active pipeline: the decode thread
        # keeps retrying. Reporting running=False made the UI show "stopped"
        # and misled operators into manual restarts.
        effective_running = bool(self._running)
        models = self._model_health.copy()
        zones = self._zone_health.copy()
        now = time.time()
        plan = self._execution_plan
        for entry in plan.zones:
            if entry.requires_detection:
                key = str(entry.zone.get("id"))
                added_at = self._zone_added_at.get(key)
                zones.setdefault(key, {
                    "status": "pending",
                    "target_fps": 1 / entry.period,
                    "added_at": added_at,
                    "pending_sec": round(max(0.0, time.monotonic() - added_at), 1) if added_at else None,
                })
        for zone_id, record in zones.items():
            # Measure freshness in *scheduled slots*, not wall-clock seconds.
            # A 2 fps zone is sampled every 0.5s but status publishes once a
            # second, so a time threshold reports false ``stale`` on a healthy
            # pipeline. Three missed slots is a real stall.
            if record["status"] != "ok":
                continue
            # ``select`` is fed monotonic capture timestamps, so the schedule
            # comparison must use the same clock.
            monotonic_now = time.monotonic()
            try:
                zone_key = int(zone_id)
            except (TypeError, ValueError):
                zone_key = zone_id
            slots = plan.zone_slots_since(zone_key, monotonic_now)
            if slots is None:
                continue
            # The scheduler runs at 2 fps while status publishes once a second,
            # so a healthy zone legitimately reads 2-4 slots behind. Only a
            # sustained gap (3 seconds at 2 fps) means inference really stopped.
            if slots >= 6:
                zones[zone_id] = dict(record, status="stale")
        for entry in plan.zones:
            if not entry.motion_only:
                continue
            # A motion-only rule intentionally skips a still scene. Reporting
            # that silence as "stale" made a quiet yard look permanently
            # degraded and flipped the whole camera to unhealthy.
            key = str(entry.zone.get("id"))
            record = zones.get(key) or {}
            if record.get("status") in ("pending", "unobserved", "stale"):
                zones[key] = dict(record, status="idle",
                                  updated_at=record.get("updated_at"),
                                  target_fps=1 / entry.period)
        degraded = (any(record["status"] not in ("ok", "disabled") for record in models.values())
                    or any(record["status"] in ("unobserved", "stale") for record in zones.values()))
        shed_pause = max(0.0, self._shed_until - time.monotonic())
        if shed_pause > 0:
            inference_state = "throttled"
        elif degraded:
            inference_state = "degraded"
        elif any(record["status"] == "pending" for record in zones.values()):
            inference_state = "waiting"
        elif (any(record["status"] == "idle" for record in zones.values())
              and all(record["status"] in ("ok", "idle", "disabled") for record in models.values())):
            inference_state = "idle"
        elif any(record["status"] == "ok" for record in models.values()):
            inference_state = "ready"
        else:
            inference_state = "not_observed"
        return {
            "stream_id": self.stream_id,
            "running": effective_running,
            "stream_health": health,
            "inference_state": inference_state,
            "applied_config_revision": self._config_revision,
            "heartbeat_at": now,
            "last_frame_at": self._last_frame_ts or None,
            "stalled_sec": round(stalled_sec, 1),
            "reconnect_fail_count": src.get("reconnect_fail_count", 0),
            "total_reconnects": src.get("total_reconnects", 0),
            "algorithm_name": self._algorithm_name,
            "engine": self._detector.ENGINE_NAME if self._detector else "",
            "detectors": [{"algorithm_id": d.get("algorithm_id"),
                           "algorithm_name": d.get("algorithm_name"),
                           "engine": d["engine"].ENGINE_NAME if d.get("engine") else ""}
                          for d in self._detectors],
            "frame_index": self._frame_index,
            "decoded_count": self._decoded_count,
            "analyzed_count": self._analyzed_count,
            "dropped_count": self._dropped_count,
            "analysis_fps": round(self._analysis_fps, 1),
            "inference_models": models,
            "alarm_handoff": dict(self._alarm_counts),
            "frame_transport_stats": transport_stats,
            "inference_zones": zones,
            "workflows": self._workflows.status() if getattr(self, "_workflows", None) else {},
            "inference_degraded": degraded,
            "shed_count": self._shed_count,
            "shed_pause_sec": round(shed_pause, 1),
            "decode_fps": round(self._decode_fps, 1),
            "source_fps": src.get("source_fps"),
            "source_size": src.get("source_size"),
            "source_grabbed_count": src.get("source_grabbed_count", 0),
            "decoder": {key: src.get(key) for key in (
                "decoder_requested", "decoder_resolved", "decoder_active", "decoder_fallback",
                "decoder_error", "decoder_capabilities", "frame_transport", "source_size",
                "output_size", "output_frames", "decoder_pipe_bytes",
            )},
            "analyze_fps_target": self.analyze_fps,
            "active_zone_ids": sorted([
                int(z.get("id")) for z in (self.zone_polygons or [])
                if z.get("id") is not None
            ]),
        }

    def stop(self):
        self._running = False
        self._decode_running = False
        try:
            from app.analysis.remote_detector import close_frame_pools
            close_frame_pools(self.stream_id)
        except Exception:
            pass
