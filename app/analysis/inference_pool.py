"""共享推理子进程池 — 多路摄像头复用同一组 YOLO 引擎，避免每路重复加载模型。

每个 worker 按执行配置缓存引擎；同一帧的一组模型共享一次 JPEG 解码。
每个模型独立回包，摄像头在截止时间内收集可用结果。
"""
from copy import deepcopy
from collections import Counter, OrderedDict
from hashlib import sha256
import json
import logging
import math
import multiprocessing as mp
from multiprocessing.shared_memory import SharedMemory
import os
import queue
import threading
import time
import uuid
from typing import NamedTuple, Union

from app.analysis.model_scheduler import FairModelQueue
from app.analysis.resource_probe import (
    compute_budget,
    probe_resources,
    process_gpu_memory_mb,
)

logger = logging.getLogger("analysis.inference_pool")

_POOL = None
_POOL_LOCK = threading.Lock()
_MODEL_LOAD_RETRY_SECONDS = 5.0
_WORKER_SCALE_UP_DELAY_SEC = 2.0
_WORKER_SPAWN_COOLDOWN_SEC = 5.0
_WORKER_VRAM_RESERVE_MB = 1024
_STALLED_MODEL_WAIT_SEC = 8.0
_WORKER_PHASES = ("frame_open_ms", "model_load_ms", "preprocess_ms", "forward_ms", "postprocess_ms", "backend_ms")
_VRAM_CACHE = {"ts": 0.0, "free_mb": None}
_MODEL_SIZE_CACHE = {}
_BUDGET_CACHE = {"key": None, "ts": 0.0, "value": None}
_RESOURCE_STATE = {"value": None, "ts": 0.0, "refreshing": False}
_RESOURCE_LOCK = threading.Lock()


def _resource_snapshot(max_age=10.0):
    """Return the last probe without blocking the scheduler on ``nvidia-smi``.

    A hung driver or a container without sysfs must not stall frame dispatch,
    so the first call kicks off a background probe and the scheduler keeps
    using a conservative cold-start budget until it lands.
    """
    now = time.monotonic()
    with _RESOURCE_LOCK:
        value = _RESOURCE_STATE["value"]
        if value is not None and now - _RESOURCE_STATE["ts"] < max_age:
            return value
        if _RESOURCE_STATE["refreshing"]:
            return value
        _RESOURCE_STATE["refreshing"] = True

    def refresh():
        snapshot = None
        try:
            snapshot = probe_resources(force=True)
        except Exception:
            logger.debug("后台资源探测失败", exc_info=True)
        finally:
            with _RESOURCE_LOCK:
                if snapshot is not None:
                    _RESOURCE_STATE["value"] = snapshot
                    _RESOURCE_STATE["ts"] = time.monotonic()
                    values = [item.get("memory_free_mb")
                              for item in (snapshot.get("accelerators") or [])
                              if item.get("memory_free_mb") is not None]
                    if values:
                        _VRAM_CACHE["free_mb"] = min(values)
                        _VRAM_CACHE["ts"] = time.monotonic()
                _RESOURCE_STATE["refreshing"] = False

    threading.Thread(target=refresh, name="resource-probe", daemon=True).start()
    return value


def _vram_free_mb(max_age=10.0):
    """Free VRAM of the tightest GPU, or ``None`` when it is not known yet.

    This is an admission hint before spawning another full inference runtime,
    so it must never block the scheduler.  The background resource probe is
    the primary source; the last synchronous reading is a short-lived
    fallback.  A missing driver or a non-NVIDIA target simply yields ``None``
    and the caller keeps going.
    """
    now = time.monotonic()
    snapshot = _RESOURCE_STATE["value"] or {}
    if snapshot and now - _RESOURCE_STATE["ts"] < max_age:
        values = [item.get("memory_free_mb") for item in (snapshot.get("accelerators") or [])
                  if item.get("memory_free_mb") is not None]
        if values:
            return min(values)
    if _VRAM_CACHE["free_mb"] is not None and now - _VRAM_CACHE["ts"] < 30.0:
        return _VRAM_CACHE["free_mb"]
    # Kick a background refresh and use whatever we already know.  The first
    # frames of a cold start get no admission value, which is safe: the
    # worker-count budget still caps growth.
    _resource_snapshot(max_age=max_age)
    return _VRAM_CACHE["free_mb"] if _VRAM_CACHE["free_mb"] is not None else _amd_gtt_free_mb()


def _amd_gtt_free_mb():
    """AMD iGPU headroom: GTT (system memory the GPU may allocate).

    The small VRAM carve-out reported by ``rocm-smi`` is permanently almost
    full on an APU and would make the pool think the GPU is exhausted, so use
    the growable GTT window instead.
    """
    total = used = None
    try:
        for path in ("/sys/class/drm/card0/device/mem_info_gtt_total",
                     "/sys/class/drm/card1/device/mem_info_gtt_total"):
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                total = int(handle.readline().strip() or 0)
            with open(path.replace("gtt_total", "gtt_used"), "r",
                      encoding="utf-8", errors="ignore") as handle:
                used = int(handle.readline().strip() or 0)
            break
    except (OSError, ValueError):
        return None
    if not total:
        return None
    return max(0, (total - (used or 0)) / (1024 * 1024))


def reap_stale_workers(keep=()):
    """Terminate inference workers left behind by a replaced dispatcher.

    The web process can recreate its analysis singleton after a code reload or
    an explicit runtime restart.  Workers are daemon children, but a daemon
    flag alone does not reap a process that is still blocked in a CUDA call.
    Reaping by name keeps old generations from holding gigabytes of CUDA
    runtime memory while the new pool reports zero live workers.
    """
    if not hasattr(mp, "active_children"):
        return 0
    keep_pids = {getattr(proc, "pid", None) for proc in keep}
    reaped = 0
    for child in list(mp.active_children()):
        if getattr(child, "pid", None) in keep_pids:
            continue
        if not str(getattr(child, "name", "")).startswith("shared-inference-worker-"):
            continue
        try:
            child.terminate()
            child.join(timeout=1.0)
            if child.is_alive():
                child.kill()
                child.join(timeout=1.0)
            reaped += 1
        except (OSError, ValueError):
            pass
    return reaped


