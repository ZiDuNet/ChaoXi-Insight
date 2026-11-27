"""Bound alarm history so a 24/7 appliance does not fill its disk.

Retention is deliberately explicit: ``0`` disables it.  Deleting an alarm also
removes its evidence file so the database and disk stay consistent.
"""

import logging
import os
import threading
import time
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger("services.alarm_retention")

_thread = None
_lock = threading.Lock()
_INTERVAL_SECONDS = 3600


def _config(name, default=0):
    try:
        from app.utils.GlobalUtils import g_config
        return max(0, int(getattr(g_config, name, default) or 0))
    except Exception:
        return default


def _delete_evidence(alarm):
    import json
    from app.views.AnalysisView import _delete_alarm_snapshot

    try:
        _delete_alarm_snapshot(alarm)
    except Exception:
        pass
    try:
        metadata = json.loads(alarm.metadata or "{}")
        relative = metadata.get("evidence_path") if isinstance(metadata, dict) else None
        from app.services.alarm_consumer import resolve_evidence_path
        path = resolve_evidence_path(relative)
        if path is not None and path.is_file():
            path.unlink()
    except (ValueError, TypeError, OSError):
        pass


def purge_expired():
    """Delete alarms outside the retention window and drop evidence files."""
    from app.models import AlarmModel

    days = _config("alarmRetainDays")
    maximum = _config("alarmRetainMax")
    orphan_sec = _config("alarmEvidenceOrphanHours") * 3600
    deleted = 0
    query = AlarmModel.objects.all()
    if days:
        cutoff = timezone.now() - timedelta(days=days)
        for alarm in query.filter(timestamp__lt=cutoff).iterator(chunk_size=200):
            _delete_evidence(alarm)
            alarm.delete()
            deleted += 1
    if maximum:
        keep = list(query.order_by("-timestamp").values_list("id", flat=True)[:maximum])
        for alarm in query.exclude(id__in=keep).iterator(chunk_size=200):
            _delete_evidence(alarm)
            alarm.delete()
            deleted += 1
    if orphan_sec:
        deleted += _purge_orphan_evidence(orphan_sec)
    if deleted:
        logger.info("alarm retention deleted %d records", deleted)
    return deleted


def _purge_orphan_evidence(min_age_sec):
    """Remove evidence images no alarm row points at.

    Evidence is written before the alarm row reaches SQLite.  If the writer
    crashes (or an alarm is de-duplicated after the image was saved), the file
    is orphaned: nothing lists it, so the retention pass above can never see
    it.  On a busy appliance those orphans reached several GB.  Scan for files
    older than ``min_age_sec`` that no alarm references and delete them.
    """
    import json
    import time
    from pathlib import Path

    from framework.settings import BASE_DIR
    from app.models import AlarmModel

    runtime_dir = Path(os.environ.get("CHAOXI_RUNTIME_DIR") or (BASE_DIR / ".runtime")).resolve()
    evidence_dir = runtime_dir / "evidence"
    if not evidence_dir.is_dir():
        return 0
    referenced = set()
    for (metadata,) in AlarmModel.objects.values_list("metadata").iterator(chunk_size=500):
        try:
            item = json.loads(metadata or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        for key in ("evidence_path", "snapshot_path"):
            value = item.get(key)
            if value:
                referenced.add(str(value).lstrip("./"))
    cutoff = time.time() - max(0, min_age_sec)
    removed = 0
    for path in evidence_dir.rglob("*"):
        if not path.is_file():
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
            relative = path.resolve().relative_to(runtime_dir).as_posix()
            if relative in referenced:
                continue
            path.unlink()
            removed += 1
        except (OSError, ValueError):
            continue
    if removed:
        logger.info("alarm retention removed %d orphan evidence files", removed)
    return removed


def retention_status():
    from app.models import AlarmModel

    days = _config("alarmRetainDays")
    maximum = _config("alarmRetainMax")
    oldest = AlarmModel.objects.order_by("timestamp").values_list("timestamp", flat=True).first()
    return {
        "retain_days": days,
        "retain_max": maximum,
        "count": AlarmModel.objects.count(),
        "oldest": oldest.isoformat() if oldest else None,
        "runtime_dir": os.environ.get("CHAOXI_RUNTIME_DIR", ""),
    }


def _loop():
    # Give migrations/seeding a moment, then work hourly without blocking Web.
    time.sleep(60)
    while True:
        try:
            purge_expired()
        except Exception:
            logger.exception("alarm retention pass failed")
        try:
            from app.workflows.retention import purge_expired as purge_workflows

            purge_workflows()
        except Exception:
            logger.exception("workflow retention pass failed")
        time.sleep(_INTERVAL_SECONDS)


def start_retention():
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        _thread = threading.Thread(target=_loop, name="alarm-retention", daemon=True)
        _thread.start()
        return True
