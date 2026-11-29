"""Publish annotated live-preview frames as low-bitrate H.264 to ZLMediaKit.

MJPEG costs 12-24 Mbps per 720p preview and makes the browser decode every
frame on the CPU.  Encoded H.264 costs 1.5-3 Mbps, uses the platform's video
encoder (NVENC/VAAPI/QSV/AMF/RKMPP) and lets the browser play through the same
ZLMediaKit path as a normal camera.  When no encoder is available the caller
keeps the MJPEG path, so this module never becomes a hard dependency.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from collections import deque

from app.analysis.ffmpeg_capabilities import probe, resolve_ffmpeg

logger = logging.getLogger("services.preview_publisher")

_ENCODER_CACHE = {}
_ENCODER_LOCK = threading.Lock()
_VALIDATION_CACHE = {}

_KINDS = (
    ("nvenc", "h264_nvenc"),
    ("vaapi", "h264_vaapi"),
    ("qsv", "h264_qsv"),
    ("amf", "h264_amf"),
    ("rkmpp", "h264_rkmpp"),
    ("x264", "libx264"),
)
_ALIASES = {
    "auto": "",
    "nvidia": "nvenc",
    "cuda": "nvenc",
    "intel": "qsv",
    "amd": "amf",
    "software": "x264",
    "cpu": "x264",
    "none": "none",
    "off": "none",
}


def _ffmpeg_encoders(ffmpeg):
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    names = set()
    for line in (proc.stdout or b"").decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            names.add(parts[1])
    return names


def _encoder_works(ffmpeg, encoder, bitrate_kbps=500):
    """Actually encode three synthetic frames.

    ``-encoders`` only proves the binary was compiled with the encoder.  A
    newer FFmpeg can still fail at runtime because the installed NVIDIA driver
    exposes an older NVENC API (seen on this appliance: FFmpeg demanded 13.1,
    driver 580 provides 13.0).  Validating once avoids sending preview to an
    encoder that will always fail.
    """
    key = (ffmpeg, encoder.get("kind"), encoder.get("vaapi_device") or "")
    with _ENCODER_LOCK:
        if key in _VALIDATION_CACHE:
            return _VALIDATION_CACHE[key]
    width, height, frames = 320, 180, 3
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", "%dx%d" % (width, height), "-r", "10", "-i", "pipe:0",
        "-frames:v", str(frames), "-an",
    ]
    command += _hardware_args(
        encoder.get("kind") or "x264", 10, bitrate_kbps,
        encoder.get("vaapi_device"),
    )
    command += ["-f", "null", "-"]
    payload = b"\x00" * (width * height * 3 * (frames + 1))
    ok = False
    try:
        proc = subprocess.run(
            command, input=payload, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=12, check=False,
        )
        ok = proc.returncode == 0
        if not ok:
            message = (proc.stderr or b"").decode("utf-8", "replace").strip()
            logger.info("预览编码器验证失败 kind=%s: %s",
                        encoder.get("kind"), message.splitlines()[-1] if message else "rc=%s" % proc.returncode)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("预览编码器验证异常 kind=%s: %s", encoder.get("kind"), exc)
        ok = False
    with _ENCODER_LOCK:
        _VALIDATION_CACHE[key] = ok
    return ok


def resolve_encoder(ffmpeg_path=None, vaapi_device=None):
    """Pick the best available H.264 encoder for this machine.

    The choice is cached per (ffmpeg binary, VAAPI device) because probing
    spawns a process.  ``CHAOXI_PREVIEW_ENCODER`` can force a kind (for
    troubleshooting) or ``none`` to keep MJPEG only.
    """
    ffmpeg = resolve_ffmpeg(ffmpeg_path)
    device = str(vaapi_device or "").strip()
    key = (ffmpeg, device)
    with _ENCODER_LOCK:
        cached = _ENCODER_CACHE.get(key)
    if cached is not None:
        return dict(cached)

    override = str(os.environ.get("CHAOXI_PREVIEW_ENCODER", "") or "").strip().lower()
    override = _ALIASES.get(override, override)
    result = {"kind": "none", "name": "", "ffmpeg": ffmpeg,
              "vaapi_device": device, "reason": "未找到 H.264 编码器"}
    if override == "none":
        result["reason"] = "已通过 CHAOXI_PREVIEW_ENCODER=none 禁用"
        with _ENCODER_LOCK:
            _ENCODER_CACHE[key] = dict(result)
        return result

    names = _ffmpeg_encoders(ffmpeg)
    if not names:
        result["reason"] = "FFmpeg 不可用或无法列出编码器"
        with _ENCODER_LOCK:
            _ENCODER_CACHE[key] = dict(result)
        return result
    try:
        caps = probe(ffmpeg, device) or {}
    except Exception:
        caps = {}

    skipped = []
    for kind, name in _KINDS:
        if override and override != kind:
            continue
        if name not in names:
            continue
        if kind == "nvenc" and caps.get("cuda") is False:
            continue
        if kind == "vaapi" and not (caps.get("vaapi_runtime") or caps.get("vaapi_decoders")):
            continue
        if kind == "rkmpp" and caps.get("rkmpp") is False:
            continue
        result = {"kind": kind, "name": name, "ffmpeg": ffmpeg,
                  "vaapi_device": device, "reason": "已选择 %s" % name}
        if not _encoder_works(ffmpeg, result):
            skipped.append(name)
            result = {"kind": "none", "name": "", "ffmpeg": ffmpeg,
                      "vaapi_device": device, "reason": "%s 不可用" % name}
            continue
        break
    if skipped:
        result["reason"] = "%s 不可用，使用 %s" % (
            "/".join(skipped), result.get("name") or "无可用编码器")

    with _ENCODER_LOCK:
        _ENCODER_CACHE[key] = dict(result)
    return result


def _hardware_args(kind, fps, bitrate_kbps, vaapi_device):
    bitrate = "%dk" % int(bitrate_kbps)
    maxrate = "%dk" % int(bitrate_kbps * 1.5)
    bufsize = "%dk" % int(bitrate_kbps)
    gop = str(max(2, int(round(fps * 2))))
    if kind == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll",
                "-rc", "cbr", "-b:v", bitrate, "-maxrate", maxrate,
                "-bufsize", bufsize, "-g", gop, "-pix_fmt", "yuv420p"]
    if kind == "vaapi":
        return ["-vaapi_device", vaapi_device or "/dev/dri/renderD128",
                "-vf", "format=nv12,hwupload",
                "-c:v", "h264_vaapi", "-b:v", bitrate, "-maxrate", maxrate,
                "-bufsize", bufsize, "-g", gop]
    if kind == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast",
                "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize,
                "-g", gop, "-pix_fmt", "nv12"]
    if kind == "amf":
        return ["-c:v", "h264_amf", "-quality", "speed",
                "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize,
                "-g", gop, "-pix_fmt", "yuv420p"]
    if kind == "rkmpp":
        return ["-c:v", "h264_rkmpp", "-b:v", bitrate, "-g", gop]
    return ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize,
            "-g", gop, "-pix_fmt", "yuv420p"]


def build_command(encoder, width, height, fps, rtmp_url, bitrate_kbps=2000):
    """Build the rawvideo -> H.264 -> RTMP command.

    ``-use_wallclock_as_timestamps`` keeps media time equal to wall time even
    when the decoder drops frames, so a 15 fps camera does not slowly build
    latency just because the encoder was configured for 25 fps.
    """
    width = max(2, int(width or 0))
    height = max(2, int(height or 0))
    fps = max(1, int(fps or 25))
    args = [
        encoder["ffmpeg"], "-hide_banner", "-nostdin", "-loglevel", "warning",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", "%dx%d" % (width, height),
        "-use_wallclock_as_timestamps", "1",
        "-i", "pipe:0",
        "-an",
    ]
    args += _hardware_args(
        encoder.get("kind") or "x264", fps, bitrate_kbps,
        encoder.get("vaapi_device"),
    )
    args += ["-fps_mode", "vfr", "-flush_packets", "1", "-f", "flv", rtmp_url]
    return args


class PreviewRtmpPublisher(object):
    """One FFmpeg process per preview session; writes BGR frames to its stdin."""

    def __init__(self, rtmp_url, width, height, fps, encoder,
                 bitrate_kbps=2000):
        self.rtmp_url = rtmp_url
        self.width = int(width)
        self.height = int(height)
        self.fps = max(1, int(fps))
        self.encoder = dict(encoder or {})
        self.bitrate_kbps = int(bitrate_kbps)
        self._proc = None
        self._stderr = deque(maxlen=20)
        self._stderr_thread = None
        self._lock = threading.Lock()
        self.dead = False
        self.error = ""
        self.started_at = 0.0

    @property
    def kind(self):
        return self.encoder.get("kind") or "none"

    @property
    def running(self):
        return bool(self._proc is not None and self._proc.poll() is None)

    def start(self):
        with self._lock:
            if self.running:
                return True
            self.dead = False
            self.error = ""
            command = build_command(
                self.encoder, self.width, self.height, self.fps,
                self.rtmp_url, self.bitrate_kbps,
            )
            try:
                self._proc = subprocess.Popen(
                    command, stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    bufsize=0,
                )
            except OSError as exc:
                self.dead = True
                self.error = "启动编码器失败: %s" % exc
                logger.warning("预览编码器启动失败: %s", exc)
                return False
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr, name="preview-encoder-log", daemon=True)
            self._stderr_thread.start()
            self.started_at = time.monotonic()
            logger.info("预览编码器启动 kind=%s %dx%d@%d -> %s",
                        self.kind, self.width, self.height, self.fps, self.rtmp_url)
            return True

    def _drain_stderr(self):
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._stderr.append(line)
        except (OSError, ValueError):
            pass

    def write(self, frame):
        """Write one BGR frame.  Returns False once the encoder is unusable."""
        if self.dead:
            return False
        if not self.running:
            if not self.start():
                return False
        try:
            # ``bgr24`` expects a tightly packed buffer; OpenCV frames from the
            # decoder normally are, but a cropped ROI may not be.
            if not frame.flags["C_CONTIGUOUS"]:
                frame = frame.copy()
            self._proc.stdin.write(memoryview(frame).cast("B"))
            return True
        except (BrokenPipeError, OSError, ValueError) as exc:
            self.error = "编码器写入失败: %s" % exc
            self.dead = True
            self._terminate()
            logger.warning("预览编码器写入失败 kind=%s: %s", self.kind, exc)
            return False

    def _terminate(self):
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
        except Exception:
            pass

    def close(self):
        with self._lock:
            self.dead = True
            self._terminate()

    def error_summary(self):
        lines = [line for line in list(self._stderr)[-3:] if line]
        return self.error or ("；".join(lines) if lines else "")


def probe_encoder_or_none(ffmpeg_path=None, vaapi_device=None):
    """Convenience wrapper used by the preview manager."""
    try:
        return resolve_encoder(ffmpeg_path, vaapi_device)
    except Exception as exc:
        logger.warning("编码器探测失败: %s", exc)
        return {"kind": "none", "name": "", "ffmpeg": resolve_ffmpeg(ffmpeg_path),
                "vaapi_device": vaapi_device or "", "reason": str(exc)}


def ffmpeg_exists(ffmpeg_path=None):
    path = resolve_ffmpeg(ffmpeg_path)
    return bool(path and (os.path.isabs(path) and os.path.isfile(path) or shutil.which(path)))
