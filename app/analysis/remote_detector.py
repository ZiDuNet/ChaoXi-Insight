"""Submit one camera frame and collect independently reported model outcomes."""
import os
import queue
from multiprocessing.shared_memory import SharedMemory
import threading
import time
import uuid
from pathlib import Path

# 同一 resp_queue 只能有一个 drain 线程，否则多 RemoteDetector 会抢响应导致丢包
_drainers = {}
_drainers_lock = threading.Lock()

# 每路摄像头复用少量共享内存槽位。旧实现每帧 create/fallocate/unlink，
# 50 路 5FPS 时每秒会产生 250 次系统调用和页表操作，而且高峰期会让
# /dev/shm 抖动。槽位由 worker 复制帧后显式释放；没有收到释放消息时
# 按租约超时回收，避免 worker 崩溃后永久占住槽位。
_frame_pools = {}
_frame_pools_lock = threading.Lock()
_FRAME_RING_SLOTS = max(1, int(os.environ.get("CHAOXI_FRAME_RING_SLOTS", "3")))
_FRAME_RING_LEASE_SEC = max(5.0, float(os.environ.get("CHAOXI_FRAME_RING_LEASE_SEC", "20")))
_FRAME_STATS = {
    "ring_hits": 0,
    "ring_alloc": 0,
    "ring_busy": 0,
    "ephemeral": 0,
    "jpeg": 0,
    "released": 0,
    "lease_expired": 0,
}
_FRAME_STATS_BY_STREAM = {}
_FRAME_STATS_LOCK = threading.Lock()


def _stat(name, amount=1, stream_id=None):
    with _FRAME_STATS_LOCK:
        _FRAME_STATS[name] = _FRAME_STATS.get(name, 0) + amount
        if stream_id is not None:
            stats = _FRAME_STATS_BY_STREAM.setdefault(str(stream_id), {})
            stats[name] = stats.get(name, 0) + amount


def frame_transport_stats(stream_id=None):
    with _FRAME_STATS_LOCK:
        if stream_id is None:
            return dict(_FRAME_STATS)
        stats = dict(_FRAME_STATS)
        stats.update(_FRAME_STATS_BY_STREAM.get(str(stream_id), {}))
        return stats


class _FramePool(object):
    """Fixed shared-memory slots for one camera resolution."""

    def __init__(self, key, shape):
        import numpy as np

        self.key = key
        self.shape = tuple(int(v) for v in shape)
        self.nbytes = int(np.prod(self.shape))
        self.slots = []
        prefix = "chaoxi-ring-%d-%s" % (os.getpid(), key[1])
        for index in range(_FRAME_RING_SLOTS):
            name = "%s-%d-%s" % (prefix, index, uuid.uuid4().hex[:8])
            memory = SharedMemory(name=name, create=True, size=self.nbytes)
            if os.name != "nt":
                try:
                    with open(os.path.join("/dev/shm", memory.name), "r+b") as allocation:
                        os.posix_fallocate(allocation.fileno(), 0, self.nbytes)
                except OSError:
                    pass
            self.slots.append({
                "memory": memory,
                "name": memory.name,
                "in_use": False,
                "req_id": None,
                "refs": 0,
                "expires_at": 0.0,
            })
        _stat("ring_alloc", len(self.slots), stream_id=key[1])

    def acquire(self, req_id):
        now = time.monotonic()
        with _frame_pools_lock:
            for slot in self.slots:
                if slot["in_use"] and slot["expires_at"] <= now:
                    slot["in_use"] = False
                    slot["req_id"] = None
                    slot["refs"] = 0
                    _stat("lease_expired", stream_id=self.key[1])
                if not slot["in_use"]:
                    slot["in_use"] = True
                    slot["req_id"] = req_id
                    slot["refs"] = 0
                    slot["expires_at"] = now + _FRAME_RING_LEASE_SEC
                    _stat("ring_hits", stream_id=self.key[1])
                    return slot
        _stat("ring_busy", stream_id=self.key[1])
        return None

    def release(self, req_id, refs=None):
        """Return ``True`` once every worker task has copied the frame."""
        with _frame_pools_lock:
            for slot in self.slots:
                if slot.get("req_id") != req_id:
                    continue
                if refs is not None and slot["refs"] <= 0:
                    try:
                        slot["refs"] = max(1, int(refs))
                    except (TypeError, ValueError):
                        slot["refs"] = 1
                if slot["refs"] > 0:
                    slot["refs"] -= 1
                if slot["refs"] <= 0:
                    slot["in_use"] = False
                    slot["req_id"] = None
                    slot["refs"] = 0
                    _stat("released", stream_id=self.key[1])
                    return True
                return False
        return True

    def close(self):
        for slot in self.slots:
            try:
                slot["memory"].close()
            except Exception:
                pass
            try:
                slot["memory"].unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass
        self.slots = []


