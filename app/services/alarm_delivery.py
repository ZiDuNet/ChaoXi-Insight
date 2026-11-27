import logging
import os
import threading
from datetime import timedelta
from uuid import uuid4

from app.utils.Database import close_idle_connections
from django.utils import timezone

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 8
_THREAD = None
_LOCK = threading.Lock()


def enqueue_delivery(alarm):
    from app.models import AlarmDelivery

    return AlarmDelivery.objects.get_or_create(alarm=alarm)[0]


def _due_deliveries(now):
    from app.models import AlarmDelivery

    return AlarmDelivery.objects.filter(status__in=("pending", "retrying", "sending"), next_attempt_at__lte=now)


def deliver_once(session, endpoint):
    from app.models import AlarmDelivery

    now = timezone.now()
    due = _due_deliveries(now)
    delivery_id = due.order_by("next_attempt_at", "pk").values_list("pk", flat=True).first()
    if delivery_id is None:
        return False
    lease = uuid4().hex
    if not due.filter(pk=delivery_id).update(status="sending", lease=lease,
                                              next_attempt_at=now + timedelta(seconds=60)):
        return False
    claimed = AlarmDelivery.objects.select_related("alarm").filter(pk=delivery_id, lease=lease)
    delivery = claimed.first()
    if delivery is None:
        return False

    import requests

    alarm = delivery.alarm
    event_id = alarm.event_id or f"alarm-{alarm.pk}"
    payload = {"version": 1, "event_id": event_id, "alarm_id": alarm.pk, "stream_id": alarm.stream_id,
               "type": alarm.event_type, "timestamp": alarm.timestamp.isoformat(),
               "verification_status": alarm.verification_status, "evidence_status": alarm.evidence_status,
               "review_status": alarm.review_status}
    error = ""
    try:
        with session.post(endpoint, json=payload, headers={"Idempotency-Key": event_id},
                          timeout=(2, 3), allow_redirects=False, stream=True) as response:
            if not 200 <= response.status_code < 300:
                error = f"HTTP {response.status_code}"
    except requests.RequestException as exc:
        error = type(exc).__name__
    attempts = delivery.attempts + 1
    now = timezone.now()
    if error:
        status = "failed" if attempts >= MAX_ATTEMPTS else "retrying"
        claimed.update(status=status, attempts=attempts, last_error=error, lease="",
                       next_attempt_at=now + timedelta(seconds=min(3600, 2 ** attempts)))
    else:
        claimed.update(status="delivered", attempts=attempts, last_error="", lease="", delivered_at=now)
    return True


def _run(endpoint):
    import requests
    from app.services.notification_service import deliver_notification_once

    wait = threading.Event()
    with requests.Session() as session:
        while True:
            close_idle_connections()
            try:
                delivered = bool(endpoint and deliver_once(session, endpoint))
                delivered = deliver_notification_once(session) or delivered
                if delivered:
                    continue
            except Exception:
                logger.exception("Alarm delivery failed")
            finally:
                close_idle_connections()
            wait.wait(0.5)


def start_alarm_delivery():
    global _THREAD

    endpoint = os.environ.get("CHAOXI_ALARM_WEBHOOK", "")
    if os.environ.get("CHAOXI_ALARM_DELIVERY_DISABLED", "").strip().lower() in ("1", "true", "yes", "on"):
        return
    with _LOCK:
        if _THREAD is None or not _THREAD.is_alive():
            _THREAD = threading.Thread(target=_run, args=(endpoint,), daemon=True, name="alarm-delivery")
            _THREAD.start()


def delivery_counts():
    from django.db.models import Count
    from app.models import AlarmDelivery
    from app.services.notification_service import notification_delivery_counts

    counts = dict(AlarmDelivery.objects.values("status").annotate(total=Count("pk")).values_list("status", "total"))
    for status, total in notification_delivery_counts().items():
        counts[status] = counts.get(status, 0) + total
    return counts