def _process_memory_mb(pid):
    """Return ``(rss_mb, pss_mb)`` for a live worker, or ``(None, None)``."""
    rss = pss = None
    try:
        with open("/proc/%s/status" % int(pid), "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    rss = round(int(line.split()[1]) / 1024.0, 1)
                    break
    except (OSError, ValueError, TypeError):
        pass
    try:
        with open("/proc/%s/smaps_rollup" % int(pid), "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("Pss:"):
                    pss = round(int(line.split()[1]) / 1024.0, 1)
                    break
    except (OSError, ValueError, TypeError):
        pass
    return rss, pss


def _percent_setting(value, default):
    try:
        return max(1.0, min(99.0, float(value)))
    except (TypeError, ValueError):
        return float(default)


def _artifact_size_mb(model_file):
    """Estimate weight footprint from the artifact on disk (cached by mtime).

    PyTorch checkpoints and ONNX graphs are stored at roughly the same size as
    their in-memory weights; the estimate is only used to split VRAM across
    models, and a missing file simply contributes zero.
    """
    try:
        path = _resolve_model_path(model_file)
        stat = os.stat(path)
    except (OSError, ValueError, TypeError):
        return 0.0
    key = (path, stat.st_mtime, stat.st_size)
    cached = _MODEL_SIZE_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]
    size = round(stat.st_size / (1024.0 * 1024.0), 1)
    _MODEL_SIZE_CACHE[path] = (key, size)
    return size


def _resolve_model_path(model_file):
    from app.analysis.worker_pool import resolve_model_path
    return resolve_model_path(model_file)


class EngineKey(NamedTuple):
    backend: str
    model_file: str
    labels: tuple
    width: int
    height: int
    conf: float
    iou: float
    algorithm_type: str
    task: str
    device: str
    revision: Union[int, str, None]


def _engine_key(algo):
    labels = algo.get("labels") or []
    if isinstance(labels, str):
        labels = json.loads(labels)
    return EngineKey(
        algo.get("inference_engine", "yolo_pytorch"), algo.get("model_file", ""),
        tuple(labels), int(algo.get("input_width", 640)), int(algo.get("input_height", 640)),
        float(algo.get("conf_threshold", 0.4)), float(algo.get("iou_threshold", 0.5)),
        algo.get("algorithm_type", "yolo8"), algo.get("task_type", "detect"), algo.get("device", "cpu"),
        algo.get("revision"),
    )


def _split_forward(key):
    return (key.backend in ("onnxruntime", "onnx") and key.task == "detect"
            and key.algorithm_type in ("yolo", "yolo5", "yolo8", "yolo11", "yolo26", "dfine"))


def _forward_key(key):
    if not _split_forward(key):
        return key
    return key._replace(backend="onnxruntime", labels=(), conf=0.4, iou=0.5)


def _spec_forward_key(spec, key):
    execution = _forward_key(key)
    digest = spec.get("artifact_digest")
    return execution._replace(revision=digest) if _split_forward(key) and digest else execution


def _placement_key(key):
    """Place by model artifact, not by business thresholds.

    Two business algorithms can share the same weights but use different
    labels, confidence or IoU.  Treating those as separate placement keys
    loads the same artifact in two workers, paying a full PyTorch/ONNX + CUDA
    runtime twice.  Execution keys still separate the forward/postprocess
    configurations inside a worker.
    """
    identity = (
        key.backend, key.model_file, key.revision, key.device,
        key.width, key.height, key.algorithm_type, key.task,
    )
    return sha256(repr(identity).encode()).hexdigest()


def _task_forward_key(task):
    """Return one forward key when all algorithms in a task share it."""
    specs = task.get("algorithms") or []
    if not specs:
        return None
    keys = set()
    try:
        for spec in specs:
            key = _engine_key(spec)
            keys.add(_spec_forward_key(spec, key))
    except (ValueError, TypeError):
        return None
    return next(iter(keys)) if len(keys) == 1 else None


class FrameInferenceExecutor:
    def __init__(self, disabled_algos=None, intra_op_threads=None, cache_size=16):
        self.engines = OrderedDict()
        self._retry_at = OrderedDict()
        self._last_used = {}
        self._disabled_algos = disabled_algos
        self._intra_op_threads = intra_op_threads
        self._cache_size = cache_size
        self.phases = None
        self.work = Counter()
        self._batch_limits = {}
        self._batch_disabled = set()

    def _timed(self, stage, operation, *args):
        if self.phases is None:
            return operation(*args)
        start = time.monotonic()
        try:
            return operation(*args)
        finally:
            self.phases.setdefault(stage, []).append((time.monotonic() - start) * 1000)

    def _load(self, key):
        from app.analysis.engines.factory import EngineFactory

        backend, model_file, labels, width, height, conf, iou, algorithm_type, task, device, revision = key
        if self._intra_op_threads and backend in ("yolo_pytorch", "pytorch"):
            # OMP 环境变量不一定能覆盖 PyTorch 自己的线程池，尤其是父进程
            # 已导入过 torch 的情况；显式设置，避免多 worker 在 CPU 上互相拖慢。
            try:
                import torch
                torch.set_num_threads(max(1, int(self._intra_op_threads)))
                torch.set_num_interop_threads(1)
                logger.info("推理 worker 线程限制: torch=%d intra_op=%d",
                            torch.get_num_threads(), self._intra_op_threads)
            except (ImportError, RuntimeError, ValueError):
                pass
        engine = EngineFactory.create(
            backend, model_file=_resolve_model_path(model_file), labels=list(labels),
            input_size=(width, height), conf_threshold=conf, iou_threshold=iou,
            algorithm_type=algorithm_type, task_type=task, device=device,
        )
        engine.intra_op_threads = self._intra_op_threads
        if not engine.load():
            raise RuntimeError("engine load failed")
        return engine

    def _batch_limit(self, engine, execution_key):
        cached = self._batch_limits.get(execution_key)
        if cached is not None and cached[0] == id(engine):
            return cached[1]
        try:
            limit = max(1, int(engine.max_batch_size()))
        except (AttributeError, TypeError, ValueError):
            limit = 1
        self._batch_limits[execution_key] = (id(engine), limit)
        return limit

    def _native_batch(self, engine):
        try:
            return bool(engine.supports_batch())
        except (AttributeError, TypeError, ValueError):
            return False

    def execute(self, frame, specs, deadline):
        return dict(self.iter_results(frame, specs, deadline))

    def execute_batch(self, frames, specs_list, deadlines):
        """Run same-artifact camera frames through one forward where possible.

        Dispatcher batches only tasks sharing a forward key.  Multi-spec tasks
        keep the existing per-frame path; they are already reusing one forward
        for all thresholds inside that frame.
        """
        results = [{} for _ in frames]
        groups = {}
        for index, (frame, specs) in enumerate(zip(frames, specs_list)):
            if len(specs) != 1:
                results[index] = self.execute(frame, specs, deadlines[index])
                continue
            spec = specs[0]
            algo_id = spec.get("id", 0)
            if self._disabled_algos is not None and str(algo_id) in self._disabled_algos:
                results[index][algo_id] = {"status": "disabled"}
                continue
            try:
                key = _engine_key(spec)
                execution_key = _spec_forward_key(spec, key)
            except Exception:
                results[index][algo_id] = {"status": "inference_error"}
                continue
            groups.setdefault(execution_key, []).append((index, frame, spec, key, algo_id))

        for execution_key, items in groups.items():
            engine = self._engine_for(execution_key)
            if engine is None:
                for index, _frame, _spec, _key, algo_id in items:
                    results[index][algo_id] = {"status": "model_unavailable"}
                continue
            now = time.monotonic()
            valid = []
            for item in items:
                if deadlines[item[0]] <= now:
                    results[item[0]][item[4]] = {"status": "expired"}
                else:
                    valid.append(item)
            if not valid:
                continue
            limit = self._batch_limit(engine, execution_key)
            batchable = (limit > 1 and execution_key not in self._batch_disabled
                         and self._native_batch(engine))
            for offset in range(0, len(valid), limit if batchable else 1):
                chunk = valid[offset:offset + (limit if batchable else 1)]
                if not batchable:
                    index, frame, _spec, key, algo_id = chunk[0]
                    results[index][algo_id] = self._detect(
                        frame, key, execution_key, deadlines[index], {})
                    continue
                self._run_batch_chunk(chunk, engine, execution_key, results, deadlines, batchable)
        return results

    def _run_batch_chunk(self, chunk, engine, execution_key, results, deadlines, batchable):
        split = batchable and all(_split_forward(item[3]) for item in chunk)
        now = time.monotonic()
        valid = [item for item in chunk if deadlines[item[0]] > now]
        for item in chunk:
            if deadlines[item[0]] <= now:
                results[item[0]][item[4]] = {"status": "expired"}
        if not valid:
            return
        try:
            if split and hasattr(engine, "forward_batch"):
                outputs = engine.forward_batch([item[1] for item in valid], self._timed)
                self.work["batch_forwards"] += 1
                self.work["batch_frames"] += len(valid)
                for item, output in zip(valid, outputs):
                    index, frame, spec, key, algo_id = item
                    if time.monotonic() >= deadlines[index]:
                        results[index][algo_id] = {"status": "expired"}
                        continue
                    detections = self._timed("postprocess_ms", engine.decode_frame, output, frame.shape,
                                             key.labels, key.conf, key.iou)
                    results[index][algo_id] = {"status": "ok", "detections": detections}
            elif hasattr(engine, "infer_batch"):
                batches = engine.infer_batch([item[1] for item in valid])
                self.work["batch_forwards"] += 1
                self.work["batch_frames"] += len(valid)
                for item, detections in zip(valid, batches):
                    index, _frame, _spec, _key, algo_id = item
                    if time.monotonic() >= deadlines[index]:
                        results[index][algo_id] = {"status": "expired"}
                    else:
                        results[index][algo_id] = {"status": "ok", "detections": detections}
            else:
                raise RuntimeError("engine has no batch path")
        except Exception:
            self._batch_disabled.add(execution_key)
            self.work["batch_disabled"] += 1
            logger.warning("批量推理不可用，%s 后续顺序执行", execution_key)
            for index, frame, _spec, key, algo_id in valid:
                results[index][algo_id] = self._detect(frame, key, execution_key,
                                                      deadlines[index], {})
        finally:
            self.work["batch_chunks"] += 1

    def iter_results(self, frame, specs, deadline):
        seen = set()
        executed = {}
        forwarded = {}
        for algo in specs:
            algo_id = algo.get("id", 0)
            if algo_id in seen:
                continue
            seen.add(algo_id)
            now = time.monotonic()
            if now >= deadline:
                yield algo_id, {"status": "expired"}
                continue
            if self._disabled_algos is not None and str(algo_id) in self._disabled_algos:
                yield algo_id, {"status": "disabled"}
                continue
            try:
                key = _engine_key(algo)
                execution_key = _spec_forward_key(algo, key)
                result_key = (key, execution_key)
                if result_key not in executed:
                    executed[result_key] = self._detect(frame, key, execution_key, deadline, forwarded)
                else:
                    self.work["reused_result"] += 1
                outcome = executed[result_key]
                if outcome["status"] == "ok":
                    outcome = {"status": "ok", "detections": deepcopy(outcome["detections"])}
            except Exception:
                logger.exception("推理执行失败 algo=%s", algo_id)
                outcome = {"status": "inference_error"}
            yield algo_id, outcome

    def _detect(self, frame, key, execution_key, deadline, forwarded):
        engine = self._engine_for(execution_key)
        if engine is None:
            return {"status": "model_unavailable"}
        if time.monotonic() >= deadline:
            return {"status": "expired"}
        try:
            if _split_forward(key):
                if execution_key not in forwarded:
                    forwarded[execution_key] = None
                    self.work["executions"] += 1
                    forwarded[execution_key] = engine.forward_frame(frame, self._timed)
                else:
                    self.work["reused_forward"] += 1
                if forwarded[execution_key] is None:
                    return {"status": "inference_error"}
                if time.monotonic() >= deadline:
                    return {"status": "expired"}
                detections = self._timed("postprocess_ms", engine.decode_frame, forwarded[execution_key],
                                         frame.shape, key.labels, key.conf, key.iou)
            else:
                self.work["executions"] += 1
                detections = self._timed("backend_ms", engine.infer_frame, frame)
        except Exception:
            logger.exception("推理后端执行失败")
            return {"status": "inference_error"}
        if time.monotonic() >= deadline:
            return {"status": "expired"}
        return {"status": "ok", "detections": detections}

    def _engine_for(self, execution_key):
        engine = self.engines.get(execution_key)
        if engine is None:
            if self._retry_at.get(execution_key, 0) > time.monotonic():
                return None
            try:
                if len(self.engines) >= self._cache_size:
                    _, evicted = self.engines.popitem(last=False)
                    unload = getattr(evicted, "unload", None)
                    if unload is not None:
                        unload()
                    del unload
                    del evicted
                engine = self._timed("model_load_ms", self._load, execution_key)
            except Exception:
                self._retry_at[execution_key] = time.monotonic() + _MODEL_LOAD_RETRY_SECONDS
                self._retry_at.move_to_end(execution_key)
                if len(self._retry_at) > self._cache_size:
                    self._retry_at.popitem(last=False)
                logger.exception("推理模型加载失败")
                return None
            self.engines[execution_key] = engine
            self._retry_at.pop(execution_key, None)
        self._last_used[execution_key] = time.monotonic()
        self.engines.move_to_end(execution_key)
        return engine

    def unload_idle(self, idle_sec):
        """Drop engines that have not run within ``idle_sec``.

        Registered-but-unused models are never loaded in the first place;
        this releases models that were used earlier but whose cameras went
        offline or whose zone was disabled.  A positive floor of one engine
        is not imposed here: the dispatcher decides placement.
        """
        if idle_sec is None or float(idle_sec) <= 0:
            return []
        cutoff = time.monotonic() - float(idle_sec)
        unloaded = []
        for execution_key in list(self.engines):
            if self._last_used.get(execution_key, 0) > cutoff:
                continue
            engine = self.engines.pop(execution_key)
            artifact = os.path.basename(execution_key.model_file)
            try:
                unload = getattr(engine, "unload", None)
                if unload is not None:
                    unload()
            except Exception:
                logger.warning("卸载模型失败: %s", artifact, exc_info=True)
            finally:
                del engine
            self._last_used.pop(execution_key, None)
            self._batch_limits.pop(execution_key, None)
            unloaded.append(artifact)
        return unloaded

    def resident_summary(self):
        from app.analysis.engines.ort_devices import provider_chain_effective

        items = []
        for key, engine in self.engines.items():
            session = getattr(engine, "_session", None)
            providers = session.get_providers() if session is not None and hasattr(session, "get_providers") else None
            try:
                max_batch = max(1, int(engine.max_batch_size()))
            except (AttributeError, TypeError, ValueError):
                max_batch = 1
            items.append({"artifact": os.path.basename(key.model_file),
                          "revision": key.revision if not isinstance(key.revision, str) else None,
                          "artifact_digest": key.revision if isinstance(key.revision, str) else None, "backend": key.backend,
                          "placement_key": _placement_key(key),
                          "max_batch": max_batch,
                          "requested_device": key.device, "providers": providers,
                          "provider_fallback": (not provider_chain_effective(key.device, providers))
                          if providers else None})
        return sorted(items, key=repr)


def _load_payload_frame(payload, resp_queue):
    """Open one request payload, copy shared memory, and release the slot."""
    import numpy as np

    frame = None
    if "shared_frame" in payload:
        name, shape = payload["shared_frame"]
        try:
            memory = SharedMemory(name=name)
        except FileNotFoundError:
            return None, "frame_unavailable"
        try:
            frame = np.array(np.ndarray(shape, dtype=np.uint8, buffer=memory.buf), copy=True)
        finally:
            memory.close()
        resp_queue.put({"req_id": payload.get("req_id"), "stream_id": payload.get("stream_id", 0),
                        "frame_released": True, "frame_refs": payload.get("frame_refs", 1)})
    elif payload.get("jpeg"):
        import cv2
        arr = np.frombuffer(payload["jpeg"], dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    return (frame, None) if frame is not None else (None, "decode_error")


def _inference_worker_loop(req_queue, resp_queue, worker_id, disabled_algos=None, intra_op_threads=None,
                           cache_size=16):
    """子进程推理循环（不 import Django ORM）"""
    import signal

    # 多个 worker 同机跑 CPU 推理时，如果每个进程都用满所有核心，线程会
    # 严重超订并互相拖慢。必须在 torch/ORT 导入前限制 OMP/MKL 线程数。
    if intra_op_threads is not None:
        threads = str(max(1, int(intra_op_threads)))
        os.environ["OMP_NUM_THREADS"] = threads
        os.environ["MKL_NUM_THREADS"] = threads
        os.environ["OPENBLAS_NUM_THREADS"] = threads
        os.environ["OMP_WAIT_POLICY"] = "passive"

    from app.utils.Logger import LOG_FORMAT
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    if intra_op_threads is not None:
        try:
            import cv2
            cv2.setNumThreads(max(1, intra_op_threads))
        except ImportError:
            pass
    executor = FrameInferenceExecutor(disabled_algos, intra_op_threads, cache_size)
    log = logging.getLogger("analysis.inference_worker.%s" % worker_id)
    parent_pid = os.getppid()
    try:
        signal.signal(signal.SIGTERM, lambda _signum, _frame: (_ for _ in ()).throw(SystemExit(0)))
    except (AttributeError, ValueError):
        pass
    log.info("推理 worker 启动")

    last_summary = None
    while True:
        if os.getppid() != parent_pid:
            log.info("父进程已退出，推理 worker 自动结束")
            break
        try:
            msg = req_queue.get(timeout=1.0)
        except queue.Empty:
            continue
        if msg is None or msg.get("cmd") == "stop":
            break
        if msg.get("cmd") == "unload_idle":
            unloaded = []
            try:
                unloaded = executor.unload_idle(msg.get("idle_sec"))
            except Exception:
                log.warning("空闲模型卸载失败", exc_info=True)
            summary = executor.resident_summary()
            changed = summary if summary != last_summary else None
            last_summary = summary
            resp_queue.put({"worker_models": worker_id,
                            "resident_models": len(executor.engines),
                            "models": changed,
                            "unloaded_models": unloaded})
            continue
        if msg.get("batch"):
            tasks = list(msg["batch"])
            started = time.monotonic()
            executor.work.clear()
            executor.phases = {} if any(task.get("task_id") is not None for task in tasks) else None
            frames, specs_list, deadlines, valid = [], [], [], []
            try:
                for task in tasks:
                    frame, frame_error = _load_payload_frame(task, resp_queue)
                    if frame is None:
                        for spec in task.get("algorithms", ()):
                            resp_queue.put({"req_id": task.get("req_id"),
                                            "stream_id": task.get("stream_id", 0),
                                            "ok": True, "model_id": spec.get("id", 0),
                                            "outcome": {"status": frame_error or "decode_error"}})
                        continue
                    frames.append(frame)
                    specs_list.append(task.get("algorithms") or [])
                    deadlines.append(task.get("deadline", float("inf")))
                    valid.append(task)
                if valid:
                    batch_results = executor.execute_batch(frames, specs_list, deadlines)
                    for task, outcomes in zip(valid, batch_results):
                        for model_id, outcome in outcomes.items():
                            resp_queue.put({"req_id": task.get("req_id"),
                                            "stream_id": task.get("stream_id", 0),
                                            "ok": True, "model_id": model_id, "outcome": outcome})
            except Exception as exc:
                log.exception("批量推理异常: %s", exc)
                for task in valid:
                    for spec in task.get("algorithms", ()):
                        resp_queue.put({"req_id": task.get("req_id"),
                                        "stream_id": task.get("stream_id", 0),
                                        "ok": True, "model_id": spec.get("id", 0),
                                        "outcome": {"status": "inference_error"}})
            finally:
                summary = executor.resident_summary()
                changed = summary if summary != last_summary else None
                last_summary = summary
                task_ids = [task.get("task_id") for task in tasks if task.get("task_id") is not None]
                queue_ms = max([(started - task.get("submitted_at", started)) * 1000 for task in tasks] or [0.0])
                resp_queue.put({"worker_done": worker_id, "task_ids": task_ids,
                                "task_id": task_ids[0] if task_ids else None,
                                "queue_ms": queue_ms,
                                "worker_ms": (time.monotonic() - started) * 1000,
                                "phases": (executor.phases or {}).copy(),
                                "work": dict(executor.work),
                                "resident_models": len(executor.engines), "models": changed})
            continue
        req_id = msg.get("req_id")
        stream_id = msg.get("stream_id", 0)
        task_id = msg.get("task_id")
        started = time.monotonic()
        executor.phases = {} if task_id is not None else None
        executor.work.clear()
        memory = frame = None

        def reply(payload):
            payload["stream_id"] = stream_id
            if task_id is not None and "ok" in payload and not payload["ok"]:
                payload["failed_models"] = [spec.get("id", 0) for spec in msg["algorithms"]]
            resp_queue.put(payload)

        grouped = "algorithms" in msg
        deadline = msg.get("deadline", float("inf"))
        try:
            if time.monotonic() >= deadline:
                reply({"req_id": req_id, "ok": False, "status": "expired"})
                continue
            specs = msg["algorithms"] if grouped else [msg.get("algorithm") or {}]
            frame, frame_error = _load_payload_frame(msg, resp_queue)
            if frame is None:
                reply({"req_id": req_id, "ok": False, "status": frame_error or "decode_error"})
                continue
            if executor.phases is not None:
                executor.phases["frame_open_ms"] = [(time.monotonic() - started) * 1000]
            if grouped:
                for model_id, outcome in executor.iter_results(frame, specs, deadline):
                    reply({"req_id": req_id, "ok": True, "model_id": model_id, "outcome": outcome})
            else:
                results = executor.execute(frame, specs, deadline)
                algo = specs[0]
                algo_id = algo.get("id", 0)
                outcome = results[algo_id]
                detections = outcome.get("detections", [])
                for detection in detections:
                    detection.update(algorithm_id=algo_id, algorithm_name=algo.get("name", ""))
                reply({"req_id": req_id, "ok": outcome["status"] in ("ok", "disabled"),
                       "detections": detections, "status": outcome["status"]})
        except Exception as e:
            log.exception("推理异常: %s", e)
            reply({"req_id": req_id, "ok": False, "status": "inference_error"})
        finally:
            if memory is not None:
                frame = None
                memory.close()
            if task_id is not None:
                summary = executor.resident_summary()
                changed = summary if summary != last_summary else None
                last_summary = summary
                reply({"worker_done": worker_id, "task_id": task_id,
                       "queue_ms": (started - msg["submitted_at"]) * 1000,
                       "worker_ms": (time.monotonic() - started) * 1000,
                       "phases": executor.phases.copy(), "work": dict(executor.work),
                       "resident_models": len(executor.engines), "models": changed})

    for eng in executor.engines.values():
        try:
            if hasattr(eng, "unload"):
                eng.unload()
        except Exception:
            pass
    log.info("推理 worker 退出")


class SharedInferenceDispatcher(object):
    """Route responses per camera; dispatch whole frames or bounded round-robin model tasks."""

    def __init__(self, num_workers=2, ctx=None, disabled_algos=None,
                 queue_size=128, start_workers=True, intra_op_threads=2, mode="frame",
                 per_stream=16, cache_size=16, idle_unload_sec=120,
                 replica_wait_sec=0.6, min_free_vram_mb=512, batch_size=1,
                 spawn_cooldown_sec=_WORKER_SPAWN_COOLDOWN_SEC,
                 per_worker_vram_mb=_WORKER_VRAM_RESERVE_MB,
                 max_copies=2, min_workers=1, auto_scale=True,
                 vram_percent=80, cpu_percent=70, memory_percent=80,
                 scale_down_idle_sec=None, model_idle_unload_sec=300):
        self._ctx = ctx or mp.get_context("spawn")
        self.num_workers = max(1, int(num_workers))
        # Hard cap on resident copies of one artifact.  Without it, marking a
        # hot artifact as "replica" let *every* idle worker load it, so one
        # 30MB detector ended up resident on all five workers and the 8GB card
        # ran out.  Two copies cover "one inference per GPU stream" in practice;
        # more copies buy latency at the cost of VRAM that the next artifact
        # needs.
        self._max_copies = max(1, int(max_copies or 1))
        self.intra_op_threads = max(1, int(intra_op_threads)) if intra_op_threads is not None else None
        self._queue_size = max(1, int(queue_size))
        self.req_queue = self._ctx.Queue(maxsize=self._queue_size)
        self.resp_queue = self._ctx.Queue(maxsize=self._queue_size)
        self._disabled_algos = disabled_algos
        self._workers = []
        self._streams = {}
        self._lock = threading.Lock()
        self._running = False
        self._router_thread = None
        self._routed = 0
        self._dropped = 0
        self._last_response_ts = 0.0
        self._autostart_workers = start_workers
        self.mode = mode
        self._cache_size = max(1, cache_size)
        self._batch_size = max(1, int(batch_size or 1))
        try:
            self._idle_unload_sec = max(0.0, float(idle_unload_sec or 0))
        except (TypeError, ValueError):
            self._idle_unload_sec = 120.0
        self._cache_size_by_worker = {}
        self._lifecycle = threading.RLock()
        self._schedule_lock = threading.RLock()
        self._queues_closed = False
        self._pending = FairModelQueue(queue_size, per_stream)
        self._worker_channels = {}
        self._worker_restart_at = {}
        self._busy = {}
        self._resident = {}
        self._placements = {}
        self._scheduler_thread = None
        self._accepting = False
        self._task_sequence = 0
        self._outcomes = Counter()
        self._models = {}
        self._timing = {stage: Counter() for stage in ("queue_ms", "worker_ms", *_WORKER_PHASES)}
        self._work = Counter()
        self._last_activity = time.monotonic()
        self._idle_unloaded = False
        self._scale_up_since = None
        self._pressure_since = None
        try:
            self._replica_wait_sec = max(0.0, float(replica_wait_sec or 0))
        except (TypeError, ValueError):
            self._replica_wait_sec = 0.6
        try:
            self._min_free_vram_mb = max(0, int(min_free_vram_mb or 0))
        except (TypeError, ValueError):
            self._min_free_vram_mb = 512
        try:
            self._spawn_cooldown_sec = max(0.0, float(spawn_cooldown_sec or 0))
        except (TypeError, ValueError):
            self._spawn_cooldown_sec = _WORKER_SPAWN_COOLDOWN_SEC
        try:
            self._per_worker_vram_mb = max(0, int(per_worker_vram_mb or 0))
        except (TypeError, ValueError):
            self._per_worker_vram_mb = _WORKER_VRAM_RESERVE_MB
        self._auto_scale = bool(auto_scale)
        self._min_workers = max(1, min(self.num_workers, int(min_workers or 1)))
        self._vram_percent = _percent_setting(vram_percent, 80)
        self._cpu_percent = _percent_setting(cpu_percent, 70)
        self._memory_percent = _percent_setting(memory_percent, 80)
        try:
            self._scale_down_idle_sec = (self._idle_unload_sec if scale_down_idle_sec is None
                                         else max(0.0, float(scale_down_idle_sec)))
        except (TypeError, ValueError):
            self._scale_down_idle_sec = self._idle_unload_sec
        self._idle_unload_sec = self._scale_down_idle_sec
        try:
            self._model_idle_unload_sec = max(0.0, float(model_idle_unload_sec or 0))
        except (TypeError, ValueError):
            self._model_idle_unload_sec = 300.0
        self._last_busy_ts = time.monotonic()
        self._next_scale_down_ts = 0.0
        self._last_model_unload_ts = 0.0
        self._measured_worker_vram_mb = None
        self._measured_worker_rss_mb = None
        self._calibrating = False
        self._last_calibrate_ts = 0.0
        self._budget = None
        self._scale_events = Counter()
        self._model_vram_blocked = 0
        self._model_vram_block_log_at = 0.0
        self._model_lifecycle = {}
        self._last_spawn_ts = 0.0
        self._spawn_reserve_skipped = 0
        self._replica_keys = set()
        self._affinity = {}
        self._shed = 0
        self._vram_blocked = 0
        self._vram_block_log_at = 0.0
        if start_workers:
            self.start()

    def start(self):
        with self._lifecycle:
            self._start()

    def _start(self):
        if self._running:
            return
        if self._queues_closed:
            self.req_queue = self._ctx.Queue(maxsize=self._queue_size)
            self.resp_queue = self._ctx.Queue(maxsize=self._queue_size)
            self._queues_closed = False
            logger.info("SharedInferenceDispatcher 已重建传输队列")
        self._running = True
        if self._autostart_workers:
            self._start_workers()
        self._router_thread = threading.Thread(
            target=self._router_loop, name="inference-response-router", daemon=True)
        self._router_thread.start()
        if self.mode == "model_fair":
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop, name="model-scheduler", daemon=True)
            self._scheduler_thread.start()
        logger.info("SharedInferenceDispatcher 已启动 workers=%d", self.num_workers)

    def _start_workers(self):
        with self._schedule_lock:
            self._accepting = True
            self._idle_unloaded = False
            self._last_activity = time.monotonic()
            self._scale_up_since = None
            # Workers are intentionally lazy.  A dispatcher can exist with no
            # camera attached; spawning a full CUDA runtime before the first
            # frame wastes 1-2 GB.  The first admitted task starts worker 0.
            if self._streams:
                self._ensure_min_workers_locked()

    def _spawn_next_worker_locked(self):
        if self.mode == "model_fair":
            for worker_id in range(self.num_workers):
                current = self._worker_channels.get(worker_id)
                if current is None:
                    self._spawn_worker_locked(worker_id)
                    return True
                old_queue, old_proc = current
                if old_proc.is_alive():
                    continue
                self._spawn_worker_locked(worker_id)
                self._workers = [proc for proc in self._workers if proc is not old_proc]
                try:
                    old_proc.join(timeout=0)
                except (OSError, ValueError):
                    pass
                try:
                    if hasattr(old_queue, "cancel_join_thread"):
                        old_queue.cancel_join_thread()
                    if hasattr(old_queue, "close"):
                        old_queue.close()
                except (OSError, ValueError, AttributeError):
                    pass
                return True
            return False
        if len([proc for proc in self._workers if proc.is_alive()]) >= self.num_workers:
            return False
        self._spawn_worker_locked(len(self._workers))
        return True

    def _ensure_min_workers_locked(self):
        if not self._streams:
            return False
        if (any(proc.is_alive() for proc in self._workers)
                or any(proc.is_alive() for _queue, proc in self._worker_channels.values())):
            return False
        self._accepting = True
        self._idle_unloaded = False
        return self._spawn_next_worker_locked()

    def _model_pool_mb_locked(self):
        """Weights that must fit alongside the worker runtimes.

        Every distinct artifact is counted once: the same weights shared by
        several business algorithms or several cameras still occupy one copy
        per worker that hosts it.
        """
        keys = set()
        for task in self._pending.tasks():
            spec = (task.get("algorithms") or [{}])[0]
            keys.add((spec.get("model_file") or "", spec.get("revision")))
        for models in self._placements.values():
            for item in models:
                keys.add((item.get("artifact") or "", item.get("revision")))
        total = 0.0
        for model_file, _revision in keys:
            if not model_file:
                continue
            total += _artifact_size_mb(model_file)
        return round(total, 1)

    def _refresh_budget_locked(self, force=False, ttl=5.0):
        """Probe the machine and derive the number of sustainable workers."""
        if not self._auto_scale:
            budget = {
                "configured_workers": self.num_workers,
                "effective_workers": self.num_workers,
                "min_workers": self._min_workers,
                "limits": {}, "limiting": "configured", "limiting_label": None,
                "per_worker_vram_mb": self._per_worker_vram_mb,
                "per_worker_rss_mb": 0, "usable_vram_mb": None,
                "usable_memory_mb": None,
                "cpu_cores": os.cpu_count() or 1,
                "cpu_threads_per_worker": self.intra_op_threads or 1,
                "percent": {"vram": self._vram_percent, "cpu": self._cpu_percent,
                            "memory": self._memory_percent},
                "auto": False,
            }
            self._budget = budget
            return budget
        now = time.monotonic()
        key = (self.num_workers, self._min_workers, self._vram_percent, self._cpu_percent,
               self._memory_percent, self._per_worker_vram_mb, self.intra_op_threads,
               self._measured_worker_vram_mb, self._measured_worker_rss_mb,
               self._model_pool_mb_locked(),
               sum(1 for _requests, proc in self._worker_channels.values()
                   if proc.is_alive()))
        if (not force and self._budget is not None
                and _BUDGET_CACHE["key"] == key
                and now - _BUDGET_CACHE["ts"] < ttl):
            self._budget = _BUDGET_CACHE["value"]
            return self._budget
        # Never call nvidia-smi/rocm-smi while holding the schedule lock: a
        # hung driver would stop frame dispatch for every camera.  The
        # background probe publishes a snapshot; a cold cache falls back to
        # the conservative single-worker budget for one or two ticks.
        resources = _resource_snapshot(max_age=10.0) or {}
        budget = compute_budget(
            resources,
            configured_max=self.num_workers,
            min_workers=self._min_workers,
            per_worker_vram_mb=self._per_worker_vram_mb,
            per_worker_rss_mb=0,
            intra_op_threads=self.intra_op_threads or 1,
            vram_percent=self._vram_percent,
            cpu_percent=self._cpu_percent,
            memory_percent=self._memory_percent,
            measured_vram_mb=self._measured_worker_vram_mb,
            measured_rss_mb=self._measured_worker_rss_mb,
            min_free_vram_mb=self._min_free_vram_mb,
            model_pool_mb=self._model_pool_mb_locked(),
            live_workers=sum(1 for _requests, proc in self._worker_channels.values()
                             if proc.is_alive()),
            free_vram_mb=None,
        )
        budget["auto"] = True
        budget["resources"] = {
            "cpu": resources.get("cpu"),
            "memory": resources.get("memory"),
            "accelerators": resources.get("accelerators") or [],
            "unified_memory": bool(resources.get("unified_memory")),
            "platform": resources.get("platform"),
        }
        self._budget = budget
        if resources:
            # A cold start returns a provisional single-worker budget while
            # the background probe runs.  Caching that would pin the pool at
            # one slot for a whole TTL, so only real snapshots are cached.
            _BUDGET_CACHE.update({"key": key, "ts": now, "value": budget})
        return budget

    def _effective_worker_limit_locked(self):
        budget = self._refresh_budget_locked()
        return max(1, min(self.num_workers, int(budget.get("effective_workers") or self.num_workers)))

    def _maybe_calibrate_locked(self, now):
        """Start a background measurement of real per-worker footprint."""
        if not self._auto_scale or self._calibrating:
            return
        if now - self._last_calibrate_ts < 15.0:
            return
        # Only measure workers that actually hold a model.  A freshly born
        # worker has a CUDA context but no weights, so its footprint is far
        # below the real cost of a serving lane and would over-admit growth.
        pids = [proc.pid for worker_id, (_queue, proc) in self._worker_channels.items()
                if proc.is_alive() and self._placements.get(worker_id)]
        if not pids:
            return
        self._last_calibrate_ts = now
        self._calibrating = True

        def measure():
            vram = {}
            try:
                vram = process_gpu_memory_mb(pids)
            except Exception:
                logger.debug("worker 显存测量失败", exc_info=True)
            rss_values = []
            for pid in pids:
                rss, _pss = _process_memory_mb(pid)
                if rss and rss >= 128:
                    rss_values.append(rss)
            with self._schedule_lock:
                self._calibrating = False
                if vram:
                    measured = max(vram.values())
                    if measured >= 256:
                        # Contexts and weight pools do not shrink while a
                        # worker serves, so only ratchet upwards.  A downward
                        # EWMA from a half-loaded process would under-budget
                        # the next lane.
                        previous = self._measured_worker_vram_mb
                        self._measured_worker_vram_mb = (
                            measured if previous is None else round(max(previous * 0.85, measured), 1))
                if rss_values:
                    measured = max(rss_values)
                    previous = self._measured_worker_rss_mb
                    self._measured_worker_rss_mb = (
                        measured if previous is None
                        else round(previous * 0.7 + measured * 0.3, 1))

        threading.Thread(target=measure, name="worker-cost-calibration", daemon=True).start()

    def _pending_by_key_locked(self, now=None):
        """Backlog per model artifact, used for replica and shedding decisions."""
        now = time.monotonic() if now is None else now
        stats = {}
        for task in self._pending.tasks():
            key = task.get("placement_key")
            spec = (task.get("algorithms") or [{}])[0]
            wait = max(0.0, now - float(task.get("submitted_at") or now))
            entry = stats.get(key)
            if entry is None:
                stats[key] = {
                    "count": 1,
                    "oldest_wait_sec": wait,
                    "artifact": os.path.basename(spec.get("model_file") or ""),
                    "streams": {str(task.get("stream_id"))},
                }
            else:
                entry["count"] += 1
                entry["oldest_wait_sec"] = max(entry["oldest_wait_sec"], wait)
                entry["streams"].add(str(task.get("stream_id")))
        return stats

    def _key_holders_locked(self, key):
        return {worker_id for worker_id, models in self._placements.items()
                if any(item.get("placement_key") == key for item in models)}

    def _refresh_replica_keys_locked(self, now):
        """Mark artifacts that need a second resident copy.

        A hot artifact that is resident on one busy worker would otherwise
        serialize every camera using it, leaving the rest of the pool idle.
        The wait threshold keeps short bursts on the single copy.
        """
        pending = self._pending_by_key_locked(now)
        for key, info in pending.items():
            if info["oldest_wait_sec"] < self._replica_wait_sec:
                continue
            holders = self._key_holders_locked(key)
            # 未驻留的权重走 unplaced 扩容，不是“副本”场景。
            if not holders:
                continue
            if len(holders) >= self._max_copies:
                self._replica_keys.discard(key)
                continue
            if any(worker_id not in self._busy for worker_id in holders):
                continue
            self._replica_keys.add(key)
        for key in list(self._replica_keys):
            if key in pending:
                continue
            holders = self._key_holders_locked(key)
            if any(worker_id in self._busy for worker_id in holders):
                continue
            self._replica_keys.discard(key)
        return pending

    def _spawn_for_capacity_locked(self, has_live, ignore_cooldown=False):
        """Spawn one worker if the cooldown and VRAM admission allow it.

        Two guards matter under a cold start: 32 cameras enqueue at once, and
        ``_vram_free_mb`` is cached for 3s.  Without a cooldown the scheduler
        spawned the whole pool inside that window, exhausting an 8GB card and
        leaving every zone ``unobserved``.  Each new runtime also loads its
        own weights, so admission must reserve room for the *next* worker,
        not just for the global floor.
        """
        now = time.monotonic()
        if (not ignore_cooldown and self._last_spawn_ts
                and now - self._last_spawn_ts < self._spawn_cooldown_sec):
            return False
        if has_live:
            budget = self._refresh_budget_locked()
            effective = max(1, min(self.num_workers, int(budget.get("effective_workers") or 1)))
            live_count = sum(1 for _requests, proc in self._worker_channels.values()
                             if proc.is_alive())
            if live_count >= effective:
                self._scale_events["budget_blocked"] += 1
                return False
        free = _vram_free_mb()
        if has_live and free is not None:
            per_worker = (self._measured_worker_vram_mb
                          if self._measured_worker_vram_mb else self._per_worker_vram_mb)
            reserve = self._min_free_vram_mb + per_worker
            if self._reserve_blocks(free, reserve):
                return False
        spawned = self._spawn_next_worker_locked()
        if spawned:
            self._last_spawn_ts = now
            self._scale_events["spawned"] += 1
            # The cached free-VRAM reading predates this process; force the
            # next admission check to re-query so we never burst past the card.
            _VRAM_CACHE["ts"] = 0.0
        return spawned

    def _reserve_blocks(self, free, reserve):
        """Record and report a VRAM admission rejection."""
        if reserve <= 0 or free >= reserve:
            return False
        now = time.monotonic()
        self._vram_blocked += 1
        self._spawn_reserve_skipped += 1
        self._scale_events["vram_blocked"] += 1
        if now - self._vram_block_log_at >= 10.0:
            self._vram_block_log_at = now
            logger.warning(
                "推理扩容被显存准入拦截：剩余 %.0f MB < 预留 %d MB（保底 %d + 每 worker %d）",
                free, reserve, self._min_free_vram_mb, self._per_worker_vram_mb)
        return True

    def _ensure_capacity_locked(self, now, pending):
        """Grow the pool towards the machine's real parallel budget.

        The old rule only grew for a missing artifact and refused to grow
        while any worker was idle.  With eight models and two workers that
        left every model serialized behind one process.  The new rule sizes
        the pool from queued work: one worker per ``batch_size`` frames, at
        least one per distinct artifact, capped by the probe-derived budget.
        Growth is still rate-limited and still passes VRAM admission.
        """
        if self.mode != "model_fair" or not self._streams or not pending:
            self._scale_up_since = None
            return False
        live = [worker_id for worker_id, (_requests, proc)
                in self._worker_channels.items() if proc.is_alive()]
        effective = self._effective_worker_limit_locked()
        if len(live) >= effective:
            self._scale_up_since = None
            return False
        resident = self._resident_placement_keys_locked()
        unplaced = sum(1 for key in pending if key and key not in resident)
        replicas = sum(1 for key in pending if key in self._replica_keys)
        demand = unplaced + replicas
        if demand <= 0:
            self._scale_up_since = None
            return False
        # Cold-start spread: a frame that references several new artifacts
        # should not load all of them into the first process and serialize
        # every forward behind it.  Spawn the second lane immediately; later
        # growth stays rate-limited to avoid a VRAM burst.
        if len(live) <= 1 and unplaced >= 2:
            return self._grow_locked(live, min(effective, 1 + min(unplaced, 2)))
        # An idle worker can load one missing artifact immediately.  Grow for
        # the demand that idle slots cannot absorb, so eight models do not
        # queue behind a single process.
        idle_slots = sum(1 for worker_id in live if worker_id not in self._busy)
        if demand <= idle_slots:
            self._scale_up_since = None
            return False
        target = min(effective, len(live) + max(1, demand - idle_slots))
        if target <= len(live):
            self._scale_up_since = None
            return False
        if self._scale_up_since is None:
            self._scale_up_since = now
            return False
        if now - self._scale_up_since < _WORKER_SCALE_UP_DELAY_SEC:
            return False
        self._scale_up_since = None
        return self._grow_locked(live, target)

    def _grow_for_pressure_locked(self, now, pending):
        """Grow when every worker stays busy and work keeps queueing.

        A camera fleet that trickles one frame at a time never builds a large
        backlog, so the backlog-based rule alone leaves the pool at one
        worker while all six models serialize inside it.  Sustained
        saturation is the honest signal: pending > 0 and every live worker
        busy for two seconds means the machine has spare parallel capacity
        that is not being used.
        """
        if not pending or not self._streams or self.mode != "model_fair":
            self._pressure_since = None
            return False
        live = [worker_id for worker_id, (_queue, proc)
                in self._worker_channels.items() if proc.is_alive()]
        if not live or len(self._busy) < len(live):
            self._pressure_since = None
            return False
        effective = self._effective_worker_limit_locked()
        if len(live) >= effective:
            self._pressure_since = None
            return False
        if self._pressure_since is None:
            self._pressure_since = now
            return False
        if now - self._pressure_since < _WORKER_SCALE_UP_DELAY_SEC:
            return False
        self._pressure_since = None
        spawned = self._spawn_for_capacity_locked(True)
        if spawned:
            self._scale_events["pressure_grow"] += 1
        return spawned

    def _grow_locked(self, live, target):
        """Spawn up to two workers per tick, all under budget and VRAM checks."""
        spawned = 0
        current = list(live)
        while len(current) + spawned < target and spawned < 2:
            ok = self._spawn_for_capacity_locked(bool(current or spawned),
                                                 ignore_cooldown=spawned > 0)
            if not ok:
                break
            spawned += 1
        return bool(spawned)

    def _resident_placement_keys_locked(self):
        return {item.get("placement_key")
                for models in self._placements.values()
                for item in models if item.get("placement_key")}

    def _has_unplaced_pending_locked(self):
        resident = self._resident_placement_keys_locked()
        return any(task.get("placement_key") not in resident for task in self._pending.tasks())

    def _worker_has_key_locked(self, worker_id, key):
        return any(item.get("placement_key") == key
                   for item in self._placements.get(worker_id, []))

    @staticmethod
    def _busy_tasks(entry):
        if not entry:
            return []
        return entry.get("batch") or [entry]

    def _stream_key_inflight_locked(self, stream_id, key):
        """One in-flight frame per camera and model keeps results ordered."""
        for entry in self._busy.values():
            for task in self._busy_tasks(entry):
                if str(task.get("stream_id")) == stream_id and task.get("placement_key") == key:
                    return True
        return False

    def _choose_worker_locked(self, task, idle):
        key = task.get("placement_key")
        stream_id = str(task.get("stream_id"))
        if self._stream_key_inflight_locked(stream_id, key):
            return None
        # Sticky sharding: a camera keeps using the replica it was assigned
        # to, so replicas do not ping-pong between workers.
        affinity = self._affinity.get((stream_id, key))
        if affinity in idle and (self._worker_has_key_locked(affinity, key)
                                 or key in self._replica_keys):
            return affinity
        for worker_id in idle:
            if self._worker_has_key_locked(worker_id, key):
                return worker_id
        # The artifact is already resident somewhere.  Wait for that worker
        # instead of loading the same weights into a second process, unless
        # the key was marked as a hot replica.
        if key in self._resident_placement_keys_locked() and key not in self._replica_keys:
            return None
        if not idle:
            return None
        # A replica may grow, but never past the per-artifact cap: otherwise
        # every idle worker loads its own copy and VRAM is spent on duplicates
        # instead of on models that are still missing.
        if len(self._key_holders_locked(key)) >= self._max_copies:
            return None
        return min(idle, key=lambda worker_id: len(self._placements.get(worker_id, [])))

    def _next_dispatchable_locked(self, idle):
        for task in self._pending.tasks():
            worker_id = self._choose_worker_locked(task, idle)
            if worker_id is not None:
                return task, worker_id
        return None

    def _collect_batch_locked(self, first, worker_id):
        """Pick other queued frames that can share the same forward call."""
        if self._batch_size <= 1:
            return [first]
        first_key = first.get("placement_key")
        limit = self._placement_batch_limit_locked(worker_id, first_key)
        if limit <= 1:
            return [first]
        first_forward = _task_forward_key(first)
        if first_forward is None:
            return [first]
        streams = {str(first.get("stream_id"))}
        batch = [first]
        for task in self._pending.tasks():
            if task is first:
                continue
            if task.get("placement_key") != first_key:
                continue
            if _task_forward_key(task) != first_forward:
                continue
            stream_id = str(task.get("stream_id"))
            if stream_id in streams:
                continue
            if self._stream_key_inflight_locked(stream_id, first_key):
                continue
            batch.append(task)
            streams.add(stream_id)
            if len(batch) >= min(self._batch_size, limit):
                break
        return batch

    def _placement_batch_limit_locked(self, worker_id, key):
        """Use the artifact's declared batch dimension, not the global wish."""
        if key not in {item.get("placement_key") for item in self._placements.get(worker_id, [])}:
            # The artifact is not resident yet.  Let the first speculative batch
            # discover its limit; a failed batch is isolated and disables batching.
            return self._batch_size
        for item in self._placements.get(worker_id, []):
            if item.get("placement_key") == key:
                try:
                    return max(1, int(item.get("max_batch", 1)))
                except (TypeError, ValueError):
                    return 1
        return 1

    def _note_dispatch_locked(self, task, worker_id):
        key = task.get("placement_key")
        models = self._placements.setdefault(worker_id, [])
        if any(item.get("placement_key") == key for item in models):
            return
        spec = (task.get("algorithms") or [{}])[0]
        models.append({
            "artifact": os.path.basename(spec.get("model_file") or ""),
            "placement_key": key,
            "backend": spec.get("inference_engine"),
            "requested_device": spec.get("device"),
            "providers": None,
            "provider_fallback": None,
            "inflight": True,
        })

    def _maybe_idle_unload_locked(self):
        """Scale down one idle worker at a time, keeping ``min_workers``.

        The previous implementation stopped the whole pool after an idle
        period.  That made a single slow camera pay a full CUDA cold start
        and left 50 cameras with no resident weights.  Now the pool shrinks
        gradually: keep the minimum parallelism, retire the most loaded idle
        worker, and let model-level LRU release unused weights separately.
        """
        now = time.monotonic()
        if self._pending.size or self._busy:
            self._last_busy_ts = now
            return False
        if self._model_idle_unload_sec > 0:
            self._request_model_unload_locked(now)
        # With auto-scaling disabled the operator asked for a fixed ceiling;
        # still release unused model weights, but never retire workers.
        if not self._auto_scale:
            return False
        if not self._workers or self.mode != "model_fair" or self._scale_down_idle_sec <= 0:
            return False
        live = [(worker_id, proc) for worker_id, (_queue, proc)
                in self._worker_channels.items() if proc.is_alive()]
        keep = max(self._min_workers, 1)
        if len(live) <= keep:
            return False
        idle_age = now - self._last_busy_ts
        if idle_age < self._scale_down_idle_sec:
            return False
        if now < self._next_scale_down_ts:
            return False
        candidates = [(worker_id, proc) for worker_id, proc in live
                      if worker_id not in self._busy]
        if not candidates:
            return False
        # Retire the process holding the most resident models; it frees the
        # most memory and leaves the smallest working set untouched.
        victim_id, victim = max(candidates, key=lambda item: self._resident.get(item[0], 0))
        self._retire_worker_locked(victim_id)
        self._next_scale_down_ts = now + max(5.0, self._scale_down_idle_sec / 4.0)
        self._scale_events["scaled_down"] += 1
        logger.info("推理池缩容：回收空闲 worker %s（保留 %d 个并行槽位）",
                    victim_id, len(live) - 1)
        return True

    def _request_model_unload_locked(self, now):
        if not self._placements:
            return
        if now - self._last_model_unload_ts < 30.0:
            return
        self._last_model_unload_ts = now
        for worker_id, (requests, proc) in list(self._worker_channels.items()):
            if not proc.is_alive() or worker_id in self._busy:
                continue
            try:
                requests.put_nowait({"cmd": "unload_idle",
                                     "idle_sec": self._model_idle_unload_sec})
            except (queue.Full, OSError, ValueError):
                pass

    def _retire_worker_locked(self, worker_id):
        """Stop one live worker without disturbing the other slots.

        Process teardown can block for seconds on a CUDA context, so it runs
        off the scheduler thread; the slot is detached first so the scheduler
        keeps dispatching to the remaining workers immediately.
        """
        current = self._worker_channels.pop(worker_id, None)
        if current is None:
            return
        requests, process = current
        self._worker_restart_at.pop(worker_id, None)
        self._resident.pop(worker_id, None)
        self._placements.pop(worker_id, None)
        _BUDGET_CACHE["ts"] = 0.0
        for affinity_key in [item for item, holder in self._affinity.items()
                             if holder == worker_id]:
            self._affinity.pop(affinity_key, None)
        entry = self._busy.pop(worker_id, None)
        for task in self._busy_tasks(entry):
            if task.get("shared_frame"):
                self._release_frame_for_task(task)
            self._fail_task(task, "unavailable")
        if process in self._workers:
            self._workers.remove(process)

        def reap():
            try:
                requests.put_nowait(None)
            except (queue.Full, OSError, ValueError):
                pass
            try:
                process.join(timeout=3)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=3)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1)
            except (OSError, ValueError):
                pass
            finally:
                from app.analysis.runtime_guard import forget_child
                forget_child(process.pid)
                try:
                    requests.cancel_join_thread()
                    requests.close()
                except (OSError, ValueError, AttributeError):
                    pass

        threading.Thread(target=reap, name="retire-inference-worker", daemon=True).start()

    def _spawn_worker_locked(self, worker_id):
        if self.mode == "frame":
            requests = self.req_queue
            cache_size = self._cache_size
        else:
            requests = self._ctx.Queue(maxsize=1)
            cache_size = self._cache_size_by_worker.get(worker_id, self._cache_size)
        process = self._ctx.Process(
            target=_inference_worker_loop,
            args=(requests, self.resp_queue, worker_id, self._disabled_algos,
                  self.intra_op_threads, cache_size),
            name="shared-inference-worker-%d" % worker_id, daemon=True,
        )
        process.start()
        from app.analysis.runtime_guard import register_child
        register_child(process.pid, "inference")
        self._workers.append(process)
        if self.mode == "model_fair":
            self._worker_channels[worker_id] = (requests, process)
            self._worker_restart_at[worker_id] = time.monotonic() + 5

    def register_stream(self, stream_id, resp_queue):
        with self._lock:
            self._streams[str(stream_id)] = resp_queue
        with self._schedule_lock:
            self._last_activity = time.monotonic()

    def unregister_stream(self, stream_id):
        stream_id = str(stream_id)
        with self._lock:
            self._streams.pop(stream_id, None)
        if self.mode == "model_fair":
            with self._schedule_lock:
                self._pending.remove_stream(stream_id)
                for affinity_key in [item for item in self._affinity if item[0] == stream_id]:
                    self._affinity.pop(affinity_key, None)
                if not self._streams:
                    self._last_activity = time.monotonic()

    def _fail_task(self, task, status, release_frame=False):
        if release_frame and task.get("shared_frame"):
            self._release_frame_for_task(task)
        for spec in task["algorithms"]:
            self._route({"req_id": task["req_id"], "stream_id": task["stream_id"],
                         "ok": True, "model_id": spec.get("id", 0), "outcome": {"status": status}})

    def _release_frame_for_task(self, task):
        self._route({"req_id": task["req_id"], "stream_id": task["stream_id"],
                     "frame_released": True, "frame_refs": task.get("frame_refs", 1)})

    def _admit_locked(self, request):
        stream_id = str(request["stream_id"])
        with self._lock:
            if stream_id not in self._streams:
                return
        if not self._accepting:
            self._accepting = True
            self._idle_unloaded = False
        self._ensure_min_workers_locked()
        self._last_activity = time.monotonic()
        groups = {}
        for spec in request["algorithms"]:
            try:
                groups.setdefault(_spec_forward_key(spec, _engine_key(spec)), []).append(spec)
            except (ValueError, TypeError):
                self._fail_task(dict(request, algorithms=[spec]), "inference_error")
        now = time.monotonic()
        available = self._accepting and any(proc.is_alive() for _, proc in self._worker_channels.values())
        shed = self._should_shed_locked(stream_id)
        group_count = len(groups)
        for execution_key, specs in groups.items():
            self._task_sequence += 1
            task = dict(request, algorithms=specs, task_id=self._task_sequence,
                        submitted_at=request.get("submitted_at", now), placement_key=_placement_key(execution_key),
                        frame_refs=group_count)
            if task["deadline"] <= now:
                self._fail_task(task, "expired", release_frame=True)
            elif not available:
                self._fail_task(task, "unavailable", release_frame=True)
            elif shed:
                self._shed += 1
                self._fail_task(task, "shed", release_frame=True)
            elif not self._pending.push(stream_id, task):
                self._fail_task(task, "overloaded", release_frame=True)

    def _should_shed_locked(self, stream_id):
        """Drop a whole frame instead of queueing work that will only expire."""
        if self._pending.size >= max(1, int(self._pending.capacity * 0.75)):
            return True
        return self._pending.backlog(str(stream_id)) >= self._pending.per_stream

    def _dispatch_locked(self):
        for task in self._pending.expire(time.monotonic()):
            self._fail_task(task, "expired", release_frame=True)
        if not self._accepting:
            return
        now = time.monotonic()
        pending = self._refresh_replica_keys_locked(now)
        self._ensure_capacity_locked(now, pending)
        self._grow_for_pressure_locked(now, pending)
        idle = {}
        for worker_id, (requests, proc) in list(self._worker_channels.items()):
            if not proc.is_alive():
                self._resident.pop(worker_id, None)
                self._placements.pop(worker_id, None)
                for affinity_key in [item for item, holder in self._affinity.items()
                                     if holder == worker_id]:
                    self._affinity.pop(affinity_key, None)
                entry = self._busy.pop(worker_id, None)
                for task in self._busy_tasks(entry):
                    if task.get("shared_frame"):
                        self._release_frame_for_task(task)
                    self._fail_task(task, "worker_lost")
                if (self._streams and self._autostart_workers
                        and time.monotonic() >= self._worker_restart_at.get(worker_id, 0)):
                    try:
                        self._spawn_worker_locked(worker_id)
                    except (OSError, RuntimeError):
                        self._worker_restart_at[worker_id] = time.monotonic() + 5
                        logger.exception("Could not restart inference worker %s", worker_id)
                    else:
                        self._workers.remove(proc)
                        proc.join(timeout=0)
                        requests.cancel_join_thread()
                        requests.close()
                continue
            if worker_id not in self._busy:
                idle[worker_id] = requests
        while idle and self._pending.size:
            choice = self._next_dispatchable_locked(idle)
            if choice is None:
                break
            task, worker_id = choice
            batch = self._collect_batch_locked(task, worker_id)
            if not self._pending.remove_task(task):
                break
            batch = [task] + [item for item in batch[1:] if self._pending.remove_task(item)]
            requests = idle.pop(worker_id)
            try:
                if len(batch) > 1:
                    requests.put_nowait({"batch": batch})
                    self._busy[worker_id] = {
                        "batch": batch,
                        "task_id": batch[0]["task_id"],
                        "task_ids": {item["task_id"] for item in batch},
                    }
                else:
                    requests.put_nowait(task)
                    self._busy[worker_id] = task
                for item in batch:
                    self._note_dispatch_locked(item, worker_id)
                    self._affinity[(str(item.get("stream_id")), item.get("placement_key"))] = worker_id
            except (queue.Full, OSError, ValueError):
                for item in batch:
                    self._fail_task(item, "unavailable", release_frame=True)

    def _scheduler_loop(self):
        while self._running:
            try:
                request = self.req_queue.get(timeout=0.1)
            except queue.Empty:
                request = None
            except (EOFError, OSError, ValueError):
                if not self._running:
                    break
                raise
            with self._schedule_lock:
                self._maybe_calibrate_locked(time.monotonic())
                self._dispatch_locked()
                if request is not None:
                    self._admit_locked(request)
                self._dispatch_locked()
                self._maybe_idle_unload_locked()

    def _router_loop(self):
        while self._running:
            try:
                msg = self.resp_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError):
                if not self._running:
                    break
                raise
            if msg is None:
                continue
            if "worker_done" in msg:
                with self._schedule_lock:
                    worker_id = msg["worker_done"]
                    entry = self._busy.get(worker_id)
                    expected = set(entry.get("task_ids") or [entry.get("task_id")]) if entry else set()
                    received = set(msg.get("task_ids") or [msg.get("task_id")])
                    if entry is not None and expected == received:
                        self._busy.pop(worker_id)
                        self._resident[worker_id] = msg["resident_models"]
                        if msg.get("models") is not None:
                            self._placements[worker_id] = msg["models"]
                        else:
                            for item in self._placements.get(worker_id, []):
                                item.pop("inflight", None)
                        for stage, histogram in self._timing.items():
                            samples = (msg[stage],) if stage in msg else msg.get("phases", {}).get(stage, ())
                            for elapsed in samples:
                                bucket = next((limit for limit in (5, 10, 25, 50, 100, 250, 500, 1000, 2000)
                                               if elapsed <= limit), "overflow")
                                histogram[str(bucket)] += 1
                        self._work.update(msg.get("work", {}))
                        self._dispatch_locked()
                continue
            if "worker_models" in msg:
                with self._schedule_lock:
                    worker_id = msg["worker_models"]
                    self._resident[worker_id] = msg.get("resident_models", 0)
                    if msg.get("models") is not None:
                        self._placements[worker_id] = msg["models"]
                    elif not msg.get("resident_models"):
                        self._placements.pop(worker_id, None)
                    unloaded = msg.get("unloaded_models") or []
                    if unloaded:
                        self._scale_events["models_unloaded"] += len(unloaded)
                        logger.info("worker %s 空闲卸载 %d 个模型: %s",
                                    worker_id, len(unloaded), ", ".join(unloaded))
                continue
            self._route(msg)

    def _route(self, msg):
        sid = str(msg.get("stream_id", ""))
        with self._lock:
            status = (msg.get("outcome") or {}).get("status", msg.get("status"))
            if status is not None:
                self._outcomes[status] += len(msg.get("failed_models") or [None])
                for model_id in msg.get("failed_models") or [msg.get("model_id")]:
                    if model_id is not None and (model_id in self._models or len(self._models) < 1024):
                        self._models.setdefault(model_id, Counter())[status] += 1
            target = self._streams.get(sid)
            if target is None:
                self._dropped += 1
                return
            try:
                target.put_nowait(msg)
            except (queue.Full, OSError, ValueError):
                self._dropped += 1
                return
            self._routed += 1
            self._last_response_ts = time.time()

    def _stop_workers(self):
        with self._schedule_lock:
            self._accepting = False
            channels = self._worker_channels
            self._worker_channels = {}
            self._worker_restart_at.clear()
            self._scale_up_since = None
            self._pressure_since = None
            self._next_scale_down_ts = 0.0
            self._replica_keys.clear()
            self._affinity.clear()
            if self.mode == "model_fair":
                while self._pending.size:
                    self._fail_task(self._pending.pop(), "unavailable", release_frame=True)
                for entry in self._busy.values():
                    for task in self._busy_tasks(entry):
                        self._fail_task(task, "unavailable")
                self._busy.clear()
                self._resident.clear()
                self._placements.clear()
        requests = [channel for channel, proc in channels.values() if proc.is_alive()]
        if self.mode == "frame":
            requests = [self.req_queue for proc in self._workers if proc.is_alive()]
        for channel in requests:
            try:
                channel.put(None, timeout=0.25)
            except Exception:
                pass
        for p in self._workers:
            try:
                p.join(timeout=3)
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=3)
                if p.is_alive():
                    p.kill()
                    p.join(timeout=1)
            except Exception:
                pass
            from app.analysis.runtime_guard import forget_child
            forget_child(p.pid)
        self._workers = []
        for channel, _ in channels.values():
            channel.cancel_join_thread()
            channel.close()

    def restart(self, num_workers=None):
        """Restart in place, keeping stream registrations and request queues."""
        with self._lifecycle:
            if num_workers is not None:
                self.num_workers = max(1, int(num_workers))
                self._min_workers = max(1, min(self.num_workers, self._min_workers))
            self._scale_events["restarts"] += 1
            if self._running:
                self._stop_workers()
                self._start_workers()
            else:
                self._start()
        return True

    def set_batch_size(self, batch_size):
        """Apply a new batch size to later dispatches without touching workers."""
        with self._schedule_lock:
            self._batch_size = max(1, min(32, int(batch_size or 1)))
        return self._batch_size

    def rebuild(self, num_workers=None):
        """Compatibility alias for an in-place worker restart.

        Pipelines capture the top-level request/response queues at startup.
        Replacing those queues would silently detach every running camera, so
        rebuild only rotates worker channels and keeps the transport stable.
        """
        return self.restart(num_workers=num_workers)

    def stop(self):
        with self._lifecycle:
            self._stop_workers()
            self._running = False
            for thread in (self._router_thread, self._scheduler_thread):
                if thread is not None:
                    thread.join(timeout=3)
            self._router_thread = self._scheduler_thread = None
            self._close_queue(self.req_queue)
            self._close_queue(self.resp_queue)
            self._queues_closed = True
        logger.info("SharedInferenceDispatcher 已停止")

    @staticmethod
    def _close_queue(channel):
        if channel is None:
            return
        try:
            channel.cancel_join_thread()
        except Exception:
            pass
        try:
            channel.close()
        except Exception:
            pass

    def status(self):
        with self._schedule_lock:
            workers = [(worker_id, proc) for worker_id, (_queue, proc)
                       in self._worker_channels.items()] if self.mode == "model_fair" else [
                (index, proc) for index, proc in enumerate(self._workers)
            ]
        alive = sum(1 for _worker_id, proc in workers if proc.is_alive())
        memory = []
        for worker_id, proc in workers:
            if not proc.is_alive():
                continue
            rss, pss = _process_memory_mb(proc.pid)
            memory.append({"worker_id": worker_id, "pid": proc.pid,
                           "rss_mb": rss, "pss_mb": pss})
        memory_total = round(sum(item.get("rss_mb") or 0 for item in memory), 1)
        with self._lock:
            streams = len(self._streams)
            outcomes = dict(self._outcomes)
            models = {key: dict(value) for key, value in self._models.items()}
        with self._schedule_lock:
            placements = {worker_id: list(models)
                          for worker_id, models in self._placements.items()}
            placements_keys = {item.get("placement_key") for models in placements.values()
                               for item in models}
            copies = {key: len(self._key_holders_locked(key)) for key in placements_keys}
            pending_by_key = self._pending_by_key_locked()
            replica_keys = set(self._replica_keys)
            affinity_count = len(self._affinity)
            provider_fallbacks = []
            for worker_id, models in placements.items():
                for model in models:
                    if model.get("provider_fallback"):
                        provider_fallbacks.append({
                            "worker_id": worker_id,
                            "artifact": model.get("artifact"),
                            "backend": model.get("backend"),
                            "requested_device": model.get("requested_device"),
                            "providers": model.get("providers"),
                        })
            scheduling = {"mode": self.mode, "pending_models": self._pending.size,
                          "busy_workers": len(self._busy), "resident_models": dict(self._resident),
                          "workers_with_model": sum(1 for models in placements.values() if models),
                          "max_copies_per_model": self._max_copies,
                          "min_workers": self._min_workers,
                          "scale_events": dict(self._scale_events),
                          "model_idle_unload_sec": self._model_idle_unload_sec,
                          "model_copies": {str(key)[:8]: count for key, count in copies.items()},
                          "placements": placements,
                          "pending_by_key": [
                              {"artifact": info["artifact"],
                               "key": str(key)[:8],
                               "pending": info["count"],
                               "streams": len(info["streams"]),
                               "oldest_wait_sec": round(info["oldest_wait_sec"], 2),
                               "replica": key in replica_keys}
                              for key, info in sorted(
                                  pending_by_key.items(),
                                  key=lambda item: -item[1]["oldest_wait_sec"])
                          ],
                          "replica_keys": [str(key)[:8] for key in replica_keys],
                          "affinity_streams": affinity_count,
                          "provider_fallbacks": provider_fallbacks,
                          "outcomes": outcomes,
                          "models": models,
                          "executions": dict(self._work),
                          "time_ms_buckets": {stage: dict(counts) for stage, counts in self._timing.items()}}
            budget = self._refresh_budget_locked()
        try:
            request_backlog = self.req_queue.qsize()
        except Exception:
            request_backlog = None
        try:
            response_backlog = self.resp_queue.qsize()
        except Exception:
            response_backlog = None
        stalled = []
        for key, info in sorted(pending_by_key.items(), key=lambda item: -item[1]["oldest_wait_sec"]):
            if info["oldest_wait_sec"] < _STALLED_MODEL_WAIT_SEC and key in placements_keys:
                continue
            stalled.append({
                "artifact": info["artifact"],
                "key": str(key)[:8],
                "pending": info["count"],
                "streams": len(info["streams"]),
                "oldest_wait_sec": round(info["oldest_wait_sec"], 1),
                "placed": key in placements_keys,
            })
        return {
            "workers": self.num_workers,
            "workers_effective": budget.get("effective_workers"),
            "workers_min": budget.get("min_workers"),
            "auto_scale": bool(self._auto_scale),
            "resource_budget": budget,
            "measured_worker_vram_mb": self._measured_worker_vram_mb,
            "measured_worker_rss_mb": self._measured_worker_rss_mb,
            "batch_size": self._batch_size,
            "ort_intra_op_threads": self.intra_op_threads,
            "workers_alive": alive,
            "streams": streams,
            "request_backlog": request_backlog,
            "response_backlog": response_backlog,
            "routed": self._routed,
            "dropped": self._dropped,
            "last_response_age": (time.time() - self._last_response_ts) if self._last_response_ts else None,
            "inference_degraded": ((bool(self._streams) or bool(self._pending.size) or bool(self._busy))
                                   and alive == 0) or bool(provider_fallbacks),
            "idle_unloaded": bool(self._idle_unloaded and alive == 0),
            "idle_unload_sec": self._idle_unload_sec,
            "idle_age_sec": round(max(0.0, time.monotonic() - self._last_activity), 1),
            "worker_memory": memory,
            "worker_memory_total_mb": memory_total,
            "shed": self._shed,
            "vram_free_mb": _vram_free_mb(),
            "vram_min_free_mb": self._min_free_vram_mb,
            "vram_blocked": self._vram_blocked,
            "vram_spawn_reserve_mb": self._per_worker_vram_mb,
            # A zone can only ever report ``pending`` while its artifact never
            # reaches a worker.  Surfacing the concrete queue instead of a bare
            # "waiting for first frame" makes capacity problems actionable.
            "stalled_models": stalled,
            "scheduler": scheduling,
        }

    def instance_count(self):
        return sum(1 for p in self._workers if p.is_alive())


    def preview_state(self):
        """Cheap backlog snapshot for the on-demand AI preview.

        The full ``status()`` walks workers, reads /proc and probes the GPU
        budget.  Preview asks several times per second, so it must never call
        that path.  This method only reads counters already held in memory.
        """
        with self._schedule_lock:
            if self.mode == "model_fair":
                alive = sum(1 for _queue, proc in self._worker_channels.values()
                            if proc.is_alive())
            else:
                alive = sum(1 for proc in self._workers if proc.is_alive())
            pending = self._pending.size
        try:
            request_backlog = self.req_queue.qsize()
        except Exception:
            request_backlog = 0
        with self._lock:
            shed = self._shed
        return {
            "workers_alive": alive,
            "pending": int(pending or 0),
            "request_backlog": int(request_backlog or 0),
            "shed": int(shed or 0),
        }

    def preview_detect(self, jpeg, spec, timeout=8.0):
        """Run one synchronous detection on the shared pool.

        Used by the live-preview page.  The request is registered as a
        short-lived virtual stream (``preview:<uuid>``) so the normal
        scheduler, model placement and batching all apply unchanged.
        """
        import queue as _queue
        import uuid as _uuid

        if not jpeg:
            return {"ok": False, "status": "empty_frame", "detections": []}
        state = self.preview_state()
        if state["workers_alive"] <= 0:
            return {"ok": False, "status": "shared_pool_unavailable", "detections": []}
        # Yield to continuous camera analysis: a preview must never queue work
        # that pushes a monitoring frame past its deadline.
        if state["pending"] > max(2, state["workers_alive"]):
            return {"ok": True, "status": "busy", "detections": []}
        if state["request_backlog"] > max(2, state["workers_alive"] * 2):
            return {"ok": True, "status": "busy", "detections": []}

        stream_key = "preview:%s" % _uuid.uuid4().hex
        resp_queue = _queue.Queue(maxsize=16)
        self.register_stream(stream_key, resp_queue)
        req_id = _uuid.uuid4().hex
        submitted = time.monotonic()
        request = {
            "req_id": req_id,
            "stream_id": stream_key,
            "algorithms": [spec],
            "jpeg": jpeg,
            "deadline": submitted + max(0.5, float(timeout or 8.0)),
            "submitted_at": submitted,
        }
        try:
            try:
                self.req_queue.put(request, timeout=1.5)
            except Exception:
                return {"ok": False, "status": "queue_full", "detections": []}
            deadline = submitted + max(0.5, float(timeout or 8.0))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": False, "status": "timeout", "detections": []}
                try:
                    msg = resp_queue.get(timeout=min(0.25, remaining))
                except _queue.Empty:
                    continue
                if msg.get("req_id") != req_id:
                    continue
                if msg.get("frame_released"):
                    continue
                if not msg.get("ok"):
                    return {
                        "ok": False,
                        "status": msg.get("status") or "inference_error",
                        "detections": [],
                    }
                outcome = msg.get("outcome") or {}
                status = outcome.get("status") or "ok"
                return {
                    "ok": status in ("ok", "disabled"),
                    "status": status,
                    "detections": outcome.get("detections") or [],
                }
        finally:
            self.unregister_stream(stream_key)