def _get_frame_pool(stream_id, shape):
    key = (os.getpid(), str(stream_id))
    with _frame_pools_lock:
        pool = _frame_pools.get(key)
        if pool is not None and pool.shape != tuple(int(v) for v in shape):
            pool.close()
            _frame_pools.pop(key, None)
            pool = None
        if pool is None:
            try:
                pool = _FramePool(key, shape)
            except (OSError, ValueError):
                pool = None
            if pool is not None:
                _frame_pools[key] = pool
        return pool


def close_frame_pools(stream_id=None):
    """Unlink ring segments owned by this process (optionally one camera)."""
    with _frame_pools_lock:
        keys = list(_frame_pools)
        for key in keys:
            if stream_id is not None and str(key[1]) != str(stream_id):
                continue
            pool = _frame_pools.pop(key, None)
            if pool is not None:
                pool.close()


def reap_frame_segments(owner_pid):
    if os.name != "posix" or not owner_pid:
        return
    for pattern in ("chaoxi-frame-%d-*" % owner_pid, "chaoxi-ring-%d-*" % owner_pid):
        for path in Path("/dev/shm").glob(pattern):
            try:
                memory = SharedMemory(name=path.name)
            except OSError:
                continue
            try:
                memory.unlink()
            except FileNotFoundError:
                pass
            finally:
                memory.close()


class _SharedResponseDrainer(object):
    def __init__(self, resp_queue):
        self._resp_q = resp_queue
        self._pending = {}
        self._releases = {}
        self._lock = threading.Lock()
        self._thread = None
        self._closed = threading.Event()

    def ensure_started(self):
        with self._lock:
            if self._closed.is_set():
                return False
            if self._thread is not None:
                return True
            self._thread = threading.Thread(
                target=self._loop, name="remote-det-drain-%s" % id(self._resp_q), daemon=True,
            )
            self._thread.start()
            return True

    def close(self):
        with self._lock:
            self._closed.set()
            for item in self._pending.values():
                item["status"] = "unavailable"
                item["event"].set()
            self._releases.clear()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=1)

    def register(self, req_id, model_ids, deadline, streaming=False, release=None):
        evt = {"event": threading.Event(), "remaining": set(model_ids), "results": {},
               "status": "timeout", "deadline": deadline, "streaming": streaming}
        with self._lock:
            if self._closed.is_set():
                return None
            self._pending[req_id] = evt
            if release is not None:
                self._releases[req_id] = (release, time.monotonic() + _FRAME_RING_LEASE_SEC + 5.0)
        return evt

    def finish(self, req_id):
        with self._lock:
            return self._pending.pop(req_id, None)

    def discard(self, req_id):
        with self._lock:
            self._pending.pop(req_id, None)
            self._releases.pop(req_id, None)

    def _prune_releases_locked(self):
        now = time.monotonic()
        for req_id in [key for key, (_, expires_at) in self._releases.items()
                       if expires_at <= now]:
            self._releases.pop(req_id, None)

    def collect(self, item, seen):
        with self._lock:
            item["event"].clear()
            results = {key: result for key, result in item["results"].items() if key not in seen}
            done = not item["remaining"] or item["status"] != "timeout"
        return results, done

    def _loop(self):
        while not self._closed.is_set():
            try:
                msg = self._resp_q.get(timeout=0.2)
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError):
                self.close()
                break
            if not msg:
                continue
            req_id = msg.get("req_id")
            if msg.get("frame_released"):
                with self._lock:
                    entry = self._releases.get(req_id)
                    release = entry[0] if entry else None
                if release is not None:
                    try:
                        done = release(msg.get("frame_refs"))
                    except Exception:
                        done = True
                    if done:
                        with self._lock:
                            self._releases.pop(req_id, None)
                continue
            with self._lock:
                self._prune_releases_locked()
                item = self._pending.get(req_id)
                if not item or time.monotonic() >= item["deadline"]:
                    continue
                if not msg.get("ok"):
                    status = msg.get("status", "inference_error")
                    failed_models = msg.get("failed_models")
                    if failed_models is None:
                        item["status"] = status
                        item["event"].set()
                    else:
                        for model_id in item["remaining"].intersection(failed_models):
                            item["results"][model_id] = {"status": status}
                            item["remaining"].remove(model_id)
                        if item["streaming"] or not item["remaining"]:
                            item["event"].set()
                elif msg.get("model_id") in item["remaining"]:
                    model_id = msg["model_id"]
                    item["results"][model_id] = msg["outcome"]
                    item["remaining"].remove(model_id)
                    if item["streaming"] or not item["remaining"]:
                        item["event"].set()


