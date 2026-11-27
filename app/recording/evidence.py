import os
from datetime import timedelta

from django.db.models import Exists, OuterRef
from django.utils import timezone


def _setting(name, default, maximum):
    try:
        return max(0, min(maximum, int(os.environ.get(name, default))))
    except ValueError:
        return default


def evidence_window():
    return (timedelta(seconds=_setting("CHAOXI_EVENT_PRE_SECONDS", 15, 120)),
            timedelta(seconds=_setting("CHAOXI_EVENT_POST_SECONDS", 30, 120)))


def recordings_for_event(alarm):
    from app.models import RecordingModel

    if alarm.stream_id is None:
        return RecordingModel.objects.none()
    before, after = evidence_window()
    return RecordingModel.objects.filter(stream_id=alarm.stream_id, start_time__lte=alarm.timestamp + after,
                                         end_time__gt=alarm.timestamp - before).order_by("start_time", "pk")


def protected_recordings(now=None):
    from app.models import AlarmModel, RecordingModel

    days = _setting("CHAOXI_EVENT_RETAIN_DAYS", 7, 365)
    if not days:
        return RecordingModel.objects.none()
    before, after = evidence_window()
    cutoff = (now or timezone.now()) - timedelta(days=days)
    alarms = AlarmModel.objects.filter(stream_id=OuterRef("stream_id"), timestamp__gte=cutoff).filter(
        timestamp__gte=OuterRef("start_time") - after, timestamp__lt=OuterRef("end_time") + before,
    ).exclude(verification_status="rejected").exclude(review_status="dismissed")
    return RecordingModel.objects.filter(end_time__gt=cutoff - before).filter(Exists(alarms))
