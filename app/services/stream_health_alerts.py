"""摄像头链路异常通知：连续异常 60 秒推送一次，恢复后再推送一次。"""
import logging
import threading
import time

logger = logging.getLogger("services.stream_health")

_THREAD = None
_STATE = {}
_LOCK = threading.Lock()
_UNHEALTHY = ("stalled", "degraded", "limited")
_GRACE_SEC = 60


def _wanted_channels():
    from app.models import NotificationChannel
    from app.services.notification_service import parse_event_types

    result = []
    for channel in NotificationChannel.objects.filter(state=1):
        types = parse_event_types(channel.event_types)
        if types and "stream_health" not in types:
            continue
        result.append(channel)
    return result


def _payload(item, recovered=False):
    name = item.get("name") or ("摄像头 #%s" % item.get("stream_id"))
    if recovered:
        event_type = "stream_recovered"
        description = "链路已恢复"
    else:
        event_type = "stream_unhealthy"
        description = "%s（%s）" % (item.get("state_label") or item.get("state") or "异常",
                                    item.get("reason") or "")
    return {
        "version": 1,
        "event": "stream.health",
        "event_id": "stream-%s-%s-%s" % (item.get("stream_id"), event_type, int(time.time())),
        "alarm_id": 0,
        "stream_id": item.get("stream_id"),
        "stream_name": name,
        "event_type": event_type,
        "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "description": description,
        "zone_name": "",
        "biz_algorithm_id": None,
        "biz_algorithm_name": "",
        "verification_status": "",
        "evidence_status": "",
        "review_status": "",
        "evidence_url": "",
        "alarm_url": "",
        "metadata": {
            "state": item.get("state"),
            "reason": item.get("reason"),
            "analysis_fps": item.get("analysis_fps"),
            "decode_fps": item.get("decode_fps"),
            "stalled_sec": item.get("stalled_sec"),
        },
    }


def _deliver(channels, payload):
    if not channels:
        return 0
    import requests
    from app.services.notification_service import send_channel_payload

    sent = 0
    with requests.Session() as session:
        for channel in channels:
            try:
                ok, detail, code = send_channel_payload(session, channel, payload)
            except Exception as exc:
                logger.warning("链路通知发送失败 %s: %s", channel.name, exc)
                continue
            if ok:
                sent += 1
            else:
                logger.warning("链路通知被拒绝 %s: %s (%s)", channel.name, detail, code)
    return sent


def notify_unhealthy(item, recovered=False):
    channels = _wanted_channels()
    return _deliver(channels, _payload(item, recovered=recovered)) if channels else 0


def evaluate(items, now=None, repeat_sec=1800):
    """纯函数式评估，返回本次需要发送的通知列表。"""
    now = now or time.time()
    events = []
    live = set()
    for item in items:
        sid = int(item.get("stream_id") or 0)
        if not sid:
            continue
        live.add(sid)
        zone_count = int(item.get("zone_count") or 0)
        unhealthy = zone_count > 0 and item.get("state") in (_UNHEALTHY + ("offline", "stopped"))
        record = _STATE.setdefault(sid, {"since": None, "sent_at": 0, "alerted": False})
        if unhealthy:
            record["since"] = record["since"] or now
            if now - record["since"] >= _GRACE_SEC:
                due = not record["alerted"] or (now - record["sent_at"] >= repeat_sec)
                if due:
                    events.append(("unhealthy", item))
                    record["alerted"] = True
                    record["sent_at"] = now
        else:
            if record.get("alerted"):
                events.append(("recovered", item))
            record["since"] = None
            record["alerted"] = False
            record["sent_at"] = 0
    for sid in list(_STATE):
        if sid not in live:
            _STATE.pop(sid, None)
    return events


def run_once():
    from app.utils.GlobalUtils import g_config
    if not bool(getattr(g_config, "streamAlertEnabled", True)):
        return []
    from app.services.runtime_status import all_status

    repeat_sec = max(60, int(getattr(g_config, "streamAlertRepeatSec", 1800) or 1800))
    with _LOCK:
        events = evaluate(all_status(), repeat_sec=repeat_sec)
    sent = []
    for kind, item in events:
        count = notify_unhealthy(item, recovered=(kind == "recovered"))
        sent.append({"stream_id": item.get("stream_id"), "kind": kind, "channels": count})
    return sent


def _loop():
    while True:
        try:
            run_once()
        except Exception:
            logger.exception("链路异常巡检失败")
        time.sleep(20)


def start_monitor():
    global _THREAD
    if _THREAD is not None and _THREAD.is_alive():
        return _THREAD
    _THREAD = threading.Thread(target=_loop, name="stream-health-alerts", daemon=True)
    _THREAD.start()
    logger.info("链路异常通知线程已启动")
    return _THREAD
