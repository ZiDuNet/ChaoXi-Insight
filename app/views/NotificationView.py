"""Notification channel administration and delivery observability."""
import json
import os

from django.db import transaction
from django.db.models import Count
from django.shortcuts import render
from django.utils import timezone

from app.models import CameraGroup, NotificationChannel, NotificationDelivery
from app.services.notification_service import (
    notification_delivery_counts, parse_event_types, test_channel, validate_endpoint,
)
from app.views.ViewsBase import *


EVENT_STATUSES = ("pending", "sending", "retrying", "delivered", "failed", "suppressed", "disabled")


def notification_index(request):
    return render(request, "app/alarm/notifications.html", {})


def _channel_dict(channel, delivery_counts=None):
    return {
        "id": channel.pk,
        "name": channel.name,
        "channel_type": channel.channel_type,
        "endpoint": channel.endpoint,
        "secret_configured": bool(channel.secret),
        "camera_group_id": channel.camera_group_id,
        "camera_group_name": channel.camera_group.name if channel.camera_group else "",
        "event_types": sorted(parse_event_types(channel.event_types)),
        "dedup_seconds": channel.dedup_seconds,
        "timeout_seconds": channel.timeout_seconds,
        "state": channel.state,
        "last_test_status": channel.last_test_status,
        "last_test_at": channel.last_test_at,
        "last_error": channel.last_error,
        "delivery_counts": delivery_counts or {},
    }