class InferenceProcessPool(object):
    """主进程侧推理池客户端"""

    _RUNNING = False

    def __init__(self, num_workers=1):
        self.num_workers = max(1, int(num_workers))
        self._req_queue = mp.Queue(maxsize=64)
        self._resp_queue = mp.Queue(maxsize=64)
        self._workers = []
        self._pending = {}
        self._lock = threading.Lock()
        self._running = False
        self._drain_thread = None
        self._timeout_count = 0
        self._last_timeout_ts = 0.0

    def start(self):
        if self._running:
            alive = sum(1 for p in self._workers if p.is_alive())
            if alive > 0:
                return
            logger.warning("InferenceProcessPool 标记运行中但 worker 已死，重新启动")
            self.stop()
        ctx = mp.get_context("spawn")
        self._req_queue = ctx.Queue(maxsize=64)
        self._resp_queue = ctx.Queue(maxsize=64)
        for i in range(self.num_workers):
            p = ctx.Process(
                target=_inference_worker_loop,
                args=(self._req_queue, self._resp_queue, i),
                name="inference-worker-%d" % i,
                daemon=True,
            )
            p.start()
            from app.analysis.runtime_guard import register_child
            register_child(p.pid, "inference")
            self._workers.append(p)
        self._running = True
        self._drain_thread = threading.Thread(target=self._drain_responses, name="inference-drain", daemon=True)
        self._drain_thread.start()
        logger.info("InferenceProcessPool 已启动 workers=%d", self.num_workers)

    def _drain_responses(self):
        while self._running:
            try:
                resp = self._resp_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            req_id = resp.get("req_id")
            with self._lock:
                evt = self._pending.pop(req_id, None)
            if evt:
                evt["resp"] = resp
                evt["event"].set()

    def detect(self, frame, algorithm, timeout=30.0):
        """同步推理：将 frame + algorithm dict 发往子进程，等待结果"""
        if not self._running:
            self.start()
        try:
            import cv2
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            if not ok:
                return []
            jpeg = buf.tobytes()
        except Exception as e:
            logger.warning("帧编码失败: %s", e)
            return []
        return self.detect_jpeg(jpeg, algorithm, timeout=timeout)

    def _ensure_workers_alive(self):
        if not self._workers:
            if self._running:
                self.stop()
            self.start()
            return
        alive = sum(1 for p in self._workers if p.is_alive())
        if alive == 0:
            logger.warning("推理 worker 已全部退出，正在重启 InferenceProcessPool")
            self.stop()
            self.start()

    def detect_jpeg(self, jpeg, algorithm, timeout=30.0):
        """同步推理：直接传已编码的 JPEG bytes，跳过主进程 imencode/imdecode，
        消除 _inference_forwarder_loop 中的双重编解码与主进程 GIL 占用。"""
        self._ensure_workers_alive()
        if not self._running:
            self.start()
        if not jpeg:
            return []
        req_id = str(uuid.uuid4())
        evt = {"event": threading.Event(), "resp": None}
        with self._lock:
            self._pending[req_id] = evt

        algo_payload = algorithm if isinstance(algorithm, dict) else _algorithm_to_dict(algorithm)
        try:
            self._req_queue.put({"req_id": req_id, "algorithm": algo_payload, "jpeg": jpeg}, timeout=2.0)
        except Exception as e:
            with self._lock:
                self._pending.pop(req_id, None)
            logger.warning("推理请求入队失败: %s", e)
            return []

        if not evt["event"].wait(timeout=timeout):
            with self._lock:
                self._pending.pop(req_id, None)
                self._timeout_count += 1
                self._last_timeout_ts = time.time()
            logger.warning("推理超时 req_id=%s (累计 %d)", req_id, self._timeout_count)
            return []
        resp = evt.get("resp") or {}
        if not resp.get("ok"):
            logger.warning("推理失败: %s", resp.get("error"))
            return []
        return resp.get("detections") or []

    def status(self):
        self._ensure_workers_alive()
        alive = sum(1 for p in self._workers if p.is_alive())
        with self._lock:
            tc = self._timeout_count
            lts = self._last_timeout_ts
        degraded = alive > 0 and tc >= 3 and (time.time() - lts) < 120
        return {
            "workers": self.num_workers,
            "workers_alive": alive,
            "running": self._running,
            "timeout_count": tc,
            "inference_degraded": degraded,
        }

    def instance_count(self):
        """共享推理 worker 进程数（模型在 worker 内按需加载，非 worker_pool 计数）。"""
        return sum(1 for p in self._workers if p.is_alive())

    def stop(self):
        self._running = False
        type(self)._RUNNING = False
        for _ in self._workers:
            try:
                self._req_queue.put({"cmd": "stop"}, timeout=1.0)
            except Exception:
                pass
        for p in self._workers:
            try:
                p.join(timeout=3)
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=2)
                if p.is_alive():
                    p.kill()
                    p.join(timeout=1)
            except Exception:
                pass
        self._workers = []
        if self._drain_thread is not None:
            try:
                self._drain_thread.join(timeout=2)
            except Exception:
                pass
            self._drain_thread = None
        for channel in (self._req_queue, self._resp_queue):
            try:
                channel.cancel_join_thread()
            except Exception:
                pass
            try:
                channel.close()
            except Exception:
                pass
        logger.info("InferenceProcessPool 已停止")


def _algorithm_to_dict(a):
    labels = a.labels
    if isinstance(labels, str):
        try:
            labels = json.loads(labels)
        except Exception:
            labels = []
    return {
        "id": a.id,
        "name": a.name,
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


def get_inference_pool(num_workers=None):
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            n = num_workers
            if n is None:
                try:
                    from app.utils.GlobalUtils import g_config
                    n = int(getattr(g_config, "analysisInferenceWorkers", 1))
                except Exception:
                    n = 1
            _POOL = InferenceProcessPool(num_workers=n)
            _POOL.start()
        return _POOL


def shutdown_inference_pool():
    global _POOL
    with _POOL_LOCK:
        if _POOL:
            _POOL.stop()
            _POOL = None
