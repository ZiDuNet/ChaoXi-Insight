"""全局分析管理器（单例）

阶段2：每路摄像头在独立子进程中运行 CameraPipeline；YOLO 推理可选走
主进程 InferenceProcessPool（共享 GPU/模型内存）。事件经 Queue → EventBridge 写库。
"""
import json
import logging
import multiprocessing as mp
import os
import threading
import time
from uuid import uuid4

from app.analysis.pipeline import CameraPipeline
from app.analysis.motion import MotionDetector
from app.analysis.worker_pool import DetectorWorkerPool
from app.analysis.process_worker import pipeline_process_main, PipelineProcessHandle
from app.analysis.event_bridge import get_event_bridge
from app.analysis.runtime_guard import forget_child, register_child

logger = logging.getLogger("analysis.manager")


class _UnavailableAnalysisManager:
    """Placeholder returned when this process is explicitly web-only."""

    def __init__(self, reason):
        self.reason = reason

    def __getattr__(self, name):
        raise RuntimeError(self.reason)


def _snapshot_storage_paths():
    """主进程解析报警快照目录，注入子进程（子进程不可 import GlobalUtils）。"""
    import os
    from framework.settings import BASE_DIR
    from app.utils.GlobalUtils import g_config
    static_dir = os.path.join(str(BASE_DIR), "static")
    alarm_dir = getattr(g_config, "storageAlarmDir", "") or os.path.join(static_dir, "storage", "alarm")
    return alarm_dir, static_dir


def _algorithm_to_spec(a, revisions):
    labels = a.labels
    if isinstance(labels, str):
        try:
            labels = json.loads(labels)
        except Exception:
            labels = []
    revision = revisions.get(a.active_revision)
    digest = (revision.checksums.get("model") if revision and revision.algorithm_id == a.pk
              and revision.payload.get("model_file") == a.model_file else None)
    return {
        "id": a.id,
        "name": a.name,
        "revision": a.active_revision,
        "artifact_digest": digest,
        "inference_engine": a.inference_engine,
        "model_file": a.model_file,
        "labels": labels,
        "input_width": a.input_width,
        "input_height": a.input_height,
        "conf_threshold": a.conf_threshold,
        "iou_threshold": a.iou_threshold,
        "algorithm_type": a.algorithm_type,
        "task_type": getattr(a, "task_type", "detect"),
        "device": getattr(a, "device", "cpu"),
    }


def _biz_algo_to_zone_dict(ba):
    labels = ba.target_labels or '[]'
    try:
        labels_list = json.loads(labels) if isinstance(labels, str) else labels
    except Exception:
        labels_list = []
    llm_cfg = None
    if ba.llm_id and ba.llm:
        llm_cfg = {
            "id": ba.llm_id,
            "api_url": ba.llm.api_url,
            "api_key": ba.llm.api_key,
            "model_name": ba.llm.model_name,
            "timeout": ba.llm.timeout,
            "inference_tool": ba.llm.inference_tool or "OpenAI",
        }
    return {
        "id": ba.id,
        "name": ba.name or "",
        "flow_type": ba.flow_type,
        "rule_version": str(ba.last_update_time),
        "notification_mode": ba.notification_mode,
        "llm_version": str(ba.llm.last_update_time) if ba.llm_id and ba.llm else None,
        "small_model_id": ba.small_model_id,
        "detector_model_id": ba.detector_model_id,
        "target_labels": labels_list,
        "llm_id": ba.llm_id,
        "llm_prompt": ba.llm_prompt or "",
        "llm_validate": ba.llm_validate or "",
        "post_process": ba.post_process or "AREA",
        "ref_angle": float(getattr(ba, "ref_angle", 90.0) or 90.0),
        "angle_tolerance": float(getattr(ba, "angle_tolerance", 45.0) or 45.0),
        "forward_count_threshold": int(getattr(ba, "forward_count_threshold", 0) or 0),
        "reverse_count_threshold": int(getattr(ba, "reverse_count_threshold", 0) or 0),
        "count_mode": int(getattr(ba, "count_mode", 0) or 0),
        "count_direction": getattr(ba, "count_direction", "both") or "both",
        "count_period": getattr(ba, "count_period", "day") or "day",
        "count_shift_start": int(getattr(ba, "count_shift_start", 8) or 8),
        "cooldown_sec": int(getattr(ba, "cooldown_sec", 0) or 0),
        "dwell_threshold": int(getattr(ba, "dwell_threshold", 0) or 0),
        "density_threshold": int(getattr(ba, "density_threshold", 0) or 0),
        "absence_threshold": int(getattr(ba, "absence_threshold", 0) or 0),
        "min_displacement_ratio": float(getattr(ba, "min_displacement_ratio", 0.02) or 0.02),
        "llm": llm_cfg,
    }


