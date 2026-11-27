"""Durable, per-channel alarm notification delivery."""
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)
MAX_NOTIFICATION_ATTEMPTS = 8


def parse_event_types(raw):
    if isinstance(raw, (list, tuple)):
        return {str(item).strip() for item in raw if str(item).strip()}
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        value = [item.strip() for item in str(raw or "").split(",") if item.strip()]
    if not isinstance(value, list):
        return set()
    return {str(item).strip() for item in value if str(item).strip()}


def validate_endpoint(endpoint):
    parsed = urlsplit(str(endpoint or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("回调地址必须是有效的 HTTP/HTTPS URL")
    return parsed


def _metadata(alarm):
    try:
        value = json.loads(alarm.metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _public_base_url():
    value = str(os.environ.get("CHAOXI_PUBLIC_BASE_URL", "")).strip()
    if not value:
        try:
            from app.utils.GlobalUtils import g_config
            value = str(getattr(g_config, "publicBaseUrl", "") or "").strip()
            if not value:
                host = str(getattr(g_config, "externalHost", "") or "").strip()
                port = int(getattr(g_config, "adminPort", 0) or 0)
                if host and host not in ("0.0.0.0", "127.0.0.1"):
                    value = "http://%s:%d" % (host, port) if port else "http://%s" % host
        except Exception:
            value = ""
    return value.rstrip("/")


def public_evidence_url(alarm):
    base_url = _public_base_url()
    # Only advertise an image that the public endpoint will actually serve.
    if not base_url or not alarm.pk or alarm.evidence_status != "ready":
        return ""
    try:
        from django.conf import settings
        token = hmac.new(
            str(settings.SECRET_KEY).encode("utf-8"),
            ("alarm-evidence:%s" % alarm.pk).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    except Exception:
        return ""
    return "%s/alarm/openPublicEvidence?id=%s&token=%s" % (base_url, alarm.pk, token)


def public_clip_url(alarm):
    """报警前后录像的免登录链接（仅在摄像头开启了录像时给出）。"""
    base_url = _public_base_url()
    stream = getattr(alarm, "stream", None)
    if not base_url or not alarm.pk:
        return ""
    if int(getattr(stream, "record_enable", 0) or 0) not in (1, 2):
        return ""
    try:
        from django.conf import settings
        token = hmac.new(
            str(settings.SECRET_KEY).encode("utf-8"),
            ("alarm-clip:%s" % alarm.pk).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    except Exception:
        return ""
    return "%s/alarm/openPublicClip?id=%s&token=%s" % (base_url, alarm.pk, token)


def build_alarm_payload(alarm):
    metadata = _metadata(alarm)
    stream = getattr(alarm, "stream", None)
    occurred_at = timezone.localtime(alarm.timestamp) if timezone.is_aware(alarm.timestamp) else alarm.timestamp
    event_id = alarm.event_id or ("alarm-%s" % alarm.pk)
    evidence_url = public_evidence_url(alarm)
    base_url = _public_base_url()
    alarm_url = "%s/alarm/index?id=%s" % (base_url, alarm.pk) if base_url else ""
    description = alarm.description or metadata.get("alarm_reason") or ""
    return {
        "version": 1,
        "event": "alarm.notification",
        "event_id": event_id,
        "alarm_id": alarm.pk,
        "stream_id": alarm.stream_id,
        "stream_name": (stream.nickname or stream.name or "") if stream else "",
        "event_type": alarm.event_type,
        "occurred_at": occurred_at.isoformat(),
        "description": description,
        "zone_name": metadata.get("zone_name", ""),
        "biz_algorithm_id": metadata.get("biz_algorithm_id"),
        "biz_algorithm_name": metadata.get("biz_algorithm_name", ""),
        "verification_status": alarm.verification_status,
        "evidence_status": alarm.evidence_status,
        "review_status": alarm.review_status,
        "evidence_url": evidence_url,
        "clip_url": public_clip_url(alarm),
        "alarm_url": alarm_url,
        "metadata": metadata,
    }


def _notification_text(payload):
    lines = [
        "【AI 视频告警】%s" % (payload.get("stream_name") or ("摄像头 #%s" % payload.get("stream_id"))),
        "事件：%s" % (payload.get("event_type") or "alarm"),
    ]
    if payload.get("biz_algorithm_name"):
        lines.append("规则：%s" % payload["biz_algorithm_name"])
    if payload.get("zone_name"):
        lines.append("区域：%s" % payload["zone_name"])
    if payload.get("description"):
        lines.append("原因：%s" % payload["description"])
    lines.append("时间：%s" % (payload.get("occurred_at") or ""))
    lines.append("告警 ID：%s" % payload.get("alarm_id"))
    if payload.get("evidence_url"):
        lines.append("证据图：%s" % payload["evidence_url"])
    elif payload.get("alarm_url"):
        lines.append("查看详情：%s" % payload["alarm_url"])
    return "\n".join(lines)


def _markdown_text(payload):
    """钉钉/企微群机器人使用的 Markdown 正文。

    两个平台都支持 ``![alt](url)`` 内联图片，现场图会直接显示在聊天里。
    只有公网可达且证据图已就绪时才输出图片，避免出现裂图。
    """
    name = payload.get("stream_name") or ("摄像头 #%s" % payload.get("stream_id"))
    reason = payload.get("description") or "触发 AI 视频规则"
    lines = [
        "### 🚨 AI 视频告警",
        "",
        "> %s" % reason,
        "",
        "**摄像头：** %s" % name,
    ]
    if payload.get("biz_algorithm_name"):
        lines.append("**业务算法：** %s" % payload["biz_algorithm_name"])
    if payload.get("zone_name"):
        lines.append("**布控区域：** %s" % payload["zone_name"])
    if payload.get("event_type"):
        lines.append("**事件类型：** %s" % _event_name(payload["event_type"]))
    lines.append("**发生时间：** %s" % _format_occurred_at(payload.get("occurred_at")))
    lines.append("**告警编号：** #%s" % payload.get("alarm_id"))

    links = []
    if payload.get("alarm_url"):
        links.append("[查看告警详情](%s)" % payload["alarm_url"])
    if payload.get("clip_url"):
        links.append("[前后录像](%s)" % payload["clip_url"])

    evidence_url = payload.get("evidence_url")
    if evidence_url:
        lines.extend(["", "![现场图](%s)" % evidence_url])
    if links:
        lines.extend(["", " | ".join(links)])
    return "\n".join(lines)


def _format_occurred_at(value):
    """把 ISO 时间整理成 ``2026-11-25 07:27:33``，解析失败时原样返回。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        from datetime import datetime
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


EVENT_TYPE_NAMES = {
    "entered_zone": "进入区域",
    "loiter": "滞留告警",
    "line_count": "越线计数告警",
    "line_cross": "越线检测",
    "density": "密度报警",
    "absence": "离岗检测告警",
    "motion": "运动检测",
}


def _event_name(value):
    return EVENT_TYPE_NAMES.get(str(value or ""), str(value or ""))


def _stream_health_text(payload, markdown=False):
    recovered = payload.get("event_type") == "stream_recovered"
    title = "摄像头链路恢复" if recovered else "摄像头链路异常"
    name = payload.get("stream_name") or ("摄像头 #%s" % payload.get("stream_id"))
    lines = [
        ("### " + ("✅" if recovered else "⚠️") + " " + title) if markdown else "【%s】" % title,
        "",
        ("**摄像头：** " if markdown else "摄像头：") + name,
        ("**状态：** " if markdown else "状态：") + ("已恢复" if recovered else "异常"),
        ("**原因：** " if markdown else "原因：") + (payload.get("description") or ""),
        ("**时间：** " if markdown else "时间：") + _format_occurred_at(payload.get("occurred_at")),
    ]
    return "\n".join(line for line in lines if line is not None)


def _append_query(endpoint, values):
    parsed = urlsplit(endpoint)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(values)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _dingtalk_endpoint(endpoint, secret):
    if not secret:
        return endpoint
    timestamp = str(round(time.time() * 1000))
    string_to_sign = "%s\n%s" % (timestamp, secret)
    signature = base64.b64encode(
        hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    return _append_query(endpoint, {"timestamp": timestamp, "sign": signature})


def _feishu_signature(secret):
    timestamp = str(int(time.time()))
    string_to_sign = "%s\n%s" % (timestamp, secret)
    signature = base64.b64encode(
        hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
    ).decode("ascii")
    return timestamp, signature


def prepare_channel_request(channel, payload):
    channel_type = channel.channel_type
    body = dict(payload)
    endpoint = channel.endpoint
    headers = {"X-Idempotency-Key": "alarm:%s:channel:%s" % (payload.get("alarm_id"), channel.pk)}
    is_health = payload.get("event") == "stream.health"
    if channel_type == "wecom":
        content = _stream_health_text(payload, markdown=True) if is_health else _markdown_text(payload)
        body = {"msgtype": "markdown", "markdown": {"content": content}}
    elif channel_type == "dingtalk":
        content = _stream_health_text(payload, markdown=True) if is_health else _markdown_text(payload)
        if is_health:
            title = "摄像头链路通知 · %s" % (payload.get("stream_name") or "")
        else:
            title = "AI 视频告警 · %s" % (payload.get("stream_name") or "")
        body = {
            "msgtype": "markdown",
            "markdown": {"title": title.strip(" ·"), "text": content},
        }
        endpoint = _dingtalk_endpoint(endpoint, channel.secret)
    elif channel_type == "feishu":
        content = _stream_health_text(payload) if is_health else _notification_text(payload)
        body = {"msg_type": "text", "content": {"text": content}}
        if channel.secret:
            timestamp, signature = _feishu_signature(channel.secret)
            body["timestamp"] = timestamp
            body["sign"] = signature
    return endpoint, body, headers


def send_channel_payload(session, channel, payload):
    import requests

    endpoint, body, headers = prepare_channel_request(channel, payload)
    try:
        with session.post(
                endpoint, json=body, headers=headers,
                timeout=(2, max(1, int(channel.timeout_seconds or 5))),
                allow_redirects=False) as response:
            response_code = int(response.status_code)
            if not 200 <= response_code < 300:
                return False, "HTTP %s" % response_code, response_code
            try:
                response_data = response.json()
            except (ValueError, TypeError):
                response_data = None
            if isinstance(response_data, dict):
                if response_data.get("errcode") not in (None, 0):
                    return False, "errcode %s" % response_data.get("errcode"), response_code
                if "code" in response_data and response_data.get("code") not in (None, 0):
                    return False, "code %s" % response_data.get("code"), response_code
            return True, "", response_code
    except requests.RequestException as error:
        return False, type(error).__name__, 0


def matching_channels(alarm):
    from app.models import NotificationChannel

    stream = getattr(alarm, "stream", None)
    selected = [value for value in (getattr(stream, "notification_channel_ids", None) or [])
                if type(value) is int]
    if selected:
        # A camera-level selection is authoritative: operations can keep a
        # noisy workflow away from the global group without duplicating rules.
        channels = NotificationChannel.objects.filter(state=1, pk__in=selected)
    else:
        query = Q(camera_group__isnull=True)
        if stream is not None and stream.camera_group_id:
            query |= Q(camera_group_id=stream.camera_group_id)
        channels = NotificationChannel.objects.filter(state=1).filter(query)
    matched = []
    for channel in channels:
        event_types = parse_event_types(channel.event_types)
        if event_types and alarm.event_type not in event_types:
            continue
        matched.append(channel)
    return matched


def _is_duplicate(alarm, channel):
    from app.models import NotificationDelivery

    window = max(0, int(channel.dedup_seconds or 0))
    if not window or not alarm.stream_id:
        return False
    cutoff = alarm.timestamp - timedelta(seconds=window)
    return NotificationDelivery.objects.filter(
        channel=channel,
        alarm__stream_id=alarm.stream_id,
        alarm__event_type=alarm.event_type,
        alarm__timestamp__gte=cutoff,
        status__in=("pending", "sending", "retrying", "delivered"),
    ).exclude(alarm_id=alarm.pk).exists()


def enqueue_alarm_notifications(alarm, force=False):
    from app.models import NotificationDelivery

    if alarm.review_status == "pending" and alarm.notification_mode == "after_review" and not force:
        return []
    deliveries = []
    for channel in matching_channels(alarm):
        status = "pending" if force or not _is_duplicate(alarm, channel) else "suppressed"
        delivery, created = NotificationDelivery.objects.get_or_create(
            alarm=alarm,
            channel=channel,
            defaults={
                "channel_name": channel.name,
                "channel_type": channel.channel_type,
                "status": status,
                "next_attempt_at": timezone.now(),
                "last_error": "" if status == "pending" else "抑制窗口内已有同类通知",
            },
        )
        deliveries.append(delivery)
    return deliveries


def _due_deliveries(now):
    from app.models import NotificationDelivery

    return NotificationDelivery.objects.filter(
        status__in=("pending", "retrying", "sending"),
        next_attempt_at__lte=now,
    )


def deliver_notification_once(session):
    from app.models import NotificationDelivery

    now = timezone.now()
    delivery_id = _due_deliveries(now).order_by("next_attempt_at", "pk").values_list("pk", flat=True).first()
    if delivery_id is None:
        return False
    lease = uuid4().hex
    if not NotificationDelivery.objects.filter(pk=delivery_id).filter(
            status__in=("pending", "retrying", "sending")).update(
                status="sending", lease=lease, next_attempt_at=now + timedelta(seconds=60)):
        return False
    delivery = NotificationDelivery.objects.select_related("channel", "alarm", "alarm__stream").filter(
        pk=delivery_id, lease=lease).first()
    if delivery is None:
        return False
    channel = delivery.channel
    if channel is None:
        delivery.status = "failed"
        delivery.last_error = "通知渠道已删除"
        delivery.lease = ""
        delivery.save(update_fields=["status", "last_error", "lease"])
        return True
    if not channel.state:
        delivery.status = "disabled"
        delivery.last_error = "通知渠道已停用"
        delivery.lease = ""
        delivery.save(update_fields=["status", "last_error", "lease"])
        return True
    payload = build_alarm_payload(delivery.alarm)
    ok, error, response_code = send_channel_payload(session, channel, payload)
    delivery.attempts += 1
    delivery.last_response_code = response_code
    delivery.lease = ""
    now = timezone.now()
    if ok:
        delivery.status = "delivered"
        delivery.last_error = ""
        delivery.delivered_at = now
        delivery.save(update_fields=[
            "attempts", "last_response_code", "lease", "status", "last_error", "delivered_at",
        ])
    else:
        delivery.status = "failed" if delivery.attempts >= MAX_NOTIFICATION_ATTEMPTS else "retrying"
        delivery.last_error = str(error)[:200]
        delivery.next_attempt_at = now + timedelta(seconds=min(3600, 2 ** delivery.attempts))
        delivery.save(update_fields=[
            "attempts", "last_response_code", "lease", "status", "last_error", "next_attempt_at",
        ])
    return True


def test_channel(channel):
    import requests

    now = timezone.now()
    payload = {
        "version": 1,
        "event": "alarm.notification.test",
        "event_id": "test-%s" % uuid4().hex,
        "alarm_id": 0,
        "stream_id": 0,
        "stream_name": "通知渠道测试",
        "event_type": "test",
        "occurred_at": now.isoformat(),
        "description": "ChaoXi Insight 通知渠道连通性测试",
        "verification_status": "not_required",
        "evidence_status": "none",
        "review_status": "not_required",
        "evidence_url": "",
        "alarm_url": "",
        "metadata": {"test": True},
    }
    with requests.Session() as session:
        ok, error, response_code = send_channel_payload(session, channel, payload)
    channel.last_test_status = "passed" if ok else "failed"
    channel.last_test_at = now
    channel.last_error = "" if ok else str(error)[:200]
    channel.save(update_fields=["last_test_status", "last_test_at", "last_error"])
    return ok, channel.last_error, response_code


def notification_delivery_counts():
    from django.db.models import Count
    from app.models import NotificationDelivery

    return dict(NotificationDelivery.objects.values("status").annotate(total=Count("pk")).values_list("status", "total"))
