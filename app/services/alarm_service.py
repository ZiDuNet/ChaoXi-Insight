"""报警事件写入"""
import json
import os
from datetime import datetime, timedelta
from uuid import uuid4

from django.db import transaction
from app.services.alarm_delivery import enqueue_delivery
from app.services.notification_service import enqueue_alarm_notifications

# 报警事件类型（与 pipeline.py _emit_biz_alarm 产生的事件类型对齐）
ALARM_EVENT_TYPES = (
    'entered_zone',   # AREA/DWELL 进入即报
    'loiter',         # AREA 滞留
    'dwell',          # DWELL 滞留
    'line_cross',     # LINE_CROSS 越线
    'line_count',     # LINE_COUNT 越线计数超阈值
    'direction',      # DIRECTION 方向入侵
    'density',        # DENSITY 密度报警
    'absence',
)

# One alarm episode per (stream, zone, business rule, track) must not be
# rewritten into the database on every sampling slot.  The pipeline already
# suppresses re-arming, but a process restart forgets that in-memory state and
# the spool can replay an old event.  Keep a short database-side floor that is
# cheap to evaluate (indexed lookup) and survives restarts.
_EPISODE_WINDOW_SEC = float(os.environ.get("CHAOXI_ALARM_EPISODE_WINDOW_SEC", "60"))

# These events belong to one tracked target.  De-duplicating them only by
# (stream, zone, rule) merges two different people walking through the same
# area within the window into a single alarm, which both hides real events and
# makes the review queue look as if detections are missing.  Region-level
# events (density / absence) intentionally stay zone-scoped.
_TRACKED_EVENT_TYPES = frozenset((
    "entered_zone", "loiter", "dwell", "line_cross", "line_count", "direction",
))


def _normalise_track_id(value):
    if value is None or value == "":
        return None
    return str(value).strip()


def _latest_episode_exists(event_id, stream_id, event_type, meta, dt):
    """``True`` when an equivalent alarm episode was already recorded."""
    from app.models import AlarmModel

    zone_id = meta.get("zone_id")
    biz_id = meta.get("biz_algorithm_id")
    if event_id is None or not (stream_id and event_type and zone_id is not None and biz_id is not None):
        return False
    track_scoped = event_type in _TRACKED_EVENT_TYPES
    track_id = _normalise_track_id(meta.get("track_id"))
    if track_scoped and track_id is None:
        # An older producer may omit the track ID.  Do not collapse unrelated
        # targets just because the key is unavailable.
        return False
    window_start = dt - timedelta(seconds=_EPISODE_WINDOW_SEC)
    recent = AlarmModel.objects.filter(
        stream_id=stream_id, event_type=event_type, timestamp__gte=window_start,
    ).order_by("-timestamp").values_list("metadata", flat=True)[:200]
    for raw in recent:
        try:
            item = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        if item.get("zone_id") != zone_id or item.get("biz_algorithm_id") != biz_id:
            continue
        if track_scoped and _normalise_track_id(item.get("track_id")) != track_id:
            continue
        return True
    return False


def write_alarm(event):
    """将 pipeline 上报的报警事件写入 AlarmModel。

    event 字段约定：
      stream_id, stream_code, type, track_id?, zone_id?, label?, timestamp(unix),
      description?, metadata?
    """
    from app.models import AlarmModel, StreamModel

    ts = event.get("timestamp")
    if isinstance(ts, (int, float)):
        dt = datetime.fromtimestamp(ts)
    elif isinstance(ts, str):
        dt = datetime.fromisoformat(ts)
    else:
        dt = datetime.now()
    sid = event.get("stream_id")
    meta = dict(event.get("metadata") or {})
    for key in ("zone_id", "label", "duration", "track_id", "boxes", "box", "snapshot_path", "evidence_path",
                "global_track_id", "biz_algorithm_id", "biz_algorithm_name", "alarm_reason", "zone_name",
                "flow_type", "rule_version", "model_id", "model_revision"):
        if key in event:
            meta[key] = event[key]
    fields = {
        "stream_id": sid if sid and StreamModel.objects.filter(id=sid).exists() else None,
        "event_type": event.get("type", "alarm"),
        "description": event.get("description", "")[:300],
        "timestamp": dt,
        "metadata": json.dumps(meta, ensure_ascii=False),
        "search_text": "%s %s %s %s" % (
            event.get("description", "") or "",
            event.get("alarm_reason", "") or "",
            event.get("zone_name", "") or "",
            event.get("biz_algorithm_name", "") or "",
        ),
        "verification_status": event.get("verification_status", "not_required"),
        "evidence_status": event.get("evidence_status", "legacy"),
        "notification_mode": event.get("notification_mode", "auto"),
    }
    if _latest_episode_exists(event.get("event_id"), fields["stream_id"], fields["event_type"], meta, dt):
        return None
    with transaction.atomic():
        alarm, created = AlarmModel.objects.get_or_create(event_id=event.get("event_id") or uuid4().hex, defaults=fields)
    # Notification fan-out touches more tables; running it after the insert
    # transaction commits keeps the SQLite write lock short even under a burst.
    if (created and not event.get("workflow_event_id") and alarm.notification_mode == "auto"
            and alarm.verification_status in ("not_required", "verified")):
        enqueue_alarm_notifications(alarm)
        if os.environ.get("CHAOXI_ALARM_WEBHOOK"):
            enqueue_delivery(alarm)
    return alarm
