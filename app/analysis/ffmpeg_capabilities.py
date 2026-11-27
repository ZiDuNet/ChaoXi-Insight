"""Probe the configured FFmpeg for hardware decode and GPU scaling support.

The application must never assume that ``ffmpeg_cuda`` works just because the
option exists in the UI.  Distro builds differ: many ship without NVDEC or
without ``scale_cuda``.  This module performs one bounded probe per binary and
caches the result in memory and on disk, so fifty cameras do not each spawn
four ``ffmpeg`` processes at startup.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import subprocess
import threading
import time

logger = logging.getLogger("analysis.ffmpeg_capabilities")

_CACHE = {}
_SIZE_CACHE = {}
_LOCK = threading.Lock()
_DISK_CACHE_VERSION = 3


def _project_root():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def runtime_dir():
    configured = str(os.environ.get("CHAOXI_RUNTIME_DIR") or "").strip()
    root = configured or os.path.join(_project_root(), ".runtime")
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
    except OSError:
        pass
    return root


def resolve_ffmpeg(ffmpeg_path=None):
    """Resolve a usable FFmpeg path.

    A bare ``ffmpeg`` keeps its historical meaning (PATH lookup), but a
    project-local build in ``tools/ffmpeg/bin`` wins when the configured value
    is empty or bare.  This lets an appliance ship a known NVDEC build without
    changing every camera record.  On ARM the Rockchip MPP wrapper under
    ``tools/ffmpeg-rkmpp`` takes the same role, so one config serves both
    platforms and an absolute path from another machine never leaks in.
    """
    configured = str(ffmpeg_path or "").strip()
    # An explicit path that exists on this host always wins.
    if configured and configured not in ("ffmpeg", "ffmpeg.exe"):
        if os.path.isabs(configured):
            if os.path.isfile(configured) and os.access(configured, os.X_OK):
                return configured
        else:
            resolved = shutil.which(configured)
            if resolved:
                return resolved
    suffix = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    root = _project_root()
    machine = platform.machine().lower()
    candidates = [os.path.join(root, "tools", "ffmpeg", "bin", suffix)]
    if machine in ("aarch64", "arm64", "armv7l") and os.name != "nt":
        # The wrapper exports LD_LIBRARY_PATH for the bundled rkmpp libs, so
        # point at it rather than the raw binary under bin/.
        wrapper = os.path.join(root, "tools", "ffmpeg-rkmpp", suffix)
        binary = os.path.join(root, "tools", "ffmpeg-rkmpp", "bin", suffix)
        candidates.insert(0, wrapper if os.path.isfile(wrapper) else binary)
    for local in candidates:
        if os.path.isfile(local) and os.access(local, os.X_OK):
            return local
    return shutil.which(configured or "ffmpeg") or configured or "ffmpeg"


def resolve_ffprobe(ffmpeg_path=None):
    ffmpeg = resolve_ffmpeg(ffmpeg_path)
    directory = os.path.dirname(ffmpeg)
    suffix = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    local = os.path.join(directory, suffix) if directory else ""
    if local and os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return shutil.which("ffprobe") or ""


def probe_stream_size(ffmpeg_path, url, timeout=4):
    """Return ``(width, height)`` for the first video stream, or ``(0, 0)``."""
    cache_key = (str(ffmpeg_path or ""), str(url or ""))
    with _LOCK:
        cached = _SIZE_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    ffprobe = resolve_ffprobe(ffmpeg_path)
    if not ffprobe or not url:
        return 0, 0
    code, out, _ = _run([
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0", url,
    ], timeout=timeout)
    if code != 0:
        return 0, 0
    for line in _lines(out):
        parts = [item.strip() for item in line.split(",")]
        if len(parts) >= 2:
            try:
                width, height = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if 0 < width <= 8192 and 0 < height <= 8192:
                with _LOCK:
                    _SIZE_CACHE[cache_key] = (time.time(), (width, height))
                return width, height
    return 0, 0


_CODEC_CACHE = {}


def probe_stream_codec(ffmpeg_path, url, timeout=4):
    """Return codec_name of the first video stream (e.g. h264/hevc), or ''."""
    cache_key = (str(ffmpeg_path or ""), str(url or ""))
    with _LOCK:
        cached = _CODEC_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    ffprobe = resolve_ffprobe(ffmpeg_path)
    if not ffprobe or not url:
        return ""
    code, out, _ = _run([
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name", "-of", "csv=p=0", url,
    ], timeout=timeout)
    if code != 0:
        return ""
    for line in _lines(out):
        codec = line.strip().split(",")[0].strip()
        if codec:
            with _LOCK:
                _CODEC_CACHE[cache_key] = (time.time(), codec)
            return codec
    return ""


def _run(command, timeout=8):
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, text=True, errors="replace",
        )
        return result.returncode, result.stdout or "", result.stderr or ""
    except (OSError, subprocess.SubprocessError) as error:
        return 127, "", "%s: %s" % (type(error).__name__, error)


def _cache_path(path):
    return os.path.join(runtime_dir(), "ffmpeg_capabilities.json")


def _stat_key(path, vaapi_device):
    try:
        stat = os.stat(path)
        return [path, stat.st_mtime_ns, stat.st_size, vaapi_device or ""]
    except OSError:
        return [path, 0, 0, vaapi_device or ""]


def _load_disk(key):
    try:
        with open(_cache_path(key[0]), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("version") == _DISK_CACHE_VERSION and payload.get("key") == key:
            return payload.get("result")
    except (OSError, ValueError, TypeError):
        pass
    return None


def _save_disk(key, result):
    path = _cache_path(key[0])
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"version": _DISK_CACHE_VERSION, "key": key, "result": result},
                      handle, ensure_ascii=False)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _lines(output):
    return [line.strip() for line in output.splitlines() if line.strip()]


_NVIDIA_VENDOR_ID = "0x10de"


def _dri_vendor(node):
    try:
        with open("/sys/class/drm/%s/device/vendor" % os.path.basename(node)) as handle:
            return handle.read().strip().lower()
    except OSError:
        return ""


def _is_vaapi_node(node):
    """NVIDIA exposes renderD* too, but VAAPI cannot drive it.

    Without this check a GPU host reported "VAAPI 可用" purely because a
    render node existed, which pushed ``auto`` to the VAAPI path.
    """
    if not node or not os.path.exists(node):
        return False
    return _dri_vendor(node) != _NVIDIA_VENDOR_ID


def _first_render_node():
    import glob
    for node in sorted(glob.glob("/dev/dri/renderD*")):
        if _is_vaapi_node(node):
            return node
    return ""


def _probe_uncached(path, vaapi_device):
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        return {
            "ffmpeg": path,
            "available": False,
            "hwaccels": [],
            "cuda": False,
            "cuda_build": False,
            "cuda_runtime": False,
            "cuda_error": "FFmpeg 不存在或不可执行",
            "nvdec": False,
            "scale_cuda": False,
            "rkmpp": False,
            "vaapi": False,
            "vaapi_device": vaapi_device or "",
            "preferred": "ffmpeg_cpu",
            "reason": "FFmpeg 不存在或不可执行",
            "probed_at": time.time(),
        }

    code, out, err = _run([path, "-hide_banner", "-hwaccels"])
    hwaccels = [line for line in _lines(out) if line != "Hardware acceleration methods:"]
    if code != 0:
        hwaccels = []

    code, out, _ = _run([path, "-hide_banner", "-filters"])
    filters = _lines(out)
    code, out, _ = _run([path, "-hide_banner", "-decoders"])
    decoders = _lines(out)
    code, out, _ = _run([path, "-hide_banner", "-encoders"])
    encoders = _lines(out)

    cuda_build = "cuda" in hwaccels
    nvdec = any("h264_cuvid" in line or "hevc_cuvid" in line for line in decoders)
    scale_cuda = any(line.split()[1:2] == ["scale_cuda"] for line in filters)
    vaapi_build = "vaapi" in hwaccels
    # ``vaapi`` hwaccel drives h264_vaapi/hevc_vaapi *encoders* in FFmpeg's
    # naming, so a build without the VAAPI encoders cannot decode through
    # ``-hwaccel vaapi`` either.
    vaapi_decoders = any(
        "vaapi" in line and ("h264" in line or "hevc" in line) for line in encoders
    )
    v4l2_decoders = any(
        "h264_v4l2m2m" in line or "hevc_v4l2m2m" in line for line in decoders
    )
    scale_vaapi = any(line.split()[1:2] == ["scale_vaapi"] for line in filters)
    if not vaapi_device:
        # AMD/Intel appliances decode through VAAPI and ship render nodes, so
        # an empty config meant "no hardware decode" instead of "auto".
        vaapi_device = _first_render_node()
    elif not _is_vaapi_node(vaapi_device):
        # A stale configured node must not be reported as usable.
        vaapi_device = _first_render_node()
    vaapi_device_ok = _is_vaapi_node(vaapi_device)
    # rkmpp is a standalone decoder (h264_rkmpp/hevc_rkmpp), not an -hwaccel
    # method, so detect it from the decoder list rather than hwaccels.
    rkmpp_decoders = any("h264_rkmpp" in line or "hevc_rkmpp" in line for line in decoders)
    rkmpp = bool(rkmpp_decoders)

    cuda_runtime = False
    cuda_error = ""
    if cuda_build and shutil.which("nvidia-smi"):
        code, _, err = _run([
            path, "-hide_banner", "-loglevel", "error",
            "-init_hw_device", "cuda=cu:0",
            "-f", "lavfi", "-i", "nullsrc=s=64x64:d=0.1",
            "-frames:v", "1", "-f", "null", "-",
        ], timeout=12)
        cuda_runtime = code == 0
        if not cuda_runtime:
            cuda_error = (err or "").strip().splitlines()[-1][:300] if err.strip() else "CUDA 设备初始化失败"
    elif cuda_build:
        cuda_error = "未检测到 NVIDIA 设备（nvidia-smi 不存在）"

    vaapi_runtime = False
    vaapi_error = ""
    if vaapi_build and vaapi_device_ok:
        code, _, err = _run([
            path, "-hide_banner", "-loglevel", "error",
            "-init_hw_device", "vaapi=va:%s" % vaapi_device,
            "-f", "lavfi", "-i", "nullsrc=s=64x64:d=0.1",
            "-frames:v", "1", "-f", "null", "-",
        ], timeout=12)
        vaapi_runtime = code == 0
        if not vaapi_runtime:
            vaapi_error = (err or "").strip().splitlines()[-1][:300] if err.strip() else "VAAPI 设备初始化失败"

    cuda = bool(cuda_build and cuda_runtime and nvdec)
    # AMD VCN often exposes decode through V4L2 M2M.  On this appliance the
    # generic ``-hwaccel vaapi`` probe fails even though ``h264_v4l2m2m`` is
    # present, so V4L2 + a render node is itself evidence of a usable decoder.
    # Claim VAAPI only when FFmpeg actually has the hwaccel: the frame source
    # runs ``-hwaccel vaapi``, so a V4L2-only build would fail if chosen.
    vaapi = bool(vaapi_build and vaapi_device_ok
                 and (vaapi_runtime or vaapi_decoders or v4l2_decoders))
    if cuda:
        preferred, reason = "ffmpeg_cuda", "NVDEC 可用"
    elif vaapi:
        preferred, reason = "ffmpeg_vaapi", "VAAPI 可用"
    elif rkmpp:
        preferred, reason = "ffmpeg_rkmpp", "Rockchip MPP VPU 可用"
    elif vaapi_build and not vaapi_device:
        preferred, reason = "ffmpeg_cpu", "FFmpeg 支持 VAAPI，但未检测到 /dev/dri/renderD*"
    elif cuda_build and not nvdec:
        preferred, reason = "ffmpeg_cpu", "FFmpeg 有 CUDA 但缺少 NVDEC 解码器"
    elif cuda_build and not cuda_runtime:
        preferred, reason = "ffmpeg_cpu", "FFmpeg 有 CUDA 构建，但 CUDA 设备初始化失败"
    elif cuda_build and not nvdec:
        preferred, reason = "ffmpeg_cpu", "FFmpeg 有 CUDA 但缺少 NVDEC 解码器"
    else:
        preferred, reason = "ffmpeg_cpu", "FFmpeg 未编译 CUDA/NVDEC/VAAPI 支持"

    return {
        "ffmpeg": path,
        "available": True,
        "hwaccels": hwaccels,
        "cuda": cuda,
        "cuda_build": cuda_build,
        "cuda_runtime": cuda_runtime,
        "cuda_error": cuda_error,
        "nvdec": nvdec,
        "scale_cuda": scale_cuda,
        "rkmpp": rkmpp,
        "vaapi": vaapi,
        "vaapi_decoders": vaapi_decoders,
        "v4l2_decoders": v4l2_decoders,
        "scale_vaapi": scale_vaapi,
        "vaapi_device": vaapi_device or "",
        "vaapi_error": vaapi_error,
        "vaapi_runtime": vaapi_runtime,
        "preferred": preferred,
        "reason": reason,
        "probed_at": time.time(),
    }


def probe(ffmpeg_path=None, vaapi_device=None, refresh=False):
    """Return cached decode capabilities for the configured FFmpeg."""
    path = resolve_ffmpeg(ffmpeg_path)
    key = _stat_key(path, vaapi_device)
    cache_key = tuple(key)
    with _LOCK:
        if not refresh and cache_key in _CACHE:
            return dict(_CACHE[cache_key])
    if not refresh:
        cached = _load_disk(key)
        if cached:
            with _LOCK:
                _CACHE[cache_key] = cached
            return dict(cached)

    result = _probe_uncached(path, vaapi_device)
    with _LOCK:
        _CACHE[cache_key] = result
    _save_disk(key, result)
    logger.info("FFmpeg 解码能力: %s (%s)", result["preferred"], result["reason"])
    return dict(result)


def clear_cache():
    with _LOCK:
        _CACHE.clear()
        _SIZE_CACHE.clear()
    try:
        os.unlink(os.path.join(runtime_dir(), "ffmpeg_capabilities.json"))
    except OSError:
        pass
