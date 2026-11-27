"""24/7 录像管理 — FFmpeg 分段录制 + retention 清理"""
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("recording.manager")

_MANAGER = None
_MANAGER_LOCK = threading.Lock()


class RecordingManager(object):
    def __init__(self):
        self._lock = threading.RLock()
        self._processes = {}  # stream_id -> {"proc": Popen, "path": str}
        self._retention_thread = None
        self._running = False

    def start(self):
        if self._running:
            return
        self._running = True
        self._retention_thread = threading.Thread(
            target=self._retention_loop, name="recording-retention", daemon=True)
        self._retention_thread.start()
        threading.Thread(target=self._auto_start_loop, name="recording-autostart", daemon=True).start()
        threading.Thread(target=self._supervise_loop, name="recording-supervisor", daemon=True).start()
        threading.Thread(target=self._event_ring_loop, name="recording-ring", daemon=True).start()
        threading.Thread(target=self._event_clip_loop, name="recording-clip", daemon=True).start()
        logger.info("RecordingManager 已启动")

    def _auto_start_loop(self):
        time.sleep(5)
        try:
            from app.models import StreamModel
            from app.utils.GlobalUtils import g_config

            recordings = Path(g_config.storageRecordDir)
            for index in recordings.rglob(".*.segments.csv"):
                stream_id = index.name[1:].split("-", 1)[0]
                if stream_id.isdecimal():
                    self._index_segments(int(stream_id), None, index)
            for s in StreamModel.objects.filter(record_enable__in=(1, 2), forward_state=1):
                self.start_stream(s)
        except Exception as e:
            logger.warning("录像自动启动失败: %s", e)

    def _segment_seconds(self, stream=None):
        try:
            from app.utils.GlobalUtils import g_config
            if stream is not None and int(getattr(stream, "record_enable", 0) or 0) == 2:
                # 事件取证模式只需要很短的环形分段，报警时按秒切片。
                return max(5, int(getattr(g_config, "recordingEventSegmentSeconds", 20) or 20))
            return int(getattr(g_config, "recordingSegmentSeconds", 600))
        except Exception:
            return 600

    def _event_buffer_seconds(self):
        try:
            from app.utils.GlobalUtils import g_config
            return max(60, int(getattr(g_config, "recordingEventBufferSeconds", 600) or 600))
        except Exception:
            return 600

    def _record_dir(self, stream):
        from app.utils.GlobalUtils import g_config
        base = getattr(g_config, "storageRecordDir", "") or os.path.join(
            getattr(g_config, "storageDir", ""), "record")
        code = "".join(c for c in str(stream.code or stream.id) if c.isalnum() or c in "_-")
        day = datetime.now().strftime("%Y%m%d")
        d = os.path.join(base, code, day)
        os.makedirs(d, exist_ok=True)
        return d

    def _rtsp_url(self, stream):
        from app.analysis.manager import AnalysisManager
        return AnalysisManager.build_rtsp_url(stream)

    def start_stream(self, stream):
        sid = stream.id
        with self._lock:
            if sid in self._processes:
                proc = self._processes[sid].get("proc")
                if proc and proc.poll() is None:
                    return True, "already recording"
            url = self._rtsp_url(stream)
            if not url:
                return False, "no rtsp url"
            out_dir = self._record_dir(stream)
            seg = self._segment_seconds(stream)
            pattern = os.path.join(out_dir, "%s_%%Y%%m%%d_%%H%%M%%S.mp4" % sid)
            try:
                from app.utils.GlobalUtils import g_config
                from app.analysis.ffmpeg_capabilities import resolve_ffmpeg
                ffmpeg = resolve_ffmpeg(g_config.ffmpeg)
            except Exception:
                ffmpeg = "ffmpeg"
            index_path = Path(out_dir) / (".%s-%s.segments.csv" % (sid, time.time_ns()))
            cmd = [
                ffmpeg, "-nostdin", "-loglevel", "warning", "-rtsp_transport", "tcp", "-timeout", "3000000",
                "-i", url,
                "-c", "copy", "-f", "segment",
                "-segment_time", str(seg),
                "-reset_timestamps", "1",
                "-strftime", "1",
                "-segment_list", str(index_path), "-segment_list_type", "csv",
                pattern,
            ]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                return False, str(e)
            self._processes[sid] = {"proc": proc, "path": out_dir, "stream": stream}
            threading.Thread(target=self._index_segments, args=(sid, proc, index_path),
                             name="record-index-%s" % sid, daemon=True).start()
            logger.info("录像启动 stream=%s dir=%s", sid, out_dir)
            return True, "started"

    def stop_stream(self, stream_id):
        with self._lock:
            item = self._processes.pop(stream_id, None)
            if not item:
                return False, "not recording"
            proc = item.get("proc")
            if proc:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            return True, "stopped"

    def is_recording(self, stream_id):
        with self._lock:
            item = self._processes.get(stream_id)
            if not item:
                return False
            proc = item.get("proc")
            return proc is not None and proc.poll() is None

    def list_recording(self):
        with self._lock:
            return [sid for sid, item in self._processes.items()
                    if item.get("proc") and item["proc"].poll() is None]

    def _retain_days(self):
        try:
            from app.utils.GlobalUtils import g_config
            return int(getattr(g_config, "recordingRetainDays", 7))
        except Exception:
            return 7

    def _retain_gb(self):
        try:
            from app.utils.GlobalUtils import g_config
            return float(getattr(g_config, "recordingRetainGb", 0))
        except Exception:
            return 0

    def _retention_loop(self):
        while self._running:
            try:
                self._run_retention()
            except Exception as e:
                logger.warning("retention 异常: %s", e)
            time.sleep(3600)

    # —— 事件取证（record_enable=2）：短分段环形缓存 + 报警切片 ——

    def _event_ring_loop(self):
        while self._running:
            time.sleep(15)
            try:
                self._prune_event_ring()
            except Exception as e:
                logger.warning("事件录像环形清理异常: %s", e)

    def _supervise_loop(self):
        """录像进程掉线后自动拉起（RTSP 抖动、ZLM 重启等场景）。"""
        while self._running:
            time.sleep(30)
            try:
                self._restart_dead_recorders()
            except Exception as e:
                logger.warning("录像守护异常: %s", e)

    def _restart_dead_recorders(self):
        from app.models import StreamModel
        from app.utils.GlobalUtils import g_zlm

        with self._lock:
            dead = [sid for sid, item in self._processes.items()
                    if item.get("proc") is not None and item["proc"].poll() is not None]
            for sid in dead:
                self._processes.pop(sid, None)
        candidates = StreamModel.objects.filter(record_enable__in=(1, 2), forward_state=1)
        for stream in candidates:
            if not self.is_recording(stream.id):
                # 流没在 ZLM 上时先不拉起，避免对离线摄像头每 30 秒空转一次。
                if not g_zlm.getMediaInfo(app=stream.app, name=stream.name):
                    continue
                ok, message = self.start_stream(stream)
                if ok:
                    logger.info("录像自动恢复 stream=%s (%s)", stream.id, message)

    def _event_clip_loop(self):
        while self._running:
            time.sleep(15)
            try:
                self._build_pending_clips()
            except Exception as e:
                logger.warning("前后录像生成异常: %s", e)

    @staticmethod
    def _pending_clip_windows(since):
        """返回 {stream_id: [(start, end), ...]}，仅包含尚未生成切片且窗口已闭合的报警。"""
        from app.models import AlarmModel
        from app.recording.clip import clip_ready, event_window

        windows = {}
        rows = (AlarmModel.objects.filter(timestamp__gte=since, stream_id__isnull=False)
                .only("id", "stream_id", "timestamp").order_by("-timestamp")[:400])
        for alarm in rows:
            if clip_ready(alarm):
                continue
            windows.setdefault(alarm.stream_id, []).append(event_window(alarm))
        return windows

    def _prune_event_ring(self):
        from django.utils import timezone
        from app.models import RecordingModel, StreamModel

        stream_ids = list(StreamModel.objects.filter(record_enable=2).values_list("id", flat=True))
        if not stream_ids:
            return
        buffer_seconds = self._event_buffer_seconds()
        cutoff = timezone.now() - timedelta(seconds=buffer_seconds)
        # 只保护环形窗口边缘还没切成片的报警（后置窗口 30s，留 90s 余量），
        # 避免把证据原料提前删掉，同时不让环形缓存无限膨胀。
        pending = self._pending_clip_windows(cutoff - timedelta(seconds=90))
        removed = 0
        for segment in RecordingModel.objects.filter(
                stream_id__in=stream_ids, end_time__lt=cutoff).only(
                "id", "stream_id", "start_time", "end_time", "file_path"):
            protected = any(
                begin <= segment.end_time and finish >= segment.start_time
                for begin, finish in pending.get(segment.stream_id, ())
            )
            if protected:
                continue
            try:
                if os.path.isfile(segment.file_path):
                    os.remove(segment.file_path)
                segment.delete()
                removed += 1
            except Exception:
                pass
        if removed:
            logger.info("事件录像环形缓存清理 %d 个分段（保留 %ds）", removed, buffer_seconds)

    def _build_pending_clips(self):
        from django.utils import timezone
        from app.models import AlarmModel, StreamModel
        from app.recording.clip import build_event_clip, clip_ready
        from app.recording.evidence import evidence_window

        _, after = evidence_window()
        now = timezone.now()
        stream_ids = set(StreamModel.objects.filter(record_enable__in=(1, 2))
                         .values_list("id", flat=True))
        if not stream_ids:
            return
        since = now - timedelta(minutes=20)
        # 只给真正推送过的报警自动切片：既保证钉钉里的“前后录像”点开即用，
        # 又不会为每一条重复/被抑制的报警都生成一份视频。
        rows = (AlarmModel.objects.filter(timestamp__gte=since, timestamp__lte=now - after,
                                          stream_id__in=stream_ids,
                                          notification_deliveries__isnull=False)
                .select_related("stream").distinct().order_by("timestamp")[:30])
        for alarm in rows:
            if clip_ready(alarm):
                continue
            ok, message, _path = build_event_clip(alarm)
            if ok:
                logger.info("前后录像已生成 alarm=%s stream=%s", alarm.pk, alarm.stream_id)
            elif message:
                logger.debug("前后录像暂不可生成 alarm=%s: %s", alarm.pk, message)

    def _run_retention(self):
        from app.utils.GlobalUtils import g_config
        base = getattr(g_config, "storageRecordDir", "")
        if not base or not os.path.isdir(base):
            return
        days = self._retain_days()
        cutoff = datetime.now() - timedelta(days=max(1, days))
        from app.recording.evidence import protected_recordings
        protected = {os.path.abspath(path) for path in protected_recordings().values_list("file_path", flat=True).iterator()}
        deleted = 0
        for root, _dirs, files in os.walk(base):
            for fn in files:
                if not fn.endswith((".mp4", ".ts", ".mkv")):
                    continue
                fp = os.path.join(root, fn)
                if os.path.abspath(fp) in protected:
                    continue
                try:
                    mtime = datetime.fromtimestamp(os.path.getmtime(fp))
                    if mtime < cutoff:
                        os.remove(fp)
                        deleted += 1
                        self._delete_recording_row(fp)
                except Exception:
                    pass
        max_gb = self._retain_gb()
        if max_gb > 0:
            self._enforce_size_cap(base, max_gb, protected)
        disk_percent = self._retain_disk_percent()
        if disk_percent > 0:
            self._enforce_disk_percent(base, disk_percent, protected)
        if deleted:
            logger.info("retention 删除 %d 个过期录像文件", deleted)

    def _retain_disk_percent(self):
        try:
            from app.utils.GlobalUtils import g_config
            return max(0, min(99, int(getattr(g_config, "recordingDiskMaxPercent", 90) or 0)))
        except Exception:
            return 0

    def _enforce_disk_percent(self, base, max_percent, protected=()):
        """磁盘占用超过阈值时从最旧录像开始删，直到回落到阈值以下。"""
        try:
            usage = shutil.disk_usage(base)
        except Exception:
            return
        if not usage.total:
            return
        target = usage.total * max_percent / 100.0
        if usage.used <= target:
            return
        files = []
        for root, _dirs, fns in os.walk(base):
            for fn in fns:
                if not fn.endswith((".mp4", ".ts", ".mkv")):
                    continue
                fp = os.path.join(root, fn)
                try:
                    files.append((os.path.getmtime(fp), os.path.getsize(fp), fp))
                except Exception:
                    pass
        files.sort()
        removed = 0
        freed = 0
        for mtime, size, filepath in files:
            if usage.used - freed <= target:
                break
            if os.path.abspath(filepath) in protected:
                continue
            if time.time() - mtime < 2 * self._segment_seconds():
                continue
            try:
                os.remove(filepath)
                freed += size
                removed += 1
                self._delete_recording_row(filepath)
            except Exception:
                pass
        if removed:
            logger.warning("磁盘占用超过 %d%%，已删除 %d 个最旧录像，释放 %.1f MB",
                           max_percent, removed, freed / (1024.0 * 1024.0))

    def _enforce_size_cap(self, base, max_gb, protected=()):
        files = []
        for root, _d, fns in os.walk(base):
            for fn in fns:
                if fn.endswith((".mp4", ".ts", ".mkv")):
                    fp = os.path.join(root, fn)
                    try:
                        files.append((os.path.abspath(fp) in protected, os.path.getmtime(fp), os.path.getsize(fp), fp))
                    except Exception:
                        pass
        files.sort()
        total = sum(item[2] for item in files)
        limit = int(max_gb * (1024 ** 3))
        removed_protected = 0
        for pinned, mtime, size, filepath in files:
            if total <= limit:
                break
            if time.time() - mtime < 2 * self._segment_seconds():
                continue
            try:
                os.remove(filepath)
                total -= size
                self._delete_recording_row(filepath)
                removed_protected += int(pinned)
            except Exception:
                pass
        if removed_protected or total > limit:
            logger.warning("Recording quota: deleted_event_segments=%s remaining_bytes=%s limit_bytes=%s",
                           removed_protected, total, limit)

    def _delete_recording_row(self, filepath):
        try:
            from app.models import RecordingModel
            RecordingModel.objects.filter(file_path=filepath).delete()
        except Exception:
            pass

    @staticmethod
    def _index_segments(stream_id, process, index):
        import csv
        from django.db import close_old_connections

        offset = 0
        while True:
            alive = process is not None and process.poll() is None
            complete = True
            try:
                if index.exists():
                    with index.open(encoding="utf-8") as listing:
                        listing.seek(offset)
                        while line := listing.readline():
                            if not line.endswith("\n"):
                                complete = False
                                break
                            RecordingManager._index_segment(stream_id, index.parent, next(csv.reader([line])))
                            offset = listing.tell()
            except Exception:
                complete = False
                logger.exception("Recording index failed stream=%s", stream_id)
            finally:
                close_old_connections()
            if not alive:
                if complete:
                    index.unlink(missing_ok=True)
                return
            time.sleep(1)

    @staticmethod
    def _index_segment(stream_id, directory, columns):
        from app.models import RecordingModel, StreamModel

        name, first, last = columns
        path = directory / Path(name).name
        if not path.is_file() or not StreamModel.objects.filter(pk=stream_id).exists():
            return
        start = datetime.strptime(path.stem.split("_", 1)[1], "%Y%m%d_%H%M%S")
        duration = max(0, float(last) - float(first))
        if duration:
            RecordingModel.objects.update_or_create(file_path=str(path), defaults={
                "stream_id": stream_id, "start_time": start, "end_time": start + timedelta(seconds=duration),
                "duration": duration, "file_size": path.stat().st_size,
            })


def get_recording_manager():
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = RecordingManager()
            _MANAGER.start()
        return _MANAGER
