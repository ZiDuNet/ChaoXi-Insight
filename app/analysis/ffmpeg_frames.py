import logging
import os
import select
import subprocess
import threading
import time
from collections import deque

from app.analysis.frames import FrameSource
from app.analysis.ffmpeg_capabilities import (
    probe as probe_ffmpeg, probe_stream_size, probe_stream_codec, resolve_ffmpeg,
)

logger = logging.getLogger("analysis.ffmpeg_frames")
DECODE_MODES = ("auto", "opencv", "ffmpeg_cpu", "ffmpeg_cuda", "ffmpeg_vaapi", "ffmpeg_rkmpp")


def _env_int(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


try:
    _HW_START_CONCURRENCY = _env_int("CHAOXI_HW_DECODE_START_CONCURRENCY", 4)
except Exception:
    _HW_START_CONCURRENCY = 4
_HW_START_SEMAPHORE = threading.BoundedSemaphore(_HW_START_CONCURRENCY)

# A transient upstream outage makes the first NVDEC frame fail with
# "Invalid data found when processing input".  That is a camera problem, not a
# hardware problem: pinning the camera to CPU for 15 minutes only moves the
# outage into the CPU budget.  Only decoder-identifiable errors downgrade, and
# a downgraded camera retries hardware soon afterwards.
_HW_RETRY_SEC = _env_int("CHAOXI_HW_DECODE_RETRY_SEC", 120, 30)

_SOURCE_FAILURE_MARKERS = (
    "invalid data found", "server returned", "connection refused",
    "connection timed out", "timed out", "no route to host",
    "network is unreachable", "host is down", "broken pipe",
    "input/output error", "immediate exit requested", "404",
)
_HARDWARE_FAILURE_MARKERS = (
    "cuda", "cuvid", "nvcuvid", "nvdec", "hwaccel", "vaapi",
    "device or resource busy", "cannot load libcuda", "no decoder available",
)


def _classify_first_frame_failure(exc, detail):
    """Return ``"source"`` or ``"hardware"`` for a first-frame failure.

    Upstream loss is far more common than a broken decoder; misclassifying it
    silently degrades every camera to CPU decode after a network blip.
    """
    text = str(detail or "").lower()
    if any(marker in text for marker in _SOURCE_FAILURE_MARKERS):
        return "source"
    if any(marker in text for marker in _HARDWARE_FAILURE_MARKERS):
        return "hardware"
    if isinstance(exc, EOFError):
        # FFmpeg exited without a decoder diagnostic: the usual cause is the
        # RTSP peer disappearing, so keep NVDEC and retry the stream.
        return "source"
    return "source"


class FFmpegFrameSource(FrameSource):
    """FFmpeg decodes and samples before frames cross the pipe."""

    def __init__(self, url, fps, options):
        super().__init__(url, target_fps=fps)
        self.options = options
        self.mode = options.get("mode") or "auto"
        self.requested_mode = self.mode
        self._process = None
        self._buffer = bytearray()
        self._active_backend = None
        self._fallback = None
        self._resolved_backend = None
        self._capabilities_cache = None
        self._raw_output = False
        self._raw_size = (0, 0)
        self._source_size = (0, 0)
        self._raw_probe_done = False
        self._last_decoder_error = None
        self._stderr_lines = deque(maxlen=8)
        self._stderr_thread = None
        self._start_slot = False
        self._first_frame_timeouts = 0
        self._output_frames = 0
        self._received_bytes = 0
        self._restart = False
        self._last_fail_ts = 0.0
        self._hardware_retry_ts = 0.0
        self._hardware_retry_failures = 0

    def _capabilities(self):
        if self._capabilities_cache is None:
            self._capabilities_cache = probe_ffmpeg(
                self.options.get("ffmpeg"), self.options.get("vaapi_device"),
            )
        return self._capabilities_cache

    def _resolve_backend(self):
        if self._resolved_backend is not None:
            return self._resolved_backend
        capabilities = self._capabilities()
        requested = self.requested_mode
        if requested == "auto":
            backend = capabilities.get("preferred") or "ffmpeg_cpu"
            self._resolved_backend = backend.removeprefix("ffmpeg_")
            if self._resolved_backend != "cpu":
                logger.info("自动选择视频解码器: %s (%s)", self._resolved_backend,
                            capabilities.get("reason"))
            return self._resolved_backend
        if requested == "ffmpeg_cuda":
            if capabilities.get("cuda"):
                self._resolved_backend = "cuda"
            else:
                self._fallback = "cuda_unavailable:%s" % capabilities.get("reason", "unknown")
                self._resolved_backend = "cpu"
        elif requested == "ffmpeg_vaapi":
            if capabilities.get("vaapi"):
                self._resolved_backend = "vaapi"
            else:
                self._fallback = "vaapi_unavailable:%s" % capabilities.get("reason", "unknown")
                self._resolved_backend = "cpu"
        elif requested == "ffmpeg_rkmpp":
            if capabilities.get("rkmpp"):
                self._resolved_backend = "rkmpp"
            else:
                self._fallback = "rkmpp_unavailable:%s" % capabilities.get("reason", "unknown")
                self._resolved_backend = "cpu"
        else:
            self._resolved_backend = "cpu"
        return self._resolved_backend

    def _scale_filter(self, backend):
        if self._raw_size:
            width, height = self._raw_size
            if self._source_size and (width, height) == self._source_size:
                return None
        else:
            maximum = self.options.get("max_side")
            if not maximum:
                return None
            width, height = 0, 0
        if backend == "cuda" and self._capabilities().get("scale_cuda"):
            if width:
                return "scale_cuda=w=%d:h=%d" % (width, height)
            return "scale_cuda=w='min(iw,%d)':h=-2" % self.options["max_side"]
        if backend == "vaapi":
            if width:
                return "scale_vaapi=w=%d:h=%d" % (width, height)
            return "scale_vaapi=w='min(iw,%d)':h=-2" % self.options["max_side"]
        if not self._raw_size and not self.options.get("max_side"):
            return None
        maximum = self.options.get("max_side")
        if width:
            return "scale=%d:%d" % (width, height)
        return ("scale='max(1,trunc(iw*min(1,%d/max(iw,ih))))':"
                "'max(1,trunc(ih*min(1,%d/max(iw,ih))))'" % (maximum, maximum))

    def _prepare_output_format(self):
        if self._raw_probe_done:
            return
        self._raw_probe_done = True
        try:
            import cv2  # noqa: F401
        except Exception:
            return
        width, height = probe_stream_size(self.options.get("ffmpeg"), self.rtsp_url)
        if not width or not height:
            return
        self._source_size = (width, height)
        maximum = self.options.get("max_side") or 0
        if maximum and max(width, height) > maximum:
            scale = float(maximum) / max(width, height)
            out_width = max(2, int(round(width * scale)))
            out_height = max(2, int(round(height * scale)))
        else:
            out_width, out_height = width, height
        out_width -= out_width % 2
        out_height -= out_height % 2
        if out_width < 2 or out_height < 2:
            return
        self._raw_size = (out_width, out_height)
        self._raw_output = True

    def _command(self, backend):
        command = [resolve_ffmpeg(self.options.get("ffmpeg")), "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-threads", "1", "-filter_threads", "1"]
        if self.rtsp_url.lower().startswith(("rtsp://", "rtsps://")):
            command += ["-rtsp_transport", "tcp", "-timeout", "3000000"]
        if backend == "rkmpp":
            codec = probe_stream_codec(self.options.get("ffmpeg"), self.rtsp_url)
            decoder = "hevc_rkmpp" if codec in ("hevc", "h265") else "h264_rkmpp"
            command += ["-c:v", decoder]
        elif backend != "cpu":
            command += ["-hwaccel", backend, "-hwaccel_output_format", backend]
        if backend == "vaapi" and self.options.get("vaapi_device"):
            command += ["-hwaccel_device", self.options["vaapi_device"]]
        filters = [r"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,%s)" % (0.99 / self.target_fps)]
        if backend != "cpu":
            scale = self._scale_filter(backend)
            gpu_scale = bool(scale and (
                (backend == "cuda" and self._capabilities().get("scale_cuda"))
                or backend == "vaapi"
            ))
            if scale and gpu_scale:
                filters.insert(1, scale)
            filters.extend(("hwdownload", "format=nv12"))
            if scale and not gpu_scale:
                filters.append(scale)
        else:
            scale = self._scale_filter("cpu")
            if scale:
                filters.append(scale)
        if self._raw_output:
            filters.append("format=nv12")
            return command + ["-i", self.rtsp_url, "-map", "0:v:0", "-an", "-sn", "-dn",
                              "-vf", ",".join(filters), "-fps_mode", "passthrough",
                              "-threads", "1", "-c:v", "rawvideo", "-pix_fmt", "nv12",
                              "-f", "rawvideo", "pipe:1"]
        return command + ["-i", self.rtsp_url, "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", ",".join(filters),
                          "-fps_mode", "passthrough", "-threads", "1", "-c:v", "ppm", "-pix_fmt", "rgb24",
                          "-f", "image2pipe", "pipe:1"]

    def _fill(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([self._process.stdout], [], [], remaining)[0]:
            raise TimeoutError("decoded frame timed out")
        data = os.read(self._process.stdout.fileno(), 64 * 1024)
        if not data:
            raise EOFError("decoder exited")
        self._received_bytes += len(data)
        self._buffer.extend(data)

    def _drain_stderr(self, process):
        try:
            for raw in iter(process.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._stderr_lines.append(line)
        except Exception:
            pass

    def _last_stderr(self):
        return self._stderr_lines[-1] if self._stderr_lines else ""

    def _release_start_slot(self):
        if self._start_slot:
            self._start_slot = False
            try:
                _HW_START_SEMAPHORE.release()
            except ValueError:
                pass

    def _read_frame(self):
        if self._raw_output:
            import cv2
            import numpy as np

            width, height = self._raw_size
            frame_bytes = width * height * 3 // 2
            first = self._active_backend is None
            budget = 8 if first else 3
            deadline = time.monotonic() + budget
            while len(self._buffer) < frame_bytes:
                self._fill(deadline)
            data = self._buffer[:frame_bytes]
            del self._buffer[:frame_bytes]
            nv12 = np.frombuffer(data, dtype=np.uint8).reshape(height * 3 // 2, width)
            self._size = (width, height)
            return cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)

        import numpy as np

        first = self._active_backend is None
        budget = 8 if first else 3
        deadline = time.monotonic() + budget
        while self._buffer.count(b"\n", 0, 128) < 3:
            if len(self._buffer) >= 128:
                raise ValueError("unexpected PPM header")
            self._fill(deadline)
        magic, dimensions, depth, self._buffer = self._buffer.split(b"\n", 3)
        width, height = map(int, dimensions.split())
        if magic != b"P6" or depth != b"255" or not (0 < width <= 8192 and 0 < height <= 8192):
            raise ValueError("invalid frame shape")
        frame_bytes = width * height * 3
        while len(self._buffer) < frame_bytes:
            self._fill(deadline)
        data = self._buffer[:frame_bytes]
        del self._buffer[:frame_bytes]
        self._size = (width, height)
        return np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)[:, :, ::-1].copy()

    def read(self):
        if self._closed:
            return False, None
        self._prepare_output_format()
        # A one-off hardware error (NVDEC init during reconnect, driver reset)
        # should not pin this camera to CPU for the rest of its lifetime.
        # Back off so a genuinely broken decoder is not respawned every cycle.
        if self._fallback and self._resolved_backend not in (None, "cpu") and self._fallback.startswith(
                "hardware_first_frame_"):
            retry_after = min(900, _HW_RETRY_SEC * (2 ** min(self._hardware_retry_failures, 3)))
            if time.monotonic() - self._hardware_retry_ts >= retry_after:
                self._hardware_retry_ts = time.monotonic()
                self._fallback = None
                logger.info("FFmpeg 重新尝试硬件解码 backend=%s", self._resolved_backend)
        if self._restart:
            self._restart = False
            self._disconnect()
            self._last_reconnect_ts = float("-inf")
        backend = "cpu" if self._fallback else self._resolve_backend()
        if self._process is None:
            now = time.monotonic()
            if now - self._last_reconnect_ts < self._reconnect_delay():
                return False, None
            self._last_reconnect_ts = now
            self._health = self.HEALTH_RECONNECTING if self._last_ok_ts else self.HEALTH_CONNECTING
            try:
                if backend != "cpu" and not self._start_slot:
                    _HW_START_SEMAPHORE.acquire()
                    self._start_slot = True
                self._stderr_lines.clear()
                self._process = subprocess.Popen(self._command(backend), stdout=subprocess.PIPE, bufsize=0,
                                                 stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
                self._stderr_thread = threading.Thread(
                    target=self._drain_stderr, args=(self._process,),
                    name="ffmpeg-stderr-%s" % id(self), daemon=True,
                )
                self._stderr_thread.start()
                self._buffer.clear()
            except OSError as exc:
                self._health = self.HEALTH_DISCONNECTED
                self._reconnect_fail_count += 1
                self._last_fail_ts = time.monotonic()
                self._last_decoder_error = type(exc).__name__
                logger.warning("FFmpeg decoder cannot start: %s", type(exc).__name__)
                return False, None
        try:
            frame = self._read_frame()
        except (TimeoutError, EOFError, OSError, ValueError) as exc:
            detail = self._last_stderr()
            self._last_decoder_error = type(exc).__name__ + (": " + detail if detail else "")
            first_frame_timeout = (
                isinstance(exc, TimeoutError) and self._active_backend is None
                and backend != "cpu" and self._process is not None
                and self._process.poll() is None
            )
            if first_frame_timeout and self._first_frame_timeouts < 1:
                self._first_frame_timeouts += 1
                logger.warning("FFmpeg %s 首帧仍在初始化，继续等待（%s）", backend, detail or "no stderr")
                return False, None
            if self._active_backend is None and backend != "cpu":
                cause = _classify_first_frame_failure(exc, detail)
                if cause == "source":
                    # Upstream is down/garbled: retry the same backend instead
                    # of degrading to CPU for minutes.
                    logger.warning("FFmpeg 取流失败，保留硬件解码 backend=%s: %s (%s)",
                                   backend, type(exc).__name__, detail or "no stderr")
                    self._reconnect_fail_count += 1
                    self._last_fail_ts = time.monotonic()
                    self._release_start_slot()
                    self._disconnect()
                    return False, None
                self._fallback = "hardware_first_frame_%s" % type(exc).__name__
                self._hardware_retry_failures += 1
                self._hardware_retry_ts = time.monotonic()
                logger.warning("FFmpeg %s -> CPU: %s (%s)", self.mode, self._fallback, detail or "no stderr")
            else:
                logger.warning("FFmpeg 解码失败 backend=%s: %s (%s)",
                               backend, type(exc).__name__, detail or "no stderr")
            self._reconnect_fail_count += 1
            self._last_fail_ts = time.monotonic()
            self._release_start_slot()
            self._disconnect()
            return False, None
        if self._active_backend is None and self._last_ok_ts:
            self._total_reconnects += 1
        self._active_backend = backend
        self._first_frame_timeouts = 0
        if backend != "cpu":
            self._hardware_retry_failures = 0
        self._release_start_slot()
        self._last_decoder_error = None
        self._last_ok_ts = time.time()
        self._reconnect_fail_count = 0
        self._last_fail_ts = 0.0
        self._output_frames += 1
        self._health = self.HEALTH_OK
        return True, frame

    def set_target_fps(self, fps):
        previous = self.target_fps
        super().set_target_fps(fps)
        if previous != self.target_fps:
            self._restart = True

    def health_snapshot(self):
        status = super().health_snapshot()
        status.update(source_fps=None, source_grabbed_count=None,
                      decoder_error=self._last_decoder_error,
                      output_size=list(self._size), output_frames=self._output_frames,
                      decoder_pipe_bytes=self._received_bytes,
                      source_size=list(self._source_size), frame_transport="nv12" if self._raw_output else "ppm",
                      decoder_requested=self.requested_mode, decoder_resolved=self._resolved_backend,
                      decoder_active=self._active_backend, decoder_fallback=self._fallback,
                      decoder_capabilities={
                          key: value for key, value in self._capabilities().items()
                          if key in ("ffmpeg", "preferred", "reason", "cuda", "cuda_build",
                                     "cuda_runtime", "nvdec", "scale_cuda", "vaapi",
                                     "vaapi_device", "cuda_error", "vaapi_error")
                      })
        return status

    def _disconnect(self):
        self._release_start_slot()
        process, self._process = self._process, None
        self._active_backend = None
        self._health = self.HEALTH_DISCONNECTED
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdout.close()
            if process.stderr is not None:
                try:
                    process.stderr.close()
                except Exception:
                    pass


def build_frame_source(url, fps, options=None):
    options = options or {}
    mode = options.get("mode") or "auto"
    if mode == "auto" and os.name == "posix":
        return FFmpegFrameSource(url, fps, options)
    if mode in ("ffmpeg_cpu", "ffmpeg_cuda", "ffmpeg_vaapi", "ffmpeg_rkmpp") and os.name == "posix":
        return FFmpegFrameSource(url, fps, options)
    return FrameSource(url, target_fps=fps, max_side=options.get("max_side", 0), requested_backend=mode)