class AnalysisManager(object):
    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        address = os.environ.get("CHAOXI_ANALYSIS_SOCKET")
        if address and not kwargs.get("local"):
            from app.analysis.runtime_ipc import RuntimeClient
            return RuntimeClient(address)
        if (not kwargs.get("local")
                and (os.environ.get("CHAOXI_ANALYSIS_DISABLED") == "1"
                     or (os.environ.get("CHAOXI_WEB_ONLY") == "1"
                         and not os.environ.get("CHAOXI_ANALYSIS_RUNTIME") == "1"))):
            return _UnavailableAnalysisManager(
                "分析运行服务未配置：请启动独立分析进程并设置 CHAOXI_ANALYSIS_SOCKET")
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = super(AnalysisManager, cls).__new__(cls)
                    cls._instance._initialized = False
                    cls._instance._allow_local_owner = bool(kwargs.get("local"))
        return cls._instance

    def __init__(self, local=False):
        with self._instance_lock:
            if not self._initialized:
                self._initialize()
                self._initialized = True

    def _initialize(self):
        self._pipelines = {}      # stream_id -> handle dict
        self._lock = threading.RLock()
        # Cameras currently inside start(); preparation happens outside the
        # manager lock, so this set prevents duplicate spawns without blocking
        # status queries for every other camera.
        self._starting = set()
        self._worker_pool = DetectorWorkerPool()
        self._mp_ctx = mp.get_context("spawn")
        self._status_manager = None
        self._status_dict = None
        self._disabled_algos = set()  # 禁用实例化的业务算法 ID 集合（内存，重启丢失）
        self._disabled_algos_shared = None
        self._dispatcher = None
        self._configure_from_settings()

    def _ensure_process_state(self):
        if self._status_manager is None:
            with self._lock:
                if self._status_manager is None:
                    self._status_manager = self._mp_ctx.Manager()
                    self._status_dict = self._status_manager.dict()
                    self._disabled_algos_shared = self._status_manager.dict(
                        {str(key): 1 for key in self._disabled_algos})

    def _use_multiprocess(self):
        try:
            from app.utils.GlobalUtils import g_config
            mode = int(getattr(g_config, "analysisProcessMode", 1))
            return mode >= 1
        except Exception:
            return True

    def _use_shared_inference(self):
        try:
            from app.utils.GlobalUtils import g_config
            return bool(getattr(g_config, "analysisSharedInference", True))
        except Exception:
            return True

    def _inference_workers_config(self):
        try:
            from app.utils.GlobalUtils import g_config
            return max(1, min(32, int(getattr(g_config, "analysisInferenceWorkers", 2))))
        except Exception:
            return 2

    def _start_shared_dispatcher(self):
        if not self._use_shared_inference() or not self._use_multiprocess():
            return
        try:
            from app.analysis.inference_pool import SharedInferenceDispatcher, reap_stale_workers
            from app.utils.GlobalUtils import g_config
            if self._dispatcher is None:
                reaped = reap_stale_workers()
                if reaped:
                    logger.warning("回收 %d 个残留推理 worker（旧运行代）", reaped)
                self._ensure_process_state()
                self._dispatcher = SharedInferenceDispatcher(
                    num_workers=self._inference_workers_config(),
                    ctx=self._mp_ctx,
                    disabled_algos=self._disabled_algos_shared,
                    intra_op_threads=g_config.analysisOrtIntraOpThreads,
                    mode=g_config.analysisSchedulerMode,
                    queue_size=g_config.analysisQueueSize,
                    per_stream=g_config.analysisPerStreamPending,
                    cache_size=g_config.analysisWorkerModelCache,
                    idle_unload_sec=g_config.analysisIdleUnloadSec,
                    replica_wait_sec=g_config.analysisReplicaWaitSec,
                    min_free_vram_mb=g_config.analysisMinFreeVramMb,
                    batch_size=g_config.analysisBatchSize,
                    spawn_cooldown_sec=g_config.analysisSpawnCooldownSec,
                    per_worker_vram_mb=g_config.analysisPerWorkerVramMb,
                    max_copies=g_config.analysisModelReplicas,
                    min_workers=g_config.analysisMinWorkers,
                    auto_scale=g_config.analysisAutoScale,
                    vram_percent=g_config.analysisMaxVramPercent,
                    cpu_percent=g_config.analysisMaxCpuPercent,
                    memory_percent=g_config.analysisMaxMemoryPercent,
                    scale_down_idle_sec=g_config.analysisScaleDownIdleSec,
                    model_idle_unload_sec=g_config.analysisModelIdleUnloadSec,
                )
            else:
                self._dispatcher.start()
        except Exception as e:
            logger.exception("启动共享推理调度器失败: %s", e)
            self._dispatcher = None

    def _stop_shared_dispatcher(self):
        try:
            if self._dispatcher is not None:
                self._dispatcher.stop()
        except Exception as e:
            logger.warning("停止共享推理调度器失败: %s", e)

    def inference_status(self):
        if self._dispatcher is not None:
            return self._dispatcher.status()
        from app.utils.GlobalUtils import g_config
        return {
            "workers": self._inference_workers_config() if self._use_shared_inference() and self._use_multiprocess() else 0,
            "workers_alive": 0,
            "streams": 0,
            "request_backlog": 0,
            "response_backlog": 0,
            "routed": 0,
            "dropped": 0,
            "last_response_age": None,
            "inference_degraded": False,
            "idle_unloaded": False,
            "idle_unload_sec": getattr(g_config, "analysisIdleUnloadSec", 120),
            "idle_age_sec": 0,
            "worker_memory": [],
            "worker_memory_total_mb": 0,
            "shed": 0,
            "vram_free_mb": None,
            "vram_min_free_mb": getattr(g_config, "analysisMinFreeVramMb", 512),
            "vram_blocked": 0,
            "batch_size": getattr(g_config, "analysisBatchSize", 4),
            "workers_effective": self._inference_workers_config(),
            "workers_min": getattr(g_config, "analysisMinWorkers", 1),
            "auto_scale": bool(getattr(g_config, "analysisAutoScale", True)),
            "resource_budget": {},
            "measured_worker_vram_mb": None,
            "measured_worker_rss_mb": None,
            "scheduler": {},
        }

    def preview_infer(self, jpeg_b64, spec, timeout=8.0):
        """Run one preview detection on the shared pool (called over IPC).

        The web process cannot touch the dispatcher directly when analysis
        runs in a separate process, so this method is exposed through the
        local runtime socket.  A JPEG (base64) is used instead of a raw frame:
        at <=25 fps it is a few hundred KB/s on a Unix socket, and the worker
        already knows how to decode JPEG without a second copy in the client.
        """
        import base64

        if spec.get("workflow_local"):
            detector = self._worker_pool.get_detector(spec)
            if detector is None or not detector.ready():
                return {"ok": False, "status": "model_unavailable", "detections": []}
            try:
                jpeg = base64.b64decode(str(jpeg_b64 or ""), validate=True)
                import cv2
                import numpy as np
                pixels = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                runner = getattr(detector, "infer_frame", None) or detector.detect
                detections = runner(pixels) if pixels is not None else []
                return {"ok": pixels is not None, "status": "ok" if pixels is not None else "invalid_frame",
                        "detections": detections}
            except Exception:
                return {"ok": False, "status": "inference_error", "detections": []}
        if self._dispatcher is None:
            return {"ok": False, "status": "shared_pool_unavailable", "detections": []}
        if not isinstance(spec, dict) or not spec.get("id"):
            return {"ok": False, "status": "invalid_spec", "detections": []}
        try:
            jpeg = base64.b64decode(str(jpeg_b64 or ""), validate=False)
        except Exception:
            return {"ok": False, "status": "invalid_frame", "detections": []}
        try:
            return self._dispatcher.preview_detect(
                jpeg, spec, timeout=max(0.5, float(timeout or 8.0)))
        except Exception as exc:
            logger.warning("预览共享推理失败: %s", exc)
            return {"ok": False, "status": "inference_error", "detections": []}

    def runtime_config(self):
        from app.utils.GlobalUtils import g_config

        alarms = None
        if g_config.analysisDurableAlarms:
            from app.services.alarm_consumer import get_alarm_consumer
            try:
                alarms = get_alarm_consumer().spool.status()
            except Exception:
                alarms = {"unavailable": True}
        from app.analysis import watchdog
        return {"shared": self._use_shared_inference(), "multiprocess": self._use_multiprocess(),
                "local_instances": self._worker_pool.instance_info(), "alarm_spool": alarms,
                "watchdog": watchdog.status()}

    def node_status(self):
        import platform
        from app.analysis.runtime_ipc import PROTOCOL

        try:
            import onnxruntime
            providers = onnxruntime.get_available_providers()
        except ImportError:
            providers = []
        return {"protocol": PROTOCOL, "node_id": os.environ.get("CHAOXI_NODE_ID") or platform.node(),
                "arch": platform.machine(), "platform": platform.system(), "ort_available_providers": providers,
                "streams": self.list_running(), "inference": self.inference_status(), "config": self.runtime_config()}

    def shutdown(self):
        # A web proxy must never stop pipelines owned by the analysis process.
        # Proxies are normally RuntimeClient instances; this guard also covers
        # code paths that explicitly use a local manager.
        if (os.environ.get("CHAOXI_ANALYSIS_SOCKET")
                and getattr(self, "_allow_local_owner", False) is not True):
            return
        from app.analysis import watchdog
        watchdog.stop()
        # Process shutdown is not an operator intent change: the next runtime
        # start must resume the same set of cameras.
        for stream_id in self.list_running():
            self.stop(stream_id, keep_desired=True)
        self._stop_shared_dispatcher()
        if self._status_manager is not None:
            self._status_manager.shutdown()
            self._status_manager = None

    def set_inference_config(self, shared=None, workers=None, batch_size=None):
        """热更新推理配置（不持久化）。
        - shared: 切换共享推理开关；切换后需重启所有运行中的 pipeline
        - workers: 调整共享推理 worker 数；原地轮换 worker，不替换 pipeline 持有的队列
        返回 (ok, msg)
        """
        from app.utils.GlobalUtils import g_config
        old_shared = self._use_shared_inference()
        old_workers = int(getattr(g_config, "analysisInferenceWorkers", 2))
        shared_changed = False
        workers_changed = False
        old_batch_size = int(getattr(g_config, "analysisBatchSize", 4))
        batch_changed = False
        if shared is not None:
            try:
                new_shared = bool(int(shared))
            except Exception:
                new_shared = old_shared
            if new_shared != old_shared:
                g_config.analysisSharedInference = new_shared
                shared_changed = True
        if workers is not None:
            try:
                new_workers = max(1, min(32, int(workers)))
            except Exception:
                new_workers = old_workers
            if new_workers != old_workers:
                g_config.analysisInferenceWorkers = new_workers
                workers_changed = True
        if batch_size is not None:
            try:
                new_batch_size = max(1, min(32, int(batch_size)))
            except Exception:
                new_batch_size = old_batch_size
            if new_batch_size != old_batch_size:
                g_config.analysisBatchSize = new_batch_size
                batch_changed = True
        # Worker 数变化只轮换子进程，顶层请求/响应队列必须保持不变；
        # 已运行的 pipeline 在启动时持有这些队列，替换会让分析链路静默断开。
        if shared_changed and not self._use_shared_inference():
            self._stop_shared_dispatcher()
        elif self._use_shared_inference() and self._use_multiprocess() and (workers_changed or shared_changed):
            try:
                if self._dispatcher is None and self.list_running():
                    self._start_shared_dispatcher()
                elif self._dispatcher is not None:
                    self._dispatcher.restart(num_workers=self._inference_workers_config())
            except Exception as e:
                logger.warning("重启共享推理调度器失败: %s" % str(e))
        if batch_changed and self._dispatcher is not None:
            self._dispatcher.set_batch_size(g_config.analysisBatchSize)
        # shared 切换后重启所有运行中的 pipeline，让新模式生效
        if shared_changed:
            with self._lock:
                sids = list(self._pipelines.keys())
            for sid in sids:
                try:
                    from app.models import StreamModel as _SM
                    s = _SM.objects.get(id=sid)
                    self.stop(sid, keep_desired=True)
                    self.start(s)
                except Exception as e:
                    logger.warning("shared 切换重启 pipeline sid=%s 失败: %s" % (sid, str(e)))
        if not shared_changed and not workers_changed and not batch_changed:
            return True, "配置未变化"
        return True, "配置已热生效"

    def set_algo_instance_enabled(self, algo_id, enabled):
        """设置业务算法的实例化开关（内存，重启丢失）。立即生效，无需重启 pipeline。"""
        try:
            aid = int(algo_id)
        except Exception:
            return False, "invalid algorithm_id"
        with self._lock:
            if enabled:
                self._disabled_algos.discard(aid)
            else:
                self._disabled_algos.add(aid)
        if self._disabled_algos_shared is None:
            return True, "ok"
        try:
            if enabled:
                self._disabled_algos_shared.pop(str(aid), None)
            else:
                self._disabled_algos_shared[str(aid)] = 1
        except Exception:
            pass
        return True, "ok"

    def is_algo_instance_enabled(self, algo_id):
        try:
            aid = int(algo_id)
        except Exception:
            return True
        return aid not in self._disabled_algos

    def get_disabled_algos(self):
        with self._lock:
            return set(self._disabled_algos)

    def restart_algo_instance(self, algo_id):
        """重启使用指定算法的所有 pipeline（重新加载引擎）。
        algo_id 是小模型 AlgorithmModel.id。
        """
        try:
            aid = int(algo_id)
        except Exception:
            return False, "invalid algorithm_id"
        with self._lock:
            sids = []
            for sid, item in list(self._pipelines.items()):
                algo_ids = item.get("algorithm_ids") or []
                if aid in algo_ids:
                    sids.append(sid)
        if not sids:
            return True, "没有运行中的 pipeline 使用该算法"
        restarted = 0
        for sid in sids:
            try:
                from app.models import StreamModel as _SM
                s = _SM.objects.get(id=sid)
                self.stop(sid, keep_desired=True)
                ok, _ = self.start(s)
                restarted += int(ok)
            except Exception as e:
                logger.warning("restart_algo_instance sid=%s 失败: %s" % (sid, str(e)))
        return restarted == len(sids), "已重启 %d/%d 路 pipeline" % (restarted, len(sids))

    def restart_inference_pool(self):
        """重启共享推理 worker（清除所有 worker 子进程内的引擎缓存）。"""
        try:
            if not self._use_shared_inference():
                return True, "当前为每路本地推理，无需重启共享推理池"
            if self._dispatcher is None:
                self._start_shared_dispatcher()
                if self._dispatcher is None:
                    return False, "共享推理池启动失败"
            else:
                self._dispatcher.restart(num_workers=self._inference_workers_config())
            return True, "推理 worker 已重启，引擎缓存已清除；分析链路保持连接"
        except Exception as e:
            return False, str(e)

    def _configure_from_settings(self):
        try:
            from app.models import AlgorithmModel
            default = AlgorithmModel.objects.filter(is_default=1, state=1).first()
            if default:
                self._default_algorithm = default
                self._target_fps = 5
                return
        except Exception as e:
            logger.warning("AnalysisManager 读取默认 AlgorithmModel 失败: %s" % str(e))
        try:
            from app.utils.GlobalUtils import g_config
            self._target_fps = int(getattr(g_config, "analysisTargetFps", 5))
        except Exception:
            self._target_fps = 5
        self._default_algorithm = None

    @staticmethod
    def build_rtsp_url(stream):
        try:
            from app.utils.GlobalUtils import g_config
            ip = g_config.internalHost
            port = getattr(g_config, "mediaRtspPort", 10554)
            app = getattr(stream, "app", "live") or "live"
            name = getattr(stream, "name", getattr(stream, "code", "stream")) or "stream"
            return "rtsp://%s:%s/%s/%s" % (ip, int(port), app, name)
        except Exception as e:
            logger.warning("build_rtsp_url 失败: %s" % str(e))
            return ""

    @staticmethod
    def _source_options(stream):
        from app.utils.GlobalUtils import g_config

        return {"mode": stream.analysis_decoder, "max_side": stream.analysis_max_side,
                "ffmpeg": g_config.ffmpeg, "vaapi_device": g_config.analysisVaapiDevice}

    @staticmethod
    def _zone_analyze_fps(interval_sec, detect_frames):
        interval = max(0.1, float(interval_sec or 1))
        frames = max(1, int(detect_frames or 1))
        return float(frames) / interval

    @staticmethod
    def _compute_analyze_fps(stream_id, fallback=None):
        """取该摄像头所有启用布控中最高的算法分析频率（帧/秒）"""
        try:
            from app.models import ZoneModel
            qs = ZoneModel.objects.filter(stream_id=stream_id, state=1)
            max_fps = 0.0
            for z in qs:
                max_fps = max(max_fps, AnalysisManager._zone_analyze_fps(
                    getattr(z, "detect_interval_sec", 1),
                    getattr(z, "detect_frames", 1),
                ))
            if max_fps > 0:
                return max_fps
        except Exception as e:
            logger.warning("_compute_analyze_fps err stream=%s: %s" % (stream_id, str(e)))
        if fallback is not None and fallback > 0:
            return float(fallback)
        return 1.0

    @staticmethod
    def _load_zones(stream_id):
        try:
            from app.models import ZoneModel
            qs = ZoneModel.objects.filter(stream_id=stream_id, state=1).prefetch_related(
                'algorithms', 'algorithms__small_model', 'algorithms__detector_model', 'algorithms__llm')
            zones = []
            for z in qs:
                try:
                    coords = json.loads(z.coordinates)
                except Exception:
                    coords = []
                # LINE_CROSS 警戒线端点（归一化坐标 JSON）
                line_a = None
                line_b = None
                try:
                    la = getattr(z, "line_a", "") or ""
                    if la:
                        line_a = json.loads(la)
                    lb = getattr(z, "line_b", "") or ""
                    if lb:
                        line_b = json.loads(lb)
                except Exception:
                    line_a = line_b = None
                biz_list = []
                biz_ids = []
                small_ids = set()
                for ba in z.algorithms.all():
                    if ba.state != 1:
                        continue
                    biz_ids.append(ba.id)
                    biz_list.append(_biz_algo_to_zone_dict(ba))
                    if int(ba.flow_type or 0) == 4:
                        if ba.detector_model_id:
                            small_ids.add(ba.detector_model_id)
                    elif ba.small_model_id:
                        small_ids.add(ba.small_model_id)
                interval = max(0.1, float(getattr(z, "detect_interval_sec", 1) or 1))
                frames = max(1, int(getattr(z, "detect_frames", 1) or 1))
                zones.append({
                    "id": z.id,
                    "name": z.name,
                    "coords": coords,
                    "is_required": z.is_required,
                    "loiter_threshold": z.loiter_threshold,
                    "detect_interval_sec": interval,
                    "detect_frames": frames,
                    "line_a": line_a,
                    "line_b": line_b,
                    "density_threshold": int(getattr(z, "density_threshold", 0) or 0),
                    "absence_threshold": int(getattr(z, "absence_threshold", 0) or 0),
                    "algorithm_ids": biz_ids,
                    "biz_algorithms": biz_list,
                    "small_model_ids": sorted(small_ids),
                })
            return zones
        except Exception as e:
            logger.warning("加载 Zone 失败 stream=%s: %s" % (stream_id, str(e)))
            return []

    def _resolve_algorithms_for_stream(self, stream, *, fallback=True):
        try:
            from app.models import ZoneModel, AlgorithmModel
            algos = []
            seen = set()
            for z in ZoneModel.objects.filter(stream_id=stream.id, state=1).prefetch_related(
                    'algorithms__small_model', 'algorithms__detector_model'):
                for ba in z.algorithms.all():
                    if ba.state != 1:
                        continue
                    if int(ba.flow_type or 0) == 4:
                        det = ba.detector_model
                        if det and det.state == 1 and det.id not in seen:
                            seen.add(det.id)
                            algos.append(det)
                        continue
                    sm = ba.small_model
                    if sm and sm.state == 1 and sm.id not in seen:
                        seen.add(sm.id)
                        algos.append(sm)
            sa = getattr(stream, "algorithm", None)
            if sa is not None and sa.state == 1 and sa.id not in seen:
                seen.add(sa.id)
                algos.append(sa)
            if not algos and fallback:
                d = AlgorithmModel.objects.filter(is_default=1, state=1).first()
                if d:
                    algos.append(d)
            return algos
        except Exception as e:
            logger.warning("_resolve_algorithms_for_stream err: %s" % str(e))
            return []

    def _fallback_engine_from_config(self):
        try:
            from app.utils.GlobalUtils import g_config
            model_path = getattr(g_config, "analysisDetectorModel", "") or ""
            if not model_path:
                return None
            labels = getattr(g_config, "analysisDetectorLabels", [])
            if isinstance(labels, str):
                labels = [x.strip() for x in labels.split(",") if x.strip()]
            conf = float(getattr(g_config, "analysisConfThreshold", 0.4))
            from app.analysis.engines.onnx_engine import OnnxEngine
            eng = OnnxEngine(model_path=model_path, labels=labels, conf_threshold=conf)
            if eng.load():
                return eng
        except Exception as e:
            logger.warning("config fallback engine err: %s" % str(e))
        return None

    def _start_process(self, stream, url, zones, algos, detectors_legacy=None, workflows=None):
        from app.utils.GlobalUtils import g_config
        from app.workflows.resources import root as workflow_root

        self._ensure_process_state()
        revision = uuid4().hex
        sid = stream.id
        self._status_dict.pop(str(sid), None)
        spool = None
        if g_config.analysisDurableAlarms:
            from app.services.alarm_consumer import get_alarm_consumer
            spool = get_alarm_consumer().spool.path
        # 报警可以走持久化 spool，但计数/审计事件仍需要事件队列；
        # 以前 spool 模式下 event_queue 为 None，导致非报警事件全部丢弃。
        event_queue = self._mp_ctx.Queue(maxsize=1024)
        cmd_queue = self._mp_ctx.Queue(maxsize=16)
        bridge = get_event_bridge()
        bridge.register_queue(event_queue)

        use_shared = self._use_shared_inference()
        if use_shared and self._dispatcher is None:
            self._start_shared_dispatcher()
        if use_shared and self._dispatcher is None:
            if bridge is not None:
                bridge.unregister_queue(event_queue)
            return False, "shared inference dispatcher unavailable"

        stream_resp_q = self._mp_ctx.Queue(maxsize=128) if use_shared else None
        if use_shared:
            self._dispatcher.register_stream(sid, stream_resp_q)

        from app.models import ModelRevision

        revisions = ModelRevision.objects.in_bulk([algo.active_revision for algo in algos if algo.active_revision])
        algo_specs = [_algorithm_to_spec(algo, revisions) for algo in algos]
        analyze_fps = self._compute_analyze_fps(sid, fallback=self._target_fps)
        if workflows:
            analyze_fps = max(analyze_fps, max(binding["fps"] for binding in workflows))
        storage_alarm_dir, static_dir = _snapshot_storage_paths()
        config = {
            "stream_id": sid,
            "stream_code": getattr(stream, "code", str(sid)),
            "rtsp_url": url,
            "target_fps": self._target_fps,
            "analyze_fps": analyze_fps,
            "zones": zones,
            "config_revision": revision,
            "algorithms": algo_specs,
            "use_shared_inference": use_shared,
            "inference_deadline_sec": g_config.analysisInferenceDeadlineSec,
            "frame_transport": g_config.analysisFrameTransport,
            "source_options": self._source_options(stream),
            "stream_model_results": bool(use_shared and self._dispatcher.mode == "model_fair"),
            "workflow_spool": str(workflow_root() / "inbound.sqlite3"),
            "workflows": workflows or [],
            "storage_alarm_dir": storage_alarm_dir,
            "static_dir": static_dir,
            # Children compare this against getppid() so a replaced runtime
            # cannot leave orphan pipelines consuming CPU/GPU forever.
            "owner_pid": os.getpid(),
        }
        config["alarm_spool"] = spool
        proc = self._mp_ctx.Process(
            target=pipeline_process_main,
            args=(config, event_queue, cmd_queue, self._status_dict,
                  self._dispatcher.req_queue if use_shared else None,
                  stream_resp_q),
            name="pipeline-%s" % sid,
            daemon=True,
        )
        try:
            proc.start()
            register_child(proc.pid, "pipeline")
        except Exception:
            if use_shared:
                self._dispatcher.unregister_stream(sid)
            if bridge is not None:
                bridge.unregister_queue(event_queue)
            for channel in (event_queue, cmd_queue, stream_resp_q):
                if channel is not None:
                    channel.close()
            raise
        handle = PipelineProcessHandle(
            sid, proc, event_queue, cmd_queue, self._status_dict, resp_queue=stream_resp_q)
        with self._lock:
            self._pipelines[sid] = {
                "handle": handle,
                "process": proc,
                "event_queue": event_queue,
                "resp_queue": stream_resp_q,
                "mode": "process",
                "running": True,
                "pipeline": None,
                "thread": None,
                "algorithm_ids": sorted([a.id for a in algos]),
                "workflow_runtime": bool(workflows),
                "desired_config_revision": revision,
            }
        return True, "started (process)"

    def _start_thread(self, stream, url, zones, algos, workflows=None):
        from app.utils.GlobalUtils import g_config
        from app.models import ModelRevision
        from app.workflows.live import CameraInfer, CameraWorkflows
        from app.workflows.resources import root as workflow_root

        sid = stream.id
        revision = uuid4().hex
        detectors = []
        algo_names = []
        revisions = ModelRevision.objects.in_bulk([algo.active_revision for algo in algos if algo.active_revision])
        specs = {algo.id: _algorithm_to_spec(algo, revisions) for algo in algos}
        for model_id, spec in specs.items():
            eng = self._worker_pool.get_detector(spec)
            if eng:
                detectors.append({"algorithm_id": model_id, "algorithm_name": spec.get("name", str(model_id)), "engine": eng,
                                  "revision": spec.get("revision"), "spec": spec})
                algo_names.append(spec.get("name", str(model_id)))
        if not algos and not workflows:
            eng = self._fallback_engine_from_config()
            if eng:
                detectors.append({"algorithm_id": 0, "algorithm_name": "config-fallback", "engine": eng})
                algo_names.append("config-fallback")

        motion = MotionDetector()
        analyze_fps = self._compute_analyze_fps(sid, fallback=self._target_fps)
        if workflows:
            analyze_fps = max(analyze_fps, max(binding["fps"] for binding in workflows))
        storage_alarm_dir, static_dir = _snapshot_storage_paths()
        alarm_sink = None
        alarm_writer = None
        if g_config.analysisDurableAlarms:
            from app.analysis.alarm_spool import AsyncAlarmSink
            from app.services.alarm_consumer import get_alarm_consumer
            alarm_writer = AsyncAlarmSink(get_alarm_consumer().spool.submit, capacity=32)
            alarm_sink = alarm_writer.submit
        from app.workflows.live import CameraInfer, CameraWorkflows
        from app.workflows.resources import root as workflow_root

        pipeline = CameraPipeline(
            stream_id=sid,
            stream_code=getattr(stream, "code", str(sid)),
            rtsp_url=url,
            detectors=detectors,
            motion=motion,
            target_fps=self._target_fps,
            analyze_fps=analyze_fps,
            on_event=self._on_event,
            on_track_snapshot=self._on_track_snapshot,
            zone_polygons=zones,
            storage_alarm_dir=storage_alarm_dir,
            static_dir=static_dir,
            alarm_sink=alarm_sink,
            source_options=self._source_options(stream),
            config_revision=revision,
            workflows=(CameraWorkflows(sid, workflow_root() / "inbound.sqlite3", CameraInfer(local_pool=self._worker_pool),
                                       workflows) if workflows else None),
        )
        pipeline._algorithm_name = ", ".join(algo_names) if algo_names else "motion-only"
        t = threading.Thread(target=pipeline.run, name="pipeline-%s" % sid, daemon=True)
        with self._lock:
            self._pipelines[sid] = {
                "pipeline": pipeline,
                "thread": t,
                "running": True,
                "mode": "thread",
                "algorithm_ids": sorted([a.id for a in algos]),
                "workflow_runtime": bool(workflows),
                "desired_config_revision": revision,
                "alarm_writer": alarm_writer,
            }
        t.start()
        return True, "started (thread)"

    def start(self, stream):
        sid = stream.id
        with self._lock:
            item = self._pipelines.get(sid)
            if item and self._is_pipeline_alive(item):
                return True, "already running"
            if sid in self._starting:
                return True, "starting"
            # Reserving here keeps concurrent callers from spawning twice while
            # every other camera stays responsive to status queries.
            self._starting.add(sid)
        try:
            # Zone/algorithm/DB work is the slow part; it must not hold the
            # manager lock or 50 simultaneous recoveries would stall the UI.
            url = stream.analysis_stream_url or self.build_rtsp_url(stream)
            if not url:
                return False, "no rtsp url"
            from app.workflows.service import load_bindings

            workflows = load_bindings(sid)
            if workflows:
                self._workflow_fps = getattr(self, "_workflow_fps", {})
                self._workflow_fps[sid] = max(binding["fps"] for binding in workflows)
            algos = (self._resolve_algorithms_for_stream(stream, fallback=False) if workflows
                     else self._resolve_algorithms_for_stream(stream))
            zones = self._load_zones(sid)
            with self._lock:
                item = self._pipelines.get(sid)
                if item and self._is_pipeline_alive(item):
                    return True, "already running"
                if item:
                    self._purge_pipeline(sid)
            # ``Process.start()`` forks+spawns and the thread variant imports
            # engines; both are expensive. The reservation set already prevents
            # duplicate starts, so they run outside the manager lock.
            if self._use_multiprocess():
                ok, msg = (self._start_process(stream, url, zones, algos, workflows=workflows) if workflows
                           else self._start_process(stream, url, zones, algos))
            else:
                ok, msg = (self._start_thread(stream, url, zones, algos, workflows=workflows) if workflows
                           else self._start_thread(stream, url, zones, algos))
        except Exception as exc:
            logger.exception("启动分析失败 stream=%s", sid)
            return False, str(exc)
        finally:
            with self._lock:
                self._starting.discard(sid)
        if ok:
            time.sleep(0.35)
            if not self.is_running(sid):
                self._purge_pipeline(sid)
                return False, "analysis subprocess exited (check OpenCV / RTSP / log)"
        return ok, msg

    def is_starting(self, stream_id):
        with self._lock:
            return stream_id in self._starting

    def stop(self, stream_id, keep_desired=False):
        """Stop a pipeline. ``keep_desired`` is for internal restarts.

        Only an explicit operator stop clears ``analysis_enabled``; otherwise a
        model switch or zone reload would permanently disable auto-recovery.
        """
        if not keep_desired:
            try:
                from app.models import StreamModel
                StreamModel.objects.filter(pk=stream_id).update(analysis_enabled=0)
            except Exception:
                pass
        with self._lock:
            item = self._pipelines.get(stream_id)
            if not item:
                # A failed start or a reloaded manager can leave the stream
                # registered in the inference dispatcher without a pipeline
                # handle.  Always unregister so idle memory reclamation works.
                self._unregister_stream_inference(stream_id)
                return False, "not running"
            if item.get("mode") == "process":
                handle = item.get("handle")
                if handle:
                    handle.stop()
                eq = item.get("event_queue")
                if eq:
                    get_event_bridge().unregister_queue(eq)
                self._unregister_stream_inference(stream_id)
                self._close_process_channels(item)
            else:
                item["pipeline"].stop()
                item["thread"].join(timeout=3)
                writer = item.get("alarm_writer")
                if writer is not None:
                    writer.close()
                self._unregister_stream_inference(stream_id)
            item["running"] = False
            self._pipelines.pop(stream_id, None)
            return True, "stopped"

    def is_running(self, stream_id):
        with self._lock:
            item = self._pipelines.get(stream_id)
            return self._is_pipeline_alive(item)

    def _is_pipeline_alive(self, item):
        if not item or not item.get("running"):
            return False
        if item.get("mode") == "process":
            proc = item.get("process")
            return proc is not None and proc.is_alive()
        th = item.get("thread")
        if th is not None and not th.is_alive():
            return False
        pipe = item.get("pipeline")
        if pipe is not None and not getattr(pipe, "_running", False):
            return False
        return True

    def _purge_pipeline(self, stream_id):
        item = self._pipelines.pop(stream_id, None)
        if not item:
            return
        self._unregister_stream_inference(stream_id)
        try:
            if item.get("mode") == "process":
                eq = item.get("event_queue")
                if eq:
                    get_event_bridge().unregister_queue(eq)
                handle = item.get("handle")
                if handle:
                    try:
                        handle.stop(timeout=1)
                    except Exception:
                        pass
                self._close_process_channels(item)
            else:
                pipe = item.get("pipeline")
                if pipe:
                    try:
                        pipe.stop()
                    except Exception:
                        pass
                writer = item.get("alarm_writer")
                if writer is not None:
                    writer.close()
        except Exception:
            pass

    def _unregister_stream_inference(self, stream_id):
        try:
            if self._dispatcher is not None:
                self._dispatcher.unregister_stream(stream_id)
        except Exception:
            pass

    @staticmethod
    def _close_process_channels(item):
        handle = item.get("handle")
        if handle is None:
            return
        for channel in (handle.event_queue, handle.cmd_queue, handle.resp_queue):
            if channel is not None:
                channel.cancel_join_thread()
                channel.close()

    def list_running(self):
        with self._lock:
            alive = []
            for sid, item in list(self._pipelines.items()):
                if self._is_pipeline_alive(item):
                    alive.append(sid)
                else:
                    self._purge_pipeline(sid)
            return alive

    def pipeline_statuses(self):
        from app.models import StreamModel

        stream_ids = self.list_running()
        names = {sid: nickname or name or ("#%s" % sid) for sid, nickname, name in
                 StreamModel.objects.filter(pk__in=stream_ids).values_list("id", "nickname", "name")}
        return [info for sid in stream_ids if (info := self.get_pipeline_info(sid, names=names))]

    def _enrich_pipeline_status(self, stream_id, info, names=None):
        """补充流健康状态与摄像头名称（不自动启停分析）。"""
        if not info:
            return info
        desired = self._pipelines.get(stream_id, {}).get("desired_config_revision")
        info["desired_config_revision"] = desired
        info["config_applied"] = bool(desired and desired == info.get("applied_config_revision"))
        if info.get("heartbeat_at"):
            info["heartbeat_age_sec"] = max(0, round(time.time() - info["heartbeat_at"], 1))
            # 心跳间隔必须跟随该路的分析帧率：1 fps 的布控在两次心跳之间天然
            # 会静默 ~1s，固定 5s 阈值在低帧率下会误报“心跳陈旧”。
            fps_hint = float(info.get("analysis_fps") or 0)
            stale_after = 5.0 if fps_hint <= 0 else max(5.0, 3.0 / fps_hint)
            if info["heartbeat_age_sec"] > stale_after:
                info["inference_degraded"] = True
                info["inference_state"] = "heartbeat_stale"
        if names is not None:
            info["stream_name"] = names.get(stream_id, "#%s" % stream_id)
        else:
            from app.models import StreamModel
            stream = StreamModel.objects.filter(id=stream_id).only("nickname", "name").first()
            if stream:
                info["stream_name"] = stream.nickname or stream.name or ("#%s" % stream_id)
        health = info.get("stream_health") or "ok"
        stalled = float(info.get("stalled_sec") or 0)
        fps = float(info.get("analysis_fps") or 0)
        if health == "ok" and fps <= 0 and stalled >= 20:
            info["stream_health"] = "stalled"
            health = "stalled"
        # A low-rate or motion-gated camera can legitimately analyse zero
        # frames in the one-second FPS window.  That is not a dead pipeline;
        # stream_health/stalled/heartbeat already cover real stalls.
        configured_fps = float(info.get("analyze_fps_target") or 0)
        info["healthy"] = (health == "ok" and (fps > 0.05 or configured_fps > 0)
                           and info["config_applied"]
                           and not info.get("inference_degraded", False))
        if "active_zone_ids" not in info and self.is_running(stream_id):
            try:
                zones = self._load_zones(stream_id)
                info["active_zone_ids"] = sorted([int(z["id"]) for z in zones if z.get("id") is not None])
            except Exception:
                info["active_zone_ids"] = []
        return info

    def get_pipeline_info(self, stream_id, names=None):
        with self._lock:
            item = self._pipelines.get(stream_id)
            if not item:
                return None
            if item.get("mode") == "process":
                handle = item.get("handle")
                if handle:
                    st = handle.status()
                    if st:
                        return self._enrich_pipeline_status(stream_id, st, names=names)
                alive = self.is_running(stream_id)
                return self._enrich_pipeline_status(stream_id, {
                    "stream_id": stream_id,
                    "running": alive,
                    "stream_health": "connecting" if alive else "stopped",
                    "analysis_fps": 0.0,
                    "stalled_sec": 0,
                }, names=names)
            pipe = item.get("pipeline")
            if not pipe:
                return None
            try:
                status = pipe.status()
                writer = item.get("alarm_writer")
                if writer is not None:
                    status["alarm_async"] = writer.status()
                return self._enrich_pipeline_status(stream_id, status, names=names)
            except Exception as e:
                logger.warning("get_pipeline_info err: %s" % str(e))
                return self._enrich_pipeline_status(stream_id, {
                    "stream_id": stream_id,
                    "running": False,
                    "stream_health": "stalled",
                    "analysis_fps": 0.0,
                    "stalled_sec": 0,
                }, names=names)

    def reload_zones(self, stream_id):
        with self._lock:
            item = self._pipelines.get(stream_id)
            if not item:
                return False
            zones = self._load_zones(stream_id)
            analyze_fps = self._compute_analyze_fps(stream_id, fallback=self._target_fps)
            from app.models import StreamModel
            stream = StreamModel.objects.filter(id=stream_id).first()
            if stream is None:
                return False
            from app.workflows.service import load_bindings

            workflows = load_bindings(stream_id)
            legacy_algorithms = self._resolve_algorithms_for_stream(stream, fallback=False)
            if not workflows and not legacy_algorithms:
                # No workflow binding and no active legacy zone/algorithm:
                # stop the pipeline instead of falling back to a default model
                # that would keep pulling frames with nothing to evaluate.
                self.stop(stream_id)
                return True
            if workflows and not item.get("workflow_runtime"):
                self.stop(stream_id, keep_desired=True)
                try:
                    return self.start(stream)[0]
                except Exception as exc:
                    logger.warning("reload_zones 启动工作流失败 stream=%s: %s", stream_id, str(exc))
                    return False
            if workflows:
                item["workflow_runtime"] = True
            if workflows:
                analyze_fps = max(analyze_fps, max(binding["fps"] for binding in workflows))
                self._workflow_fps = getattr(self, "_workflow_fps", {})
                self._workflow_fps[stream_id] = max(binding["fps"] for binding in workflows)
            elif hasattr(self, "_workflow_fps"):
                self._workflow_fps.pop(stream_id, None)
            resolved = legacy_algorithms
            new_small_ids = sorted(algo.id for algo in resolved)
            cur_algo_ids = sorted(item.get("algorithm_ids") or [])
            revision = uuid4().hex
            if item.get("mode") == "process":
                if new_small_ids != cur_algo_ids:
                    self.stop(stream_id, keep_desired=True)
                    try:
                        return self.start(stream)[0]
                    except Exception as e:
                        logger.warning("reload_zones 重启失败 stream=%s: %s" % (stream_id, str(e)))
                        return False
                else:
                    handle = item.get("handle")
                    item["desired_config_revision"] = revision
                    return bool(handle and handle.reload_zones(zones, analyze_fps=analyze_fps, config_revision=revision,
                                                               workflows=workflows))
            pipe = item.get("pipeline")
            if not pipe:
                return False
            if new_small_ids != cur_algo_ids:
                self.stop(stream_id, keep_desired=True)
                try:
                    return self.start(stream)[0]
                except Exception as e:
                    logger.warning("reload_zones 重启失败 stream=%s: %s" % (stream_id, str(e)))
                    return False
            else:
                item["desired_config_revision"] = revision
                pipe.set_zone_polygons(zones, analyze_fps=analyze_fps, config_revision=revision, workflows=workflows)
            return True

    def _on_event(self, event):
        try:
            from app.services.alarm_service import write_alarm, ALARM_EVENT_TYPES
            etype = event.get("type", "")
            if etype in ALARM_EVENT_TYPES:
                write_alarm(event)
        except Exception as e:
            logger.exception("事件处理失败: %s ev=%s" % (str(e), str(event)[:200]))

    def _on_track_snapshot(self, stream_id, frame_index, active, has_motion):
        # 已停用：不再写追踪快照
        pass

    @staticmethod
    def _severity_for(event):
        t = event.get("type")
        if t in ("loiter", "cross_camera"):
            return 1
        if t in ("entered_zone", "left_zone", "object_start"):
            return 2
        return 3
