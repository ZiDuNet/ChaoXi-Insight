"""帧源：从 ZLMediaKit 输出的 RTSP 流取帧（纯 Python · OpenCV）"""
import logging
import math
import random
import time

logger = logging.getLogger("analysis.frames")

try:
    import cv2
    _CV2_AVAILABLE = True
except Exception as e:
    logger.warning("frames: OpenCV 未安装，取帧能力不可用: %s" % str(e))
    cv2 = None
    _CV2_AVAILABLE = False


class FrameSource(object):
    """从 RTSP URL 持续读取帧；失败时按间隔自动重连。"""

    HEALTH_CONNECTING = "connecting"
    HEALTH_OK = "ok"
    HEALTH_RECONNECTING = "reconnecting"
    HEALTH_DISCONNECTED = "disconnected"

    def __init__(self, rtsp_url, target_fps=5, reconnect_interval=3.0, max_side=0, requested_backend="opencv"):
        self.rtsp_url = rtsp_url
        self.target_fps = max(1, int(target_fps))
        self.reconnect_interval = max(1.0, float(reconnect_interval))
        self._cap = None
        self._src_fps = 25
        self._size = (0, 0)
        self._grabbed_count = 0
        self._frame_skip = 0
        self._closed = False
        self._health = self.HEALTH_CONNECTING
        self._last_ok_ts = 0.0
        self._last_reconnect_ts = float("-inf")
        self._reconnect_fail_count = 0
        self._reconnect_factor = random.uniform(0.9, 1.1)
        self._total_reconnects = 0
        self._max_side = max_side
        self._output_size = (0, 0)
        self._requested_backend = requested_backend

    def health_snapshot(self):
        stalled_sec = 0.0
        if self._last_ok_ts > 0:
            stalled_sec = max(0.0, time.time() - self._last_ok_ts)
        return {
            "stream_health": self._health,
            "last_frame_ts": self._last_ok_ts,
            "stalled_sec": round(stalled_sec, 1),
            "reconnect_fail_count": self._reconnect_fail_count,
            "total_reconnects": self._total_reconnects,
            "source_fps": self._src_fps if self._size != (0, 0) else None,
            "source_size": list(self._size),
            "source_grabbed_count": self._grabbed_count,
            "output_size": list(self._output_size),
            "decoder_requested": self._requested_backend,
            "decoder_active": "opencv" if self._health == self.HEALTH_OK else None,
            "decoder_fallback": "unsupported_platform" if self._requested_backend != "opencv" else None,
        }

    def open(self):
        if not _CV2_AVAILABLE:
            raise RuntimeError("OpenCV 不可用，无法取帧")
        if self._cap:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None
        self._cap = cv2.VideoCapture(self.rtsp_url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 3000,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000,
        ])
        if not self._cap or not self._cap.isOpened():
            self._health = self.HEALTH_DISCONNECTED
            raise RuntimeError("打开流失败")
        source_fps = float(self._cap.get(cv2.CAP_PROP_FPS))
        self._src_fps = source_fps if math.isfinite(source_fps) and source_fps > 0 else 25.0
        self._size = (int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        self._frame_skip = max(0, int(self._src_fps / self.target_fps) - 1)
        self._health = self.HEALTH_OK
        logger.info(
            "FrameSource.open() src_fps=%.1f target_fps=%d skip=%d",
            self._src_fps, self.target_fps, self._frame_skip,
        )
        return True

    def set_target_fps(self, fps):
        """Adjust frame delivery rate; the FFmpeg backend can still decode skipped source frames."""
        try:
            fps = max(1, int(math.ceil(float(fps))))
        except Exception:
            return
        if fps == self.target_fps:
            return
        self.target_fps = fps
        self._frame_skip = max(0, int(self._src_fps / self.target_fps) - 1)
        logger.info("FrameSource.set_target_fps(%d) skip=%d", self.target_fps, self._frame_skip)

    def read(self):
        """返回 (ok, frame_bgr)；失败时进入重连流程"""
        if self._closed:
            return False, None
        reconnecting = False
        if self._cap is None or not self._cap.isOpened():
            reconnecting = self._last_ok_ts > 0
            now = time.monotonic()
            if now - self._last_reconnect_ts < self._reconnect_delay():
                return False, None
            self._last_reconnect_ts = now
            self._health = self.HEALTH_RECONNECTING if reconnecting else self.HEALTH_CONNECTING
            try:
                self.open()
            except Exception:
                self._reconnect_fail_count += 1
                self._disconnect()
                return False, None
        try:
            ok = True
            for _ in range(self._frame_skip + 1):
                ok = self._cap.grab()
                if not ok:
                    break
                self._grabbed_count += 1
            if not ok:
                self._reconnect_fail_count += 1
                self._disconnect()
                return False, None
            ret, frame = self._cap.retrieve()
            if not ret or frame is None:
                self._reconnect_fail_count += 1
                self._disconnect()
                return False, None
            self._last_ok_ts = time.time()
            if self._max_side:
                height, width = frame.shape[:2]
                if max(height, width) > self._max_side:
                    scale = self._max_side / max(height, width)
                    frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))),
                                       interpolation=cv2.INTER_AREA)
            self._output_size = (frame.shape[1], frame.shape[0]) if hasattr(frame, "shape") else self._size
            self._health = self.HEALTH_OK
            self._reconnect_fail_count = 0
            if reconnecting:
                self._total_reconnects += 1
            return True, frame
        except Exception as e:
            logger.warning("FrameSource.read() error: %s" % str(e))
            self._reconnect_fail_count += 1
            self._disconnect()
            return False, None

    def _reconnect_delay(self):
        if self._reconnect_fail_count <= 1:
            return self.reconnect_interval
        return min(30.0, self.reconnect_interval * 2 ** min(self._reconnect_fail_count - 1, 5)
                   * self._reconnect_factor)

    def _disconnect(self):
        self._health = self.HEALTH_DISCONNECTED
        try:
            if self._cap:
                self._cap.release()
        except Exception:
            pass
        self._cap = None

    def close(self):
        self._closed = True
        self._disconnect()

    @staticmethod
    def is_available():
        return _CV2_AVAILABLE