def _parse_int(value, default=0, minimum=0, maximum=86400):
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def _parse_id(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if 0 <= number <= 999999999999999999 else 0


def api_openNotificationChannels(request):
    if request.method not in ("GET", "POST") or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后管理通知渠道"})
    if request.method == "GET":
        channels = list(NotificationChannel.objects.select_related("camera_group").order_by("id"))
        counts = {}
        for row in NotificationDelivery.objects.values("channel_id", "status").annotate(total=Count("pk")):
            counts.setdefault(row["channel_id"], {})[row["status"]] = row["total"]
        return f_responseJson({
            "code": 1000,
            "msg": LANG_VIEWS_T(request, "msg_success"),
            "data": [_channel_dict(channel, counts.get(channel.pk, {})) for channel in channels],
            "summary": notification_delivery_counts(),
            "env_webhook_configured": bool(os.environ.get("CHAOXI_ALARM_WEBHOOK")),
            "groups": list(CameraGroup.objects.filter(state=1).values("id", "name").order_by("sort", "id")),
        })

    params = f_parsePostParams(request)
    action = str(params.get("action", "save")).strip()
    try:
        if action == "delete":
            channel_id = _parse_id(params.get("id"))
            channel = NotificationChannel.objects.get(pk=channel_id)
            with transaction.atomic():
                NotificationDelivery.objects.filter(
                    channel=channel, status__in=("pending", "sending", "retrying")
                ).update(status="disabled", last_error="通知渠道已删除", next_attempt_at=timezone.now())
                channel.delete()
            return f_responseJson({"code": 1000, "msg": "通知渠道已删除，历史投递记录保留"})

        channel_id = _parse_id(params.get("id"))
        channel = NotificationChannel.objects.filter(pk=channel_id).first() if channel_id else None
        if action == "toggle":
            if channel is None:
                raise ValueError("通知渠道不存在")
            channel.state = 0 if channel.state else 1
            channel.save(update_fields=["state", "last_update_time"])
            return f_responseJson({"code": 1000, "msg": "通知渠道已启用" if channel.state else "通知渠道已停用"})

        name = str(params.get("name", "")).strip()
        channel_type = str(params.get("channel_type", "webhook")).strip()
        endpoint = str(params.get("endpoint", "")).strip()
        if not name or len(name) > 64:
            raise ValueError("渠道名称必填且不超过 64 字")
        if channel_type not in dict(NotificationChannel.TYPE_CHOICES):
            raise ValueError("不支持的通知渠道类型")
        validate_endpoint(endpoint)
        if NotificationChannel.objects.filter(name=name).exclude(pk=channel_id or None).exists():
            raise ValueError("渠道名称已存在")
        camera_group_id = _parse_id(params.get("camera_group_id"))
        if camera_group_id and not CameraGroup.objects.filter(pk=camera_group_id).exists():
            raise ValueError("适用摄像头分组不存在")
        event_types = parse_event_types(params.get("event_types", "[]"))
        secret = str(params.get("secret", "")).strip()
        if params.get("clear_secret") == "1":
            secret = ""
        values = {
            "name": name,
            "channel_type": channel_type,
            "endpoint": endpoint,
            "camera_group_id": camera_group_id or None,
            "event_types": json.dumps(sorted(event_types), ensure_ascii=False),
            "dedup_seconds": _parse_int(params.get("dedup_seconds"), default=60, maximum=86400),
            "timeout_seconds": _parse_int(params.get("timeout_seconds"), default=5, minimum=1, maximum=30),
            "state": 1 if str(params.get("state", "1")) in ("1", "true", "on") else 0,
        }
        if channel is None:
            channel = NotificationChannel.objects.create(secret=secret, **values)
            message = "通知渠道已创建"
        else:
            if secret or params.get("clear_secret") == "1":
                values["secret"] = secret
            for field, value in values.items():
                setattr(channel, field, value)
            channel.save()
            message = "通知渠道已保存"
        return f_responseJson({"code": 1000, "msg": message, "id": channel.pk})
    except NotificationChannel.DoesNotExist:
        return f_responseJson({"code": 0, "msg": "通知渠道不存在"})
    except Exception as error:
        return f_responseJson({"code": 0, "msg": str(error)})


def api_openNotificationTest(request):
    if request.method != "POST" or not f_sessionReadUserId(request):
        return f_responseJson({"code": 0, "msg": "请登录后测试通知渠道"})
    params = f_parsePostParams(request)
    channel_id = _parse_id(params.get("id"))
    channel = NotificationChannel.objects.filter(pk=channel_id).first()
    if channel is None:
        return f_responseJson({"code": 0, "msg": "通知渠道不存在"})
    ok, error, response_code = test_channel(channel)
    return f_responseJson({
        "code": 1000 if ok else 0,
        "msg": "测试消息已发送" if ok else ("测试失败：%s" % error),
        "response_code": response_code,
    })


def api_openNotificationDeliveries(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后查看通知投递"})
    status = str(request.GET.get("status", "")).strip()
    alarm_id = str(request.GET.get("alarm_id", "")).strip()
    query = NotificationDelivery.objects.select_related("alarm", "alarm__stream", "channel").order_by("-id")
    if status in EVENT_STATUSES:
        query = query.filter(status=status)
    if alarm_id.isdecimal():
        query = query.filter(alarm_id=int(alarm_id))
    try:
        limit = max(1, min(200, int(request.GET.get("limit", 80))))
    except (TypeError, ValueError):
        limit = 80
    data = []
    for delivery in query[:limit]:
        data.append({
            "id": delivery.pk,
            "alarm_id": delivery.alarm_id,
            "stream_name": (delivery.alarm.stream.nickname if delivery.alarm.stream else ""),
            "event_type": delivery.alarm.event_type,
            "occurred_at": delivery.alarm.timestamp,
            "channel_id": delivery.channel_id,
            "channel_name": delivery.channel_name,
            "channel_type": delivery.channel_type,
            "status": delivery.status,
            "attempts": delivery.attempts,
            "last_error": delivery.last_error,
            "last_response_code": delivery.last_response_code,
            "next_attempt_at": delivery.next_attempt_at,
            "delivered_at": delivery.delivered_at,
        })
    return f_responseJson({
        "code": 1000,
        "msg": LANG_VIEWS_T(request, "msg_success"),
        "data": data,
        "summary": notification_delivery_counts(),
    })


def api_openNotificationRetry(request):
    if request.method != "POST" or not f_sessionReadUserId(request):
        return f_responseJson({"code": 0, "msg": "请登录后重试通知"})
    params = f_parsePostParams(request)
    delivery_id = _parse_id(params.get("delivery_id"))
    changed = NotificationDelivery.objects.filter(
        pk=delivery_id, channel__isnull=False, status__in=("failed", "suppressed", "disabled"),
    ).update(
        status="pending", next_attempt_at=timezone.now(), attempts=0, last_error="", lease="",
        last_response_code=0,
    )
    return f_responseJson({"code": 1000 if changed else 0, "msg": "已重新排队" if changed else "该投递当前不可重试"})
