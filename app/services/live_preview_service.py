"""Bounded on-demand live preview inference.

The browser plays the original ZLMediaKit stream. This service only samples a
few frames per second, runs the selected detector, and returns normalized
boxes for the browser to draw. Preview sessions are intentionally short-lived
and globally capped so a test page can never consume the capacity reserved for
continuous camera analysis.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from uuid import uuid4

from app.analysis.ffmpeg_frames import build_frame_source
from app.analysis.manager import AnalysisManager
from app.services.preview_publisher import PreviewRtmpPublisher, probe_encoder_or_none

logger = logging.getLogger("services.live_preview")

DEFAULT_MAX_SESSIONS = 2
DEFAULT_MAX_PER_USER = 1
DEFAULT_MAX_FPS = 25
DEFAULT_DURATION_SECONDS = 300
DEFAULT_MAX_DURATION_SECONDS = 1800
DEFAULT_IDLE_TIMEOUT_SECONDS = 75
PREVIEW_INFERENCE_TIMEOUT = 8.0
PREVIEW_JPEG_QUALITY = 78
DEFAULT_DETECT_FPS = 25
PREVIEW_BITRATE_KBPS = 2000
_LABEL_FONT_CANDIDATES = (
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "static", "fonts", "tsimhei.ttf"),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)
_LABEL_FONT = None
_LABEL_FONT_LOCK = threading.Lock()
_LABEL_CHIPS = {}
_LABEL_CHIPS_LOCK = threading.Lock()
_OVERLAY_COLORS = (
    (71, 197, 34), (248, 189, 56), (11, 158, 245), (214, 114, 244),
    (122, 139, 250), (133, 113, 251), (191, 218, 45), (81, 165, 96),
)


def _env_int(name, default, minimum=1, maximum=100000):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def algorithm_spec(model):
    """Build the detector payload understood by the shared inference pool."""
    labels = model.labels
    if isinstance(labels, str):
        try:
            labels = json.loads(labels)
        except (TypeError, ValueError):
            labels = []
    digest = None
    try:
        if model.active_revision:
            from app.models import ModelRevision
            revision = ModelRevision.objects.filter(
                pk=model.active_revision, algorithm_id=model.pk,
            ).first()
            if revision and revision.payload.get("model_file") == model.model_file:
                digest = revision.checksums.get("model")
    except Exception:
        digest = None
    return {
        "id": model.pk,
        "name": model.name,
        "revision": model.active_revision,
        "artifact_digest": digest,
        "inference_engine": model.inference_engine,
        "model_file": model.model_file,
        "labels": labels or [],
        "input_width": model.input_width,
        "input_height": model.input_height,
        "conf_threshold": model.conf_threshold,
        "iou_threshold": model.iou_threshold,
        "algorithm_type": model.algorithm_type,
        "task_type": getattr(model, "task_type", "detect"),
        "device": getattr(model, "device", "cpu"),
    }


def normalize_detections(detections, width, height):
    """Normalize engine coordinates so the overlay is independent of resolution."""
    if not detections or width <= 0 or height <= 0:
        return []
    result = []
    for item in detections:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not box or len(box) != 4:
            continue
        try:
            x1, y1, x2, y2 = [float(value) for value in box]
        except (TypeError, ValueError):
            continue
        if x2 <= x1 or y2 <= y1:
            continue
        entry = {
            "label": str(item.get("label") or ""),
            "score": round(float(item.get("score") or 0.0), 4),
            "box": [
                round(max(0.0, min(1.0, x1 / width)), 5),
                round(max(0.0, min(1.0, y1 / height)), 5),
                round(max(0.0, min(1.0, x2 / width)), 5),
                round(max(0.0, min(1.0, y2 / height)), 5),
            ],
        }
        if item.get("track_id") is not None:
            entry["track_id"] = item.get("track_id")
        polygon = item.get("mask_polygon")
        if isinstance(polygon, list):
            points = []
            for point in polygon:
                try:
                    if len(point) >= 2:
                        points.append([
                            round(max(0.0, min(1.0, float(point[0]) / width)), 5),
                            round(max(0.0, min(1.0, float(point[1]) / height)), 5),
                        ])
                except (TypeError, ValueError, IndexError):
                    continue
            if len(points) >= 3:
                entry["mask"] = points
        keypoints = item.get("keypoints")
        if isinstance(keypoints, list):
            points = []
            for point in keypoints:
                try:
                    if len(point) >= 3:
                        points.append([
                            round(max(0.0, min(1.0, float(point[0]) / width)), 5),
                            round(max(0.0, min(1.0, float(point[1]) / height)), 5),
                            round(float(point[2]), 4),
                        ])
                except (TypeError, ValueError, IndexError):
                    continue
            if points:
                entry["keypoints"] = points
        result.append(entry)
    return result


def _label_color(label):
    score = 0
    for char in str(label or ""):
        score = (score * 31 + ord(char)) & 0x7FFFFFFF
    return _OVERLAY_COLORS[score % len(_OVERLAY_COLORS)]


def _label_font():
    """Find a CJK-capable TTF once; cv2's Hershey fonts render CJK as '?'.

    Deployments vary, so the bundled font is preferred and a missing font is
    not fatal: the caller falls back to OpenCV's built-in plain text.
    """
    global _LABEL_FONT
    if _LABEL_FONT is False:
        return None
    if _LABEL_FONT is not None:
        return _LABEL_FONT
    with _LABEL_FONT_LOCK:
        if _LABEL_FONT is not None:
            return _LABEL_FONT or None
        try:
            from PIL import ImageFont
            for path in _LABEL_FONT_CANDIDATES:
                if not os.path.isfile(path):
                    continue
                try:
                    _LABEL_FONT = ImageFont.truetype(path, 22)
                    return _LABEL_FONT
                except Exception:
                    continue
            _LABEL_FONT = False
        except Exception:
            _LABEL_FONT = False
    return _LABEL_FONT or None


def annotate_frame(frame, detections):
    """Draw the detection result onto the very frame it was computed from.

    The browser receives the annotated frame itself, so boxes can never lead or
    trail the picture.  The frame is modified in place: callers own the decoded
    image and never reuse it after handing it to preview.
    """
    if frame is None or not getattr(frame, "shape", None):
        return frame
    import cv2

    height, width = frame.shape[:2]
    if width <= 0 or height <= 0:
        return frame
    thickness = max(2, int(round(min(width, height) / 320.0)))
    font_scale = max(0.42, min(0.9, width / 1280.0))
    text_thickness = max(1, thickness - 1)
    for item in detections or []:
        box = item.get("box") or []
        if len(box) != 4:
            continue
        x1 = int(round(box[0] * width))
        y1 = int(round(box[1] * height))
        x2 = int(round(box[2] * width))
        y2 = int(round(box[3] * height))
        if x2 - x1 < 1 or y2 - y1 < 1:
            continue
        color = _label_color(item.get("label"))
        if item.get("mask"):
            import numpy as np
            points = np.array(
                [[int(round(point[0] * width)), int(round(point[1] * height))]
                 for point in item["mask"] if len(point) >= 2],
                dtype=np.int32,
            )
            if len(points) >= 3:
                overlay = frame.copy()
                cv2.fillPoly(overlay, [points], color)
                cv2.addWeighted(overlay, 0.22, frame, 0.78, 0, frame)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, thickness, cv2.LINE_AA)
        label = str(item.get("label") or "object")
        text = "%s %d%%" % (label, int(round(float(item.get("score") or 0.0) * 100)))
        _draw_label(frame, text, x1, y1, color, font_scale)
        for point in item.get("keypoints") or []:
            if len(point) < 2:
                continue
            cv2.circle(
                frame,
                (int(round(point[0] * width)), int(round(point[1] * height))),
                max(2, thickness), color, -1, cv2.LINE_AA,
            )
    return frame


def _draw_label(frame, text, x1, y1, color, font_scale):
    """Draw a filled label chip using a CJK font when one is available."""
    import cv2
    import numpy as np

    height, width = frame.shape[:2]
    chip = _label_chip(text, color)
    if chip is not None:
        box_height, box_width = chip.shape[:2]
        label_y = y1 - box_height - 2 if y1 - box_height - 2 >= 0 else y1 + 1
        label_x = min(max(0, x1), max(0, width - box_width))
        label_y = min(max(0, label_y), max(0, height - box_height))
        region = frame[label_y:label_y + box_height, label_x:label_x + box_width]
        if region.shape[:2] == chip.shape[:2]:
            # Alpha-free chip: only the ROI is touched, never the whole frame.
            region[:, :, 0] = chip[:, :, 0]
            region[:, :, 1] = chip[:, :, 1]
            region[:, :, 2] = chip[:, :, 2]
            return
    (text_width, text_height), baseline = cv2.getTextSize(
        text, cv2.FONT_HERSHEY_SIMPLEX, font_scale, 1,
    )
    label_y = y1 - text_height - baseline - 6
    if label_y < 0:
        label_y = y1 + 2
    cv2.rectangle(
        frame, (x1, label_y),
        (x1 + text_width + 8, label_y + text_height + baseline + 6),
        color, -1,
    )
    cv2.putText(
        frame, text, (x1 + 4, label_y + text_height + 3),
        cv2.FONT_HERSHEY_SIMPLEX, font_scale, (255, 255, 255), 1, cv2.LINE_AA,
    )


def _label_chip(text, color):
    """Render each distinct label once, then stamp it as a small BGR image."""
    key = (text, tuple(color))
    cached = _LABEL_CHIPS.get(key)
    if cached is not None:
        return cached
    font = _label_font()
    if font is None:
        return None
    try:
        import numpy as np
        from PIL import Image, ImageDraw
        pil_font = font.font_variant(size=20) if hasattr(font, "font_variant") else font
        probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        left, top, right, bottom = probe.textbbox((0, 0), text, font=pil_font)
        box_width = max(1, right - left + 10)
        box_height = max(1, bottom - top + 8)
        image = Image.new("RGB", (box_width, box_height), tuple(color))
        ImageDraw.Draw(image).text(
            (4 - left, 3 - top), text, font=pil_font, fill=(255, 255, 255),
        )
        chip = np.asarray(image)[:, :, ::-1].copy()
    except Exception:
        return None
    with _LABEL_CHIPS_LOCK:
        if len(_LABEL_CHIPS) > 512:
            _LABEL_CHIPS.clear()
        _LABEL_CHIPS[key] = chip
    return chip


class LivePreviewManager:
    """One singleton owns all volatile preview sessions in this web process."""

    def __init__(self, max_sessions=None, max_per_user=None, max_duration=None,
                 source_factory=None, detect_fn=None, clock=None, sleep=None,
                 publish_h264=None, idle_timeout=None):
        self.max_sessions = max_sessions or _env_int(
            "CHAOXI_PREVIEW_MAX_SESSIONS", DEFAULT_MAX_SESSIONS, 1, 8,
        )
        self.max_per_user = max_per_user or _env_int(
            "CHAOXI_PREVIEW_MAX_PER_USER", DEFAULT_MAX_PER_USER, 1, 4,
        )
        self.max_duration = max_duration or _env_int(
            "CHAOXI_PREVIEW_MAX_SECONDS", DEFAULT_MAX_DURATION_SECONDS, 10, 7200,
        )
        self.idle_timeout = idle_timeout or _env_int(
            "CHAOXI_PREVIEW_IDLE_TIMEOUT_SEC", DEFAULT_IDLE_TIMEOUT_SECONDS, 15, 600,
        )
        self._sessions = {}
        self._lock = threading.RLock()
        self._source_factory = source_factory or build_frame_source
        # Tests and callers that inject a fake frame source do not want a real
        # RTMP publisher; production always uses the real builder.
        self._publish_h264 = (bool(publish_h264) if publish_h264 is not None
                              else source_factory is None)
        self._custom_detect = detect_fn is not None
        self._detect_fn = detect_fn or self._detect_with_pool
        self._clock = clock or time.time
        self._monotonic = time.monotonic
        self._sleep = sleep or time.sleep
        self._cleaner = None
        self._local_pool_used = False

    def _ensure_cleaner(self):
        if self._cleaner is not None and self._cleaner.is_alive():
            return
        self._cleaner = threading.Thread(
            target=self._cleanup_loop, name="preview-cleaner", daemon=True,
        )
        self._cleaner.start()

    def _cleanup_loop(self):
        while True:
            self._sleep(5)
            try:
                self.prune()
            except Exception:
                logger.exception("预览会话清理失败")

    def _public(self, session):
        now = self._clock()
        with session["lock"]:
            remaining = max(0, int(math.ceil(session["expires_at"] - now)))
            result = {
                "session_id": session["id"],
                "stream_id": session["stream_id"],
                "stream_name": session["stream_name"],
                "algorithm_id": session["spec"].get("id"),
                "algorithm_name": session["spec"].get("name"),
                "task_type": session["spec"].get("task_type"),
                "device": session["spec"].get("device"),
                "status": session["status"],
                "message": session["message"],
                "fps": session["fps"],
                "detect_fps": self._detect_fps(session["fps"]),
                "stream_fps": session["stream_fps"],
                "width": session["width"],
                "height": session["height"],
                "seq": session["seq"],
                "stream_seq": session.get("jpeg_seq", 0),
                "detections": list(session["detections"]),
                "inference_ms": session["inference_ms"],
                "age_ms": int(max(0, now - session["last_result_at"]) * 1000)
                if session["last_result_at"] else None,
                "detection_count": len(session["detections"]),
                "decoder": dict(session.get("decoder") or {}),
                "publish": dict(session.get("publish") or {}),
                "inference_source": session.get("inference_source") or "",
                "inference_status": session.get("inference_status") or "",
                "expires_at": session["expires_at"],
                "expires_in": remaining,
            }
        return result

    def start(self, user_id, stream, spec, fps=2, duration=DEFAULT_DURATION_SECONDS):
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            raise ValueError("登录状态无效")
        if user_id <= 0:
            raise ValueError("请登录后使用实时预览")
        fps = max(1, min(DEFAULT_MAX_FPS, int(fps or 2)))
        duration = max(5, min(self.max_duration, int(duration or DEFAULT_DURATION_SECONDS)))
        self._ensure_cleaner()
        self.prune()
        with self._lock:
            active = [item for item in self._sessions.values()
                      if item["status"] not in ("stopped", "error")]
            if len(active) >= self.max_sessions:
                raise ValueError("实时预览并发已达上限，请停止其它预览后再试")
            if any(item["user_id"] == user_id for item in active):
                raise ValueError("同一账号同时只能开启 1 路实时预览")
            rtsp_url = AnalysisManager.build_rtsp_url(stream)
            if not rtsp_url:
                raise ValueError("无法生成预览视频流地址")
            session_id = uuid4().hex
            options = {"mode": stream.analysis_decoder or "auto",
                       "max_side": self._preview_max_side(),
                       "ffmpeg": None, "vaapi_device": None}
            try:
                from app.utils.GlobalUtils import g_config
                options["ffmpeg"] = g_config.ffmpeg
                options["vaapi_device"] = g_config.analysisVaapiDevice
            except Exception:
                pass
            publish_app = "preview"
            publish_name = "pv%d%s" % (stream.pk, session_id[:10])
            if self._publish_h264:
                encoder = probe_encoder_or_none(
                    options.get("ffmpeg"), options.get("vaapi_device"))
            else:
                encoder = {"kind": "none", "name": "", "reason": "当前会话未启用 H.264"}
            h264_enabled = self._publish_h264 and str(
                os.environ.get("CHAOXI_PREVIEW_H264", "1")).lower() not in (
                    "0", "false", "no", "off")
            rtmp_port = 10935
            try:
                from app.utils.GlobalUtils import g_config
                rtmp_port = int(getattr(g_config, "mediaPreviewRtmpPort", 0)
                                or getattr(g_config, "mediaRtmpPort", 10935) or 10935)
            except Exception:
                rtmp_port = 10935
            publish_mode = "h264" if h264_enabled and encoder.get("kind") not in (
                "", None, "none") else "mjpeg"
            publish_url = "rtmp://127.0.0.1:%d/%s/%s" % (
                rtmp_port, publish_app, publish_name)
            use_shared = self._shared_pool_available()
            session = {
                "id": session_id,
                "user_id": user_id,
                "stream_id": stream.pk,
                "stream_name": stream.nickname or stream.name or stream.code,
                "spec": dict(spec),
                "fps": fps,
                "stream_fps": self._stream_fps(fps),
                "rtsp_url": rtsp_url,
                "source_options": options,
                "started_at": self._clock(),
                "last_seen_at": self._clock(),
                "expires_at": self._clock() + duration,
                "status": "starting",
                "message": "正在建立预览视频流",
                "width": 0,
                "height": 0,
                "seq": 0,
                "detections": [],
                "latest_jpeg": None,
                "jpeg_seq": 0,
                "frame_event": threading.Event(),
                "inference_ms": 0,
                "last_result_at": 0,
                "decoder": {},
                "publish": {
                    "mode": publish_mode,
                    "app": publish_app,
                    "name": publish_name,
                    "url": publish_url if publish_mode == "h264" else "",
                    "encoder": encoder.get("kind") if publish_mode == "h264" else "mjpeg",
                    "encoder_name": encoder.get("name") if publish_mode == "h264" else "",
                    "reason": encoder.get("reason") if publish_mode == "mjpeg" else "",
                    "ready": False,
                    "error": "",
                    "bitrate_kbps": PREVIEW_BITRATE_KBPS,
                },
                "encoder_spec": encoder,
                "use_shared_pool": use_shared,
                "inference_source": "shared" if use_shared else "local",
                "inference_status": "",
                "shared_failures": 0,
                "shared_pause_until": 0.0,
                "finished_at": 0,
                "stop_event": threading.Event(),
                "lock": threading.RLock(),
            }
            self._sessions[session_id] = session
            thread = threading.Thread(
                target=self._run_session, args=(session,),
                name="preview-%s" % session_id[:8], daemon=True,
            )
            session["thread"] = thread
            thread.start()
            return self._public(session)

    def poll(self, user_id, session_id):
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return None
        self.prune()
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None or session["user_id"] != user_id:
            return None
        session["last_seen_at"] = self._clock()
        result = self._public(session)
        if result["status"] in ("stopped", "error") and result["expires_in"] <= 0:
            self._remove(session_id)
        return result

    def stop(self, user_id, session_id):
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None or session["user_id"] != user_id:
            return False
        session["stop_event"].set()
        with session["lock"]:
            session["status"] = "stopped"
            session["message"] = "预览已停止"
            session["finished_at"] = self._clock()
        return True

    def set_publish_mode(self, session_id, mode, reason=""):
        """Switch a live session between ``h264`` and ``mjpeg`` output."""
        mode = "h264" if mode == "h264" else "mjpeg"
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None:
            return False
        with session["lock"]:
            publish = session["publish"]
            publish["mode"] = mode
            if reason:
                publish["reason"] = reason
            if mode == "mjpeg":
                publish["ready"] = False
                publish["url"] = ""
                publish["encoder"] = "mjpeg"
        return True

    def stop_all(self):
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session["stop_event"].set()
            with session["lock"]:
                session["status"] = "stopped"
                session["message"] = "预览已停止"
                session["finished_at"] = self._clock()
        self._shutdown_pool_if_idle()

    def prune(self):
        now = self._clock()
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            status = session["status"]
            finished = status in ("stopped", "error")
            if finished:
                if now - (session.get("finished_at") or now) >= 10:
                    self._remove(session["id"])
                continue
            if session["expires_at"] <= now:
                session["stop_event"].set()
                with session["lock"]:
                    session["status"] = "stopped"
                    session["message"] = "预览已到时长上限，自动结束"
                    session["finished_at"] = now
                continue
            last_seen = float(session.get("last_seen_at") or session["started_at"])
            if now - last_seen <= self.idle_timeout:
                continue
            # The tab was closed, crashed, or lost the network without sending
            # /openPreviewStop.  Release the decoder, inference request and
            # RTMP publisher now instead of leaving a ghost preview running.
            session["stop_event"].set()
            with session["lock"]:
                session["status"] = "stopped"
                session["message"] = "浏览器已断开，预览已自动结束"
                session["finished_at"] = now
            logger.info("预览会话超时未心跳，自动结束 session=%s stream=%s idle=%.0fs",
                        session["id"][:8], session["stream_name"], now - last_seen)

    def _remove(self, session_id):
        with self._lock:
            self._sessions.pop(str(session_id), None)
        self._shutdown_pool_if_idle()

    def _shutdown_pool_if_idle(self):
        """Release the preview inference process once no session is active.

        The preview pool is separate from the camera analysis dispatcher.  It
        loads a full PyTorch/ONNX + CUDA runtime, so leaving it resident after
        a closed preview costs 1-2 GB until the web process restarts.
        """
        with self._lock:
            active = any(session["status"] not in ("stopped", "error")
                         for session in self._sessions.values())
        if active:
            return
        if not self._local_pool_used:
            return
        try:
            from app.analysis.inference_pool import shutdown_inference_pool
            shutdown_inference_pool()
            self._local_pool_used = False
        except Exception as exc:
            logger.warning("回收预览推理池失败: %s", type(exc).__name__)

    def _set_state(self, session, status, message=""):
        with session["lock"]:
            session["status"] = status
            if message:
                session["message"] = message

    @staticmethod
    def _preview_max_side():
        return _env_int("CHAOXI_PREVIEW_MAX_SIDE", 720, 320, 1920)

    @staticmethod
    def _shared_pool_available():
        """Reuse the analysis dispatcher instead of loading a second model copy.

        The preview pool used to be a private process per web worker; it cost
        1-2 GB of VRAM and several seconds of cold start for every preview.
        Reusing the already-resident models is strictly better when analysis
        is running.  Set ``CHAOXI_PREVIEW_SHARED_POOL=0`` (or the config key
        ``analysisPreviewSharedPool=false``) to keep the isolated pool.
        """
        if str(os.environ.get("CHAOXI_PREVIEW_SHARED_POOL", "1")).lower() in (
                "0", "false", "no", "off"):
            return False
        try:
            from app.utils.GlobalUtils import g_config
            if not bool(getattr(g_config, "analysisPreviewSharedPool", True)):
                return False
        except Exception:
            pass
        try:
            status = AnalysisManager().inference_status() or {}
            return int(status.get("workers_alive") or 0) > 0
        except Exception:
            return False

    @staticmethod
    def _detect_fps(requested):
        cap = _env_int("CHAOXI_PREVIEW_DETECT_FPS", DEFAULT_DETECT_FPS, 1, 30)
        return max(1, min(cap, int(requested or cap)))

    @staticmethod
    def _stream_fps(requested):
        """Decode the preview at source rate; the pipeline drops stale frames.

        FFmpeg's ``select`` filter can only pick whole source frames, so asking
        it for 15 fps from a 25 fps camera silently yields 12.5 fps.  Decoding
        every frame and keeping only the newest one gives smooth playback while
        inference still runs at its own, much lower, rate.
        """
        cap = _env_int("CHAOXI_PREVIEW_STREAM_FPS", 25, 2, 30)
        return max(2, cap)

    def jpeg_feed(self, user_id, session_id, boundary="frame"):
        """Yield annotated JPEG frames for an active preview session.

        The picture and the boxes come from one encoded frame, so the browser
        never has to guess how far behind the decoder is.
        """
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None or session["user_id"] != user_id:
            return
        last_seq = -1
        while True:
            session["frame_event"].wait(1.0)
            session["frame_event"].clear()
            with session["lock"]:
                payload = session.get("latest_jpeg")
                seq = session.get("jpeg_seq", 0)
                status = session["status"]
            if payload and seq != last_seq:
                last_seq = seq
                yield (
                    b"--" + boundary.encode("ascii") + b"\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n\r\n"
                    + payload + b"\r\n"
                )
            if status in ("stopped", "error"):
                break
            if self._clock() >= session["expires_at"]:
                break

    def _run_session(self, session):
        source = None
        holder = {
            "frame": None,
            "seq": 0,
            "cond": threading.Condition(),
        }
        decoder = None
        inference = None
        publisher = None
        try:
            source = self._source_factory(
                session["rtsp_url"], session["stream_fps"], session["source_options"],
            )
            self._update_decoder(session, source)
            self._set_state(session, "waiting_stream", "等待视频流就绪")
            decoder = threading.Thread(
                target=self._decode_loop,
                args=(session, source, holder),
                name="preview-decode-%s" % session["id"][:8], daemon=True,
            )
            decoder.start()
            # 推理与发帧必须分开：大模型单次推理可能几百毫秒甚至超时，
            # 串在发帧循环里会直接把画面拖慢到「1/推理耗时」帧率，首帧还要
            # 等模型加载完才出现。现在画面先出，检测结果追上后自动画框。
            inference = threading.Thread(
                target=self._inference_loop,
                args=(session, holder),
                name="preview-infer-%s" % session["id"][:8], daemon=True,
            )
            inference.start()
            publisher = threading.Thread(
                target=self._publish_loop,
                args=(session, holder),
                name="preview-publish-%s" % session["id"][:8], daemon=True,
            )
            publisher.start()
            while not session["stop_event"].is_set():
                if self._clock() >= session["expires_at"]:
                    break
                session["stop_event"].wait(0.5)
        except Exception as exc:
            logger.exception("预览会话异常: %s", type(exc).__name__)
            self._set_state(session, "error", "预览推理失败：%s" % type(exc).__name__)
        finally:
            session["stop_event"].set()
            for worker in (decoder, inference, publisher):
                if worker is not None:
                    worker.join(timeout=2.0)
            try:
                if source is not None:
                    source.close()
            except Exception:
                pass
            holder["frame"] = None
            with holder["cond"]:
                holder["cond"].notify_all()
            session["latest_jpeg"] = None
            with session["lock"]:
                if session["status"] not in ("error", "stopped"):
                    session["status"] = "stopped"
                    session["message"] = "预览已结束"
                session["finished_at"] = self._clock()
            logger.info("预览会话结束 session=%s stream=%s",
                        session["id"][:8], session["stream_name"])
            self._shutdown_pool_if_idle()

    def _decode_loop(self, session, source, holder):
        """Keep only the newest frame so inference can never build a backlog."""
        retry_delay = min(0.2, 1.0 / max(1, int(session["stream_fps"])))
        while not session["stop_event"].is_set():
            if self._clock() >= session["expires_at"]:
                break
            try:
                ok, frame = source.read()
            except Exception as exc:
                logger.warning("预览取帧失败: %s", type(exc).__name__)
                ok, frame = False, None
            if not ok or frame is None:
                self._set_state(session, "waiting_stream", "视频流暂不可用，正在重连")
                self._sleep(retry_delay)
                continue
            self._update_decoder(session, source)
            with holder["cond"]:
                holder["frame"] = frame
                holder["seq"] += 1
                holder["cond"].notify_all()

    def _inference_loop(self, session, holder):
        """只负责跑检测，绝不阻塞发帧；结果写入 session 供发帧线程读取。"""
        check_interval = 1.0 / max(4, min(30, int(session["stream_fps"])))
        detect_interval = 1.0 / self._detect_fps(session["fps"])
        last_seq = 0
        last_detect_at = 0.0
        while not session["stop_event"].is_set():
            if self._clock() >= session["expires_at"]:
                break
            with holder["cond"]:
                frame = holder["frame"]
                seq = holder["seq"]
                if seq == last_seq:
                    # Wake as soon as the decoder publishes a newer frame; a
                    # fixed sleep here silently halves the achievable rate.
                    holder["cond"].wait(check_interval)
                    frame = holder["frame"]
                    seq = holder["seq"]
            if frame is None:
                continue
            if seq == last_seq:
                continue
            last_seq = seq
            now = self._monotonic()
            if last_detect_at and now - last_detect_at < detect_interval:
                continue
            # 发帧线程会往原帧上画框，检测用副本，避免检测输入被同时改写。
            detect_frame = frame.copy()
            height, width = detect_frame.shape[:2]
            detect_started = now
            if self._custom_detect:
                detections = self._detect_fn(detect_frame, session["spec"])
            else:
                detections = self._detect_with_pool(detect_frame, session["spec"], session)
            elapsed_ms = int((self._monotonic() - detect_started) * 1000)
            last_detect_at = detect_started
            if detections is None:
                # The shared pool is busy with camera analysis.  Keep the last
                # boxes on screen instead of flashing "no targets".
                continue
            normalized = normalize_detections(detections, width, height)
            with session["lock"]:
                session["detections"] = normalized
                session["inference_ms"] = elapsed_ms
                session["last_result_at"] = self._clock()
            if session["status"] == "loading_model":
                self._set_state(session, "running", "")

    def _publish_loop(self, session, holder):
        """按视频流帧率出图。

        Preferred path: draw boxes, pipe the BGR frame into FFmpeg and publish
        H.264 to ZLMediaKit (1.5-3 Mbps).  Fallback: encode MJPEG for browsers
        or machines where no hardware/software H.264 encoder exists.  Detection
        runs on its own thread, so a slow model never stalls the picture.
        """
        last_seq = 0
        publish_interval = 1.0 / max(2, min(30, int(session["stream_fps"])))
        last_publish_at = 0.0
        publisher = None
        publisher_failures = 0
        try:
            while not session["stop_event"].is_set():
                if self._clock() >= session["expires_at"]:
                    break
                with holder["cond"]:
                    frame = holder["frame"]
                    seq = holder["seq"]
                    if seq == last_seq:
                        holder["cond"].wait(publish_interval)
                        frame = holder["frame"]
                        seq = holder["seq"]
                if frame is None or seq == last_seq:
                    continue
                last_seq = seq
                now = self._monotonic()
                if last_publish_at and now - last_publish_at < publish_interval:
                    continue
                last_publish_at = now
                height, width = frame.shape[:2]
                with session["lock"]:
                    detections = list(session["detections"])
                    elapsed_ms = session["inference_ms"]
                    has_result = bool(session["last_result_at"])
                annotate_frame(frame, detections)

                publish = session["publish"]
                mode = publish.get("mode") or "mjpeg"
                payload = None
                if mode == "h264":
                    if (publisher is None or publisher.width != int(width)
                            or publisher.height != int(height)):
                        if publisher is not None:
                            publisher.close()
                        publisher = PreviewRtmpPublisher(
                            publish["url"], width, height, session["stream_fps"],
                            session["encoder_spec"], PREVIEW_BITRATE_KBPS,
                        )
                    if publisher.write(frame):
                        if not publish.get("ready") or publish.get("error"):
                            publish["error"] = ""
                            logger.info("预览 H.264 推流就绪 session=%s encoder=%s %dx%d",
                                        session["id"][:8], publisher.kind, width, height)
                        publish["ready"] = True
                        publish["fps"] = session["stream_fps"]
                    else:
                        publisher_failures += 1
                        publish["error"] = publisher.error_summary()
                        publish["ready"] = False
                        try:
                            publisher.close()
                        except Exception:
                            pass
                        publisher = None
                        if publisher_failures >= 3:
                            publish["mode"] = "mjpeg"
                            publish["encoder"] = "mjpeg"
                            publish["reason"] = (
                                "H.264 编码不可用，已回退 MJPEG：%s"
                                % (publish.get("error") or "未知原因"))
                            logger.warning(
                                "预览 H.264 连续失败 %d 次，回退 MJPEG session=%s: %s",
                                publisher_failures, session["id"][:8], publish.get("error"))
                else:
                    payload = self._encode_jpeg(frame)

                with session["lock"]:
                    session["status"] = "running" if has_result else "loading_model"
                    session["message"] = "" if has_result else "正在加载检测模型，首次可能需要几秒"
                    session["width"] = int(width)
                    session["height"] = int(height)
                    session["seq"] += 1
                    session["inference_ms"] = elapsed_ms
                    if payload:
                        session["latest_jpeg"] = payload
                        session["jpeg_seq"] += 1
                session["frame_event"].set()
        finally:
            if publisher is not None:
                publisher.close()

    @staticmethod
    def _encode_jpeg(frame):
        try:
            import cv2
            ok, encoded = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), PREVIEW_JPEG_QUALITY],
            )
            return encoded.tobytes() if ok else None
        except Exception:
            return None

    @staticmethod
    def _update_decoder(session, source):
        try:
            health = source.health_snapshot()
        except Exception:
            return
        info = {
            key: health.get(key) for key in (
                "decoder_requested", "decoder_resolved", "decoder_active",
                "decoder_fallback", "decoder_error", "frame_transport",
            )
        }
        with session["lock"]:
            session["decoder"] = info

    def _detect_with_pool(self, frame, spec, session):
        if session.get("use_shared_pool"):
            return self._detect_shared(frame, spec, session)
        return self._detect_local(frame, spec)

    def _detect_shared(self, frame, spec, session):
        """Reuse the analysis dispatcher over the local runtime socket."""
        if self._monotonic() < float(session.get("shared_pause_until") or 0):
            return None
        try:
            import base64
            import cv2
            ok, encoded = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
            if not ok:
                return []
            payload = base64.b64encode(encoded.tobytes()).decode("ascii")
            result = AnalysisManager().preview_infer(
                payload, spec, timeout=PREVIEW_INFERENCE_TIMEOUT)
        except Exception as exc:
            session["shared_failures"] = int(session.get("shared_failures") or 0) + 1
            with session["lock"]:
                session["inference_source"] = "shared_error"
                session["inference_status"] = type(exc).__name__
            if session["shared_failures"] >= 3:
                session["use_shared_pool"] = False
                logger.warning("预览共享推理连续失败，切换到独立推理池 session=%s: %s",
                               session["id"][:8], exc)
            return []
        result = result or {}
        status = str(result.get("status") or "")
        with session["lock"]:
            session["inference_source"] = "shared"
            session["inference_status"] = status
        if status == "busy":
            # Camera analysis owns the pool right now; keep the last boxes and
            # try again on the next slot instead of adding queue pressure.
            session["shared_pause_until"] = self._monotonic() + 0.25
            return None
        if result.get("ok"):
            session["shared_failures"] = 0
            return result.get("detections") or []
        if status in ("shared_pool_unavailable", "queue_full", "timeout"):
            session["shared_failures"] = int(session.get("shared_failures") or 0) + 1
            if session["shared_failures"] >= 3:
                session["use_shared_pool"] = False
                logger.warning("预览共享推理不可用，切换到独立推理池 session=%s status=%s",
                               session["id"][:8], status)
        return []

    def _detect_local(self, frame, spec):
        from app.analysis.inference_pool import get_inference_pool
        import cv2

        ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        if not ok:
            return []
        pool = get_inference_pool(num_workers=1)
        self._local_pool_used = True
        return pool.detect_jpeg(encoded.tobytes(), spec, timeout=PREVIEW_INFERENCE_TIMEOUT)


_MANAGER = None
_MANAGER_LOCK = threading.Lock()


def get_preview_manager():
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = LivePreviewManager()
        return _MANAGER
