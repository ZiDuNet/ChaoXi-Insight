"""报警「前后录像」切片。

从分段录像中截取 [报警时刻 - 前置秒数, 报警时刻 + 后置秒数]，
全部使用 ``-c copy`` 无损复制，不重新编码，CPU 开销可以忽略。
"""
import logging
import os
import shutil
import subprocess
import tempfile
import threading

from app.recording.evidence import evidence_window, recordings_for_event

logger = logging.getLogger("recording.clip")

_TRANSCODE_LOCKS = {}
_TRANSCODE_GUARD = threading.Lock()


def _ffmpeg():
    try:
        from app.analysis.ffmpeg_capabilities import resolve_ffmpeg
        from app.utils.GlobalUtils import g_config
        return resolve_ffmpeg(g_config.ffmpeg)
    except Exception:
        return "ffmpeg"


def clip_dir():
    from app.utils.GlobalUtils import g_config
    base = getattr(g_config, "storageRecordDir", "") or os.path.join(
        getattr(g_config, "storageDir", ""), "record")
    return os.path.join(base, "_clips")


def clip_path(alarm):
    return os.path.join(clip_dir(), "alarm_%s.mp4" % alarm.pk)


def clip_ready(alarm):
    path = clip_path(alarm)
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 2048
    except OSError:
        return False


def event_window(alarm):
    before, after = evidence_window()
    return alarm.timestamp - before, alarm.timestamp + after


def _cut(source, offset, duration, target):
    command = [
        _ffmpeg(), "-nostdin", "-loglevel", "error", "-y",
        "-ss", "%.3f" % max(0.0, offset), "-t", "%.3f" % max(0.5, duration),
        "-i", source, "-c", "copy", "-avoid_negative_ts", "make_zero",
        "-f", "mpegts", target,
    ]
    return subprocess.run(command, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, timeout=180)


def _concat(parts, target):
    listing = target + ".txt"
    with open(listing, "w", encoding="utf-8") as handle:
        for part in parts:
            handle.write("file '%s'\n" % part.replace("'", "'\\''"))
    command = [
        _ffmpeg(), "-nostdin", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", listing,
        "-c", "copy", "-movflags", "+faststart", "-f", "mp4", target,
    ]
    try:
        return subprocess.run(command, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=180)
    finally:
        try:
            os.remove(listing)
        except OSError:
            pass


def build_event_clip(alarm, force=False):
    """生成报警前后录像，返回 (ok, message, path)。

    只截取已经落盘的分段，因此报警后建议等待后置窗口结束再生成。
    已生成的文件直接复用，除非 force=True。
    """
    target = clip_path(alarm)
    if not force and clip_ready(alarm):
        return True, "已存在", target
    start, end = event_window(alarm)
    segments = [segment for segment in recordings_for_event(alarm)
                if os.path.isfile(segment.file_path)]
    if not segments:
        return False, "该摄像头未开启录像，无法生成前后录像", ""

    os.makedirs(os.path.dirname(target), exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="clip_%s_" % alarm.pk, dir=os.path.dirname(target))
    parts = []
    try:
        for index, segment in enumerate(segments):
            seg_start = segment.start_time
            seg_end = segment.end_time
            begin = max(start, seg_start)
            finish = min(end, seg_end)
            if (finish - begin).total_seconds() < 0.4:
                continue
            part = os.path.join(workdir, "part_%03d.ts" % index)
            offset = (begin - seg_start).total_seconds()
            duration = (finish - begin).total_seconds()
            result = _cut(segment.file_path, offset, duration, part)
            if result.returncode != 0 or not os.path.isfile(part) or os.path.getsize(part) < 1024:
                logger.warning("前后录像切片失败 segment=%s err=%s", segment.pk,
                               (result.stderr or b"")[-300:])
                continue
            parts.append(part)
        if not parts:
            return False, "录像分段不可用，无法生成前后录像", ""
        temp_target = target + ".tmp.mp4"
        result = _concat(parts, temp_target)
        if result.returncode != 0 or not os.path.isfile(temp_target) \
                or os.path.getsize(temp_target) < 2048:
            logger.warning("前后录像拼接失败 alarm=%s err=%s", alarm.pk,
                           (result.stderr or b"")[-300:])
            return False, "前后录像拼接失败", ""
        os.replace(temp_target, target)
        return True, "已生成", target
    except subprocess.TimeoutExpired:
        return False, "前后录像生成超时", ""
    except Exception as error:
        logger.exception("前后录像生成异常 alarm=%s", alarm.pk)
        return False, "前后录像生成失败：%s" % error, ""
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def delete_clip(alarm):
    try:
        os.remove(clip_path(alarm))
    except OSError:
        pass


def _ffprobe(ffmpeg_path):
    candidate = os.path.join(os.path.dirname(ffmpeg_path), "ffprobe")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return "ffprobe"


def probe_codec(path):
    """返回视频编码名（h264/hevc/...），失败时返回空串。"""
    try:
        result = subprocess.run(
            [_ffprobe(_ffmpeg()), "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        return (result.stdout or "").strip().splitlines()[0].lower()
    except Exception:
        return ""


def h264_path(alarm):
    return os.path.join(clip_dir(), "alarm_%s_h264.mp4" % alarm.pk)


def browser_playable_path(alarm):
    """浏览器可直接播放的切片。

    源流常见 H.265，Chrome/Firefox 的 <video> 放不了；只有在真正点开播放时
    才懒转码成 H.264 并缓存，后台生成阶段仍然是无损复制，不增加常态负载。
    """
    source = clip_path(alarm)
    if not os.path.isfile(source):
        return source
    codec = probe_codec(source)
    if codec in ("h264", ""):
        return source
    cached = h264_path(alarm)
    if os.path.isfile(cached) and os.path.getsize(cached) > 2048:
        return cached
    with _TRANSCODE_GUARD:
        lock = _TRANSCODE_LOCKS.setdefault(alarm.pk, threading.Lock())
    with lock:
        if os.path.isfile(cached) and os.path.getsize(cached) > 2048:
            return cached
        temp = cached + ".tmp.mp4"
        command = [
            _ffmpeg(), "-nostdin", "-loglevel", "error", "-y", "-i", source,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", "-f", "mp4", temp,
        ]
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, timeout=600)
            if result.returncode == 0 and os.path.getsize(temp) > 2048:
                os.replace(temp, cached)
                return cached
            logger.warning("前后录像转码失败 alarm=%s codec=%s err=%s", alarm.pk, codec,
                           (result.stderr or b"")[-300:])
        except Exception:
            logger.exception("前后录像转码异常 alarm=%s", alarm.pk)
        finally:
            if os.path.isfile(temp):
                try:
                    os.remove(temp)
                except OSError:
                    pass
    return source