def _get_drainer(resp_queue):
    key = id(resp_queue)
    with _drainers_lock:
        drainer = _drainers.get(key)
        if drainer is None:
            drainer = _SharedResponseDrainer(resp_queue)
            _drainers[key] = drainer
        return drainer


class RemoteDetector(object):
    ENGINE_NAME = "remote_pool"

    def __init__(self, algorithm_spec, req_queue, resp_queue, timeout=2.0, stream_id=0, transport="jpeg"):
        self._spec = algorithm_spec
        self._req_q = req_queue
        self._resp_q = resp_queue
        self._timeout = timeout
        self._stream_id = stream_id
        self._transport = transport
        self._drainer = _get_drainer(resp_queue)

    def ready(self):
        return self._req_q is not None and self._resp_q is not None

    @property
    def algorithm_id(self):
        return self._spec.get("id", 0)

    def load(self):
        return True

    def close(self):
        with _drainers_lock:
            key = id(self._resp_q)
            if _drainers.get(key) is self._drainer:
                _drainers.pop(key)
        self._drainer.close()

    def detect(self, frame):
        result = self.detect_frame(frame, [self], time.monotonic())[self._spec.get("id", 0)]
        return result.get("detections", [])

    def detect_frame(self, frame, detectors, captured_at, on_result=None):
        specs = [detector._spec for detector in detectors]
        deadline = captured_at + self._timeout

        def failed(status):
            return {spec.get("id", 0): {"status": status} for spec in specs}

        if not self.ready():
            return failed("unavailable")
        if time.monotonic() >= deadline:
            return failed("expired")
        if not self._drainer.ensure_started():
            return failed("unavailable")
        try:
            orig_h, orig_w = frame.shape[:2]
            max_side = max(detector._max_side() for detector in detectors)
            send = self._resize(frame, max_side)
        except Exception:
            return failed("encode_error")

        req_id = str(uuid.uuid4())
        memory = None
        slot = None
        pool = None
        evt = None
        release_cb = None
        submitted = False
        notified = set()

        def publish(model_id, outcome):
            self._rescale_detections(outcome.get("detections"), orig_w, orig_h, send.shape[1], send.shape[0])
            notified.add(model_id)
            if on_result is not None:
                on_result(model_id, outcome)
        try:
            payload = {}
            if (self._transport == "shm" and send.dtype.name == "uint8" and 0 < send.nbytes <= 8 * 1024 * 1024
                    and (os.name == "nt" or hasattr(os, "posix_fallocate") and os.path.isdir("/dev/shm"))):
                try:
                    import numpy as np
                    pool = _get_frame_pool(self._stream_id, send.shape)
                    slot = pool.acquire(req_id) if pool is not None else None
                    if slot is not None:
                        np.ndarray(send.shape, dtype=send.dtype, buffer=slot["memory"].buf)[...] = send
                        payload["shared_frame"] = (slot["name"], send.shape)
                        release_cb = lambda refs=None, _pool=pool, _req=req_id: _pool.release(_req, refs)
                    else:
                        # 槽位暂时用满时仍走一次性共享内存，避免退回 JPEG。
                        memory = SharedMemory(name="chaoxi-frame-%d-%s" % (os.getpid(), uuid.uuid4().hex),
                                              create=True, size=send.nbytes)
                        if os.name != "nt":
                            with open(os.path.join("/dev/shm", memory.name), "r+b") as allocation:
                                os.posix_fallocate(allocation.fileno(), 0, send.nbytes)
                        np.ndarray(send.shape, dtype=send.dtype, buffer=memory.buf)[...] = send
                        payload["shared_frame"] = (memory.name, send.shape)
                        _stat("ephemeral", stream_id=self._stream_id)
                except OSError:
                    pass
            if not payload:
                import cv2
                try:
                    ok, buf = cv2.imencode(".jpg", send, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                except cv2.error:
                    return failed("encode_error")
                if not ok:
                    return failed("encode_error")
                payload["jpeg"] = buf.tobytes()
                _stat("jpeg", stream_id=self._stream_id)
            evt = self._drainer.register(req_id, (spec.get("id", 0) for spec in specs), deadline,
                                         streaming=on_result is not None, release=release_cb)
            if evt is None:
                return failed("unavailable")
            if time.monotonic() >= deadline:
                return failed("expired")
            try:
                self._req_q.put_nowait({"req_id": req_id, "stream_id": self._stream_id, "algorithms": specs,
                                       "deadline": deadline, "submitted_at": time.monotonic(), **payload})
                submitted = True
            except queue.Full:
                return failed("overloaded")
            except (OSError, ValueError):
                return failed("unavailable")
            if on_result is None:
                evt["event"].wait(timeout=max(0.0, deadline - time.monotonic()))
            else:
                while True:
                    evt["event"].wait(timeout=max(0.0, deadline - time.monotonic()))
                    available, done = self._drainer.collect(evt, notified)
                    for model_id, outcome in available.items():
                        publish(model_id, outcome)
                    if done or time.monotonic() >= deadline:
                        break
        finally:
            pending = self._drainer.finish(req_id) if submitted or evt is not None else None
            if not submitted:
                self._drainer.discard(req_id)
            if slot is not None and not submitted and pool is not None:
                pool.release(req_id, 1)
            if memory is not None:
                memory.close()
                try:
                    memory.unlink()
                except FileNotFoundError:
                    pass

        if pending is None:
            return failed("unavailable")
        results = failed(pending["status"])
        for model_id, outcome in pending["results"].items():
            results[model_id] = outcome
            if model_id not in notified:
                publish(model_id, outcome)
        return results

    @staticmethod
    def _rescale_detections(detections, orig_w, orig_h, sent_w, sent_h):
        """若发送前做过降采样，把检测坐标从小图空间还原回原图空间。

        否则框坐标会落在缩放图坐标系，画到原图快照上时位置偏左上、尺寸偏小，
        导致报警管理图片中识别框位置异常。
        """
        if not detections or sent_w <= 0 or sent_h <= 0:
            return
        if sent_w == orig_w and sent_h == orig_h:
            return
        sx = float(orig_w) / float(sent_w)
        sy = float(orig_h) / float(sent_h)
        for d in detections:
            if not isinstance(d, dict):
                continue
            b = d.get("box")
            if b and len(b) == 4:
                try:
                    d["box"] = [int(round(float(b[0]) * sx)), int(round(float(b[1]) * sy)),
                                int(round(float(b[2]) * sx)), int(round(float(b[3]) * sy))]
                except Exception:
                    pass
            kp = d.get("keypoints")
            if isinstance(kp, list):
                fixed = []
                for p in kp:
                    try:
                        if len(p) >= 3:
                            fixed.append([float(p[0]) * sx, float(p[1]) * sy, float(p[2])])
                        elif len(p) == 2:
                            fixed.append([float(p[0]) * sx, float(p[1]) * sy])
                        else:
                            fixed.append(p)
                    except Exception:
                        fixed.append(p)
                d["keypoints"] = fixed
            poly = d.get("mask_polygon")
            if isinstance(poly, list):
                fixed = []
                for p in poly:
                    try:
                        fixed.append([float(p[0]) * sx, float(p[1]) * sy])
                    except Exception:
                        fixed.append(p)
                d["mask_polygon"] = fixed

    def _max_side(self):
        # YOLO/ONNX 的前处理会把输入 letterbox 到模型尺寸，送 2 倍尺寸只会
        # 增加解码、共享内存拷贝和 resize 成本，不会提升精度。按模型长边
        # 传输即可；多模型同帧时取最大长边。
        return max(320, int(self._spec.get("input_width") or 640),
                   int(self._spec.get("input_height") or 640))

    @staticmethod
    def _resize(frame, max_side):
        import cv2
        height, width = frame.shape[:2]
        longest = max(height, width)
        if longest <= max_side:
            return frame
        scale = max_side / longest
        return cv2.resize(frame, (max(1, int(width * scale)), max(1, int(height * scale))),
                          interpolation=cv2.INTER_AREA)
