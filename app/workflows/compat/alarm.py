"""Alarm / event / linkage-strategy endpoints for the vendored console.

The cosmo-edge console has two related surfaces:

* ``Event/Page`` (also spelled ``event/page``) lists alarm records.  In this
  project the authoritative workflow record is :class:`WorkflowEvent`, so the
  query is mapped there.
* ``AlarmStrage/*`` manages linkage strategies.  This project has no separate
  linkage-strategy table, so a strategy is represented by a notification
  channel (:class:`NotificationChannel`).  The flow payload is kept alongside
  the channel's event filters in the existing JSON-backed ``event_types``
  field, which keeps the compatibility layer schema-free.
"""

from __future__ import annotations

import json
from datetime import datetime
from urllib.parse import urlsplit

from django.db.models import Q

from app.utils.GlobalUtils import g_session_key_user
from app.workflows.compat import CompatError, visible_stream_ids

PREFIXES = ("AlarmStrage/", "Alarm/", "alarm/", "Event/", "event/")

_PAGE_MAX = 500
_FLOW_KEY = "workFlow"
_EVENT_TYPES_KEY = "eventTypes"
_WRITE_ACTIONS = {"add", "update", "delete", "switch"}


def _session_user(request):
    session = getattr(request, "session", None) or {}
    try:
        return session.get(g_session_key_user) or None
    except AttributeError:
        return None


def _require_login(request):
    if not _session_user(request):
        raise CompatError("登录已过期")


def _staff(request):
    user = _session_user(request)
    if not isinstance(user, dict):
        return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))
    return bool(user.get("is_staff") or user.get("is_superuser"))


def _require_staff(request):
    _require_login(request)
    if not _staff(request):
        raise CompatError("需要管理员权限")


def _params(request, payload):
    data = dict(payload or {})
    try:
        for key in request.GET:
            data.setdefault(key, request.GET.get(key))
    except AttributeError:
        pass
    return data


def _int_value(value, default, *, minimum=None, maximum=None, label="参数"):
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CompatError("%s必须是整数" % label) from None
    if minimum is not None:
        number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def _bool_value(value, default=False):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _json_list(value):
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    if value in (None, ""):
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return [item.strip() for item in str(value).split(",") if item.strip()]
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return []


def _json_text(value, fallback):
    """Normalise a console JSON field that may arrive as str/list/dict."""
    if value in (None, ""):
        return fallback
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return fallback


def _parse_time(value):
    if value in (None, ""):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            number = float(value)
        except ValueError:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                raise CompatError("时间格式不正确") from None
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise CompatError("时间格式不正确") from None
    # The console sends epoch milliseconds; accept seconds for curl users.
    if abs(number) > 10 ** 11:
        number /= 1000.0
    try:
        return datetime.fromtimestamp(number)
    except (OverflowError, OSError, ValueError):
        raise CompatError("时间范围不正确") from None


def _channel_filter_data(channel):
    """Read filters + compatibility flow stored in ``event_types``."""
    raw = channel.event_types or "[]"
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = _json_list(raw)
    if isinstance(parsed, dict):
        flow = str(parsed.get(_FLOW_KEY) or parsed.get("workflow") or "").strip()
        event_types = _json_list(parsed.get(_EVENT_TYPES_KEY) or parsed.get("event_types") or [])
    else:
        flow = ""
        event_types = _json_list(parsed)
    return flow, event_types


def _synthetic_flow(channel):
    params = [
        {"key": "channelId", "value": str(channel.pk)},
        {"key": "channelType", "value": channel.channel_type or "webhook"},
        {"key": "endpoint", "value": channel.endpoint or ""},
    ]
    return json.dumps([
        {
            "flowActionId": "notify",
            "preFlowActionId": "-1",
            "actionId": "output",
            "actionName": "通知渠道",
            "configObject": {"params": params, "webConfig": {}},
        }
    ], ensure_ascii=False)


def _output_status(channel):
    if not channel.state:
        return "stopped"
    if not channel.endpoint:
        return "unmapped"
    return "ready"


def _channel_item(channel):
    flow, event_types = _channel_filter_data(channel)
    if not flow:
        flow = _synthetic_flow(channel)
    return {
        "id": str(channel.pk),
        "strategyId": str(channel.pk),
        "name": channel.name,
        "strategyName": channel.name,
        "status": bool(channel.state),
        "enabled": bool(channel.state),
        "workFlow": flow,
        "workFLoW": flow,
        "outputStatus": _output_status(channel),
        "channelType": channel.channel_type,
        "endpoint": channel.endpoint,
        "eventTypes": event_types,
    }


def _find_channel(value):
    from app.models import NotificationChannel

    channel_id = _int_value(value, 0, minimum=0, label="策略ID")
    channel = NotificationChannel.objects.filter(pk=channel_id).first() if channel_id else None
    if channel is None:
        raise CompatError("策略不存在或已被删除")
    return channel


def _strategy_payload(data, existing=None):
    from app.models import NotificationChannel

    name = str(data.get("name") or data.get("strategyName") or "").strip()
    if not name:
        raise CompatError("策略名称不能为空")
    if len(name) > 64:
        raise CompatError("策略名称不能超过 64 个字符")

    channel_type = str(
        data.get("channelType") or data.get("channel_type")
        or (existing.channel_type if existing is not None else "webhook")
    ).strip()
    if channel_type not in dict(NotificationChannel.TYPE_CHOICES):
        raise CompatError("不支持的通知渠道类型")

    endpoint = str(data.get("endpoint") or "").strip()
    if not endpoint and existing is not None:
        endpoint = existing.endpoint or ""
    if endpoint:
        parsed = urlsplit(endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise CompatError("回调地址必须是有效的 HTTP/HTTPS 地址")
    else:
        # A compat strategy is disabled until switched on.  It still needs a
        # valid channel row for later configuration from the notification UI.
        endpoint = "http://127.0.0.1/compat/linkage"

    if any(key in data for key in ("workFlow", "workflow", "flowTree")):
        flow = _json_text(data.get("workFlow", data.get("workflow", data.get("flowTree"))), "[]")
    elif existing is not None:
        flow, _ = _channel_filter_data(existing)
        flow = flow or "[]"
    else:
        flow = "[]"
    if len(flow.encode("utf-8")) > 2 << 20:
        raise CompatError("策略流程不能超过 2 MiB")

    if "eventTypes" in data or "event_types" in data:
        event_types = _json_list(data.get("eventTypes", data.get("event_types")))
    elif existing is not None:
        _, event_types = _channel_filter_data(existing)
    else:
        event_types = []
    stored_filters = json.dumps({_FLOW_KEY: flow, _EVENT_TYPES_KEY: sorted(set(event_types))},
                                ensure_ascii=False)
    values = {
        "name": name,
        "channel_type": channel_type,
        "endpoint": endpoint,
        "event_types": stored_filters,
        "dedup_seconds": _int_value(data.get("dedupSeconds"), 60, minimum=0, maximum=86400,
                                    label="通知抑制窗口"),
        "timeout_seconds": _int_value(data.get("timeoutSeconds"), 5, minimum=1, maximum=30,
                                      label="请求超时"),
    }
    return values


def _alarm_strategy_storages():
    from app.models import NotificationChannel

    channels = list(NotificationChannel.objects.order_by("id"))
    outputs = [{"channel": channel.pk, "status": _output_status(channel)} for channel in channels]
    options = [{"label": channel.name, "value": str(channel.pk)}
               for channel in channels if _output_status(channel) == "ready"]
    output_param = {
        "key": "outputChannel",
        "name": "输出通道",
        "type": "select",
        "defaultValue": options[0]["value"] if options else "",
        "options": options,
        "failedTip": "请选择告警输出通道",
    }
    strages = [
        {
            "id": "LA_AlarmData_Code",
            "businessCategory": "1",
            "actionType": "1",
            "actionName": "算法告警数据",
            "remark": "以本机产生的告警事件触发联动流程",
            "inputParamConfig": "[]",
        },
        {
            "id": "LA_AlarmOutput_Code",
            "businessCategory": "2",
            "actionType": "2",
            "actionName": "告警输出",
            "remark": "将联动结果推送到已配置的通知渠道",
            "inputParamConfig": json.dumps([output_param], ensure_ascii=False),
        },
    ]
    return {"strages": strages, "alarmOutputs": outputs}


def _alarm_strategy_page(data):
    from app.models import NotificationChannel

    page = _int_value(data.get("pageNum", data.get("page", 1)), 1, minimum=1, label="页码")
    size = _int_value(data.get("pageSize", data.get("limit", 10)), 10,
                      minimum=1, maximum=_PAGE_MAX, label="每页数量")
    query = NotificationChannel.objects.order_by("id")
    name = str(data.get("name") or data.get("keyword") or "").strip()
    if name:
        query = query.filter(name__icontains=name)
    total = query.count()
    start = (page - 1) * size
    items = [_channel_item(channel) for channel in query[start:start + size]]
    return {"total": total, "list": items, "tasks": items}


def _alarm_strategy_add(data):
    from app.models import NotificationChannel

    values = _strategy_payload(data)
    if NotificationChannel.objects.filter(name=values["name"]).exists():
        raise CompatError("策略名称已存在")
    channel = NotificationChannel.objects.create(secret="", state=0, **values)
    return {"id": str(channel.pk)}


def _alarm_strategy_update(data):
    from app.models import NotificationChannel

    channel = _find_channel(data.get("id"))
    values = _strategy_payload(data, existing=channel)
    if NotificationChannel.objects.filter(name=values["name"]).exclude(pk=channel.pk).exists():
        raise CompatError("策略名称已存在")
    for field, value in values.items():
        setattr(channel, field, value)
    channel.save()
    return {}


def _alarm_strategy_switch(data):
    channel = _find_channel(data.get("id"))
    enabled = data.get("switch", data.get("enabled", data.get("status")))
    channel.state = 1 if _bool_value(enabled, False) else 0
    channel.save(update_fields=("state", "last_update_time"))
    return {}


def _stream_name(stream):
    if stream is None:
        return ""
    return getattr(stream, "nickname", "") or getattr(stream, "name", "") or ("#%s" % stream.pk)


def _safe_data(event):
    value = event.data
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _asset_url(event):
    if not event.asset_id:
        return ""
    return "/workflow/image/%s" % event.asset_id


def _annotated_url(event):
    if not event.asset_id:
        return ""
    return "/workflow/image/%s?annotate=1" % event.asset_id


def _event_row(event):
    data = _safe_data(event)
    asset_url = _asset_url(event)
    full_picture = (data.get("full_picture") or data.get("fullPicture")
                    or data.get("snapshot_url") or data.get("snapshotUrl") or asset_url)
    # Operators expect the evidence image to show the detection boxes and the
    # fence/line that triggered the alarm.  The original frame stays available
    # as ``fullPicture`` so the console can still offer an unannotated view.
    detected_picture = (data.get("detected_picture") or data.get("detectedPicture")
                        or data.get("annotated_url") or data.get("annotatedUrl")
                        or _annotated_url(event))
    original_picture = (data.get("orig_picture") or data.get("origPicture")
                        or data.get("original_url") or data.get("originalUrl") or full_picture)
    report_status = data.get("report_status", data.get("reportStatus"))
    if report_status is None:
        report_status = 1 if str(event.status).lower() in {
            "delivered", "reported", "notified", "sent", "confirmed"
        } else 0
    prop = data.get("property")
    if isinstance(prop, str):
        try:
            json.loads(prop)
            property_text = prop
        except ValueError:
            property_text = json.dumps({"property": prop}, ensure_ascii=False)
    elif prop is not None:
        property_text = json.dumps(prop, ensure_ascii=False)
    else:
        property_text = json.dumps(data, ensure_ascii=False)
    return {
        "id": event.pk,
        "category": str(data.get("category") or data.get("algorithmCategory") or "2"),
        "algorithmCode": str(data.get("algorithm_code") or data.get("biz_algorithm_id") or event.kind),
        "algorithmName": str(data.get("biz_algorithm_name") or data.get("algorithm_name")
                             or event.title or event.kind),
        "timestamp": int(event.occurred_at.timestamp() * 1000) if event.occurred_at else 0,
        "cameraId": event.stream_id or 0,
        "cameraOutId": str(data.get("camera_out_id") or ""),
        "cameraName": _stream_name(event.stream),
        "channelName": _stream_name(event.stream),
        "areaId": str(data.get("zone_id") or data.get("area_id") or ""),
        "areaName": str(data.get("zone_name") or data.get("area_name") or ""),
        "reportStatus": 1 if str(report_status) in {"1", "true", "True"} else 0,
        "trackId": str(data.get("track_id") or data.get("trackId") or ""),
        "detectedPicture": detected_picture,
        "fullPicture": full_picture,
        "origPicture": original_picture,
        "video": data.get("video") or data.get("video_url") or data.get("videoUrl") or "",
        "property": property_text,
        "targets": data.get("targets") or [],
        "kind": event.kind,
        "title": event.title,
        "severity": event.severity,
        "level": event.severity,
        "status": event.status,
    }


def _event_page(request, data):
    from app.workflows.models import WorkflowEvent

    page = _int_value(data.get("pageNum", data.get("page", 1)), 1, minimum=1, label="页码")
    size = _int_value(data.get("pageSize", data.get("limit", 10)), 10,
                      minimum=1, maximum=_PAGE_MAX, label="每页数量")
    query = WorkflowEvent.objects.select_related("stream", "asset")
    visible = visible_stream_ids(request)
    if visible is not None:
        # Events without a camera come from offline trials and manual imports;
        # they carry no owner, so hiding them would break the shared library.
        query = query.filter(Q(stream_id__in=visible) | Q(stream_id__isnull=True))
    query = query.order_by("-occurred_at", "-id")

    begin = _parse_time(data.get("timeBegin", data.get("startTime", data.get("beginTime"))))
    end = _parse_time(data.get("timeEnd", data.get("endTime")))
    if begin:
        query = query.filter(occurred_at__gte=begin)
    if end:
        query = query.filter(occurred_at__lte=end)

    name = str(data.get("videoChannelName") or data.get("cameraName") or data.get("channelName")
               or data.get("streamName") or "").strip()
    if name:
        query = query.filter(Q(stream__nickname__icontains=name) | Q(stream__name__icontains=name))

    stream_id = data.get("cameraId", data.get("streamId", data.get("channelId")))
    if stream_id not in (None, ""):
        query = query.filter(stream_id=_int_value(stream_id, 0, minimum=0, label="摄像头ID"))

    kinds = _json_list(data.get("kinds") or data.get("eventTypes") or data.get("types"))
    single_kind = str(data.get("kind") or data.get("eventType") or data.get("type") or "").strip()
    if single_kind and single_kind.lower() not in {"all", "0"}:
        kinds.append(single_kind)
    if kinds:
        query = query.filter(kind__in=sorted(set(kinds)))

    report_status = data.get("reportStatus")
    if report_status not in (None, ""):
        wanted = _bool_value(report_status, False)
        if wanted:
            query = query.filter(status__in=("delivered", "reported", "notified", "sent", "confirmed"))
        else:
            query = query.exclude(status__in=("delivered", "reported", "notified", "sent", "confirmed"))

    total = query.count()
    start = (page - 1) * size
    rows = [_event_row(event) for event in query[start:start + size]]
    return {"total": total, "rows": rows, "list": rows}


def _event_delete(request, data):
    from app.workflows.models import WorkflowEvent

    ids = data.get("ids")
    if ids in (None, ""):
        single = data.get("id")
        ids = [single] if single not in (None, "") else []
    ids = [str(item) for item in ids] if isinstance(ids, (list, tuple)) else _json_list(ids)
    if not ids:
        raise CompatError("请选择要删除的事件")
    query = WorkflowEvent.objects.filter(pk__in=ids)
    visible = visible_stream_ids(request)
    if visible is not None:
        query = query.filter(Q(stream_id__in=visible) | Q(stream_id__isnull=True))
    existing = set(query.values_list("pk", flat=True))
    WorkflowEvent.objects.filter(pk__in=existing).delete()
    return {
        "deletedIds": sorted(existing),
        "missingIds": [item for item in ids if item not in existing],
        "failedItems": [],
    }


def _alarm_group(request, action, data):
    if action == "page":
        return _event_page(request, data)
    if action in ("layareviewpage", "layareview"):
        return {
            "total": 0,
            "rows": [],
            "list": [],
            "format": "typed-v1",
            "audit_runtime": {"state": "unavailable"},
            "automatic_filtering": False,
        }
    if action == "querypassengerflownumber":
        return {"totalCount": 0, "numberList": []}
    if action == "delete":
        _require_staff(request)
        return _event_delete(request, data)
    if action in ("exportalarm", "export"):
        raise CompatError("事件导出暂未接入，请使用工作流事件页面导出")
    raise CompatError("该功能尚未接入：Alarm/%s" % action)


def _event_group(request, action, data):
    if action == "page":
        return _event_page(request, data)
    if action in ("layareviewpage", "layareview", "querypassengerflownumber"):
        return _alarm_group(request, action, data)
    if action == "delete":
        _require_staff(request)
        return _event_delete(request, data)
    if action in ("exportalarm", "export"):
        return _alarm_group(request, action, data)
    raise CompatError("该功能尚未接入：Event/%s" % action)


def _strategy_group(request, action, data):
    if action == "storages":
        return _alarm_strategy_storages()
    if action == "page":
        return _alarm_strategy_page(data)
    if action in _WRITE_ACTIONS:
        _require_staff(request)
        if action == "add":
            return _alarm_strategy_add(data)
        if action == "update":
            return _alarm_strategy_update(data)
        if action == "switch":
            return _alarm_strategy_switch(data)
        if action == "delete":
            channel = _find_channel(data.get("id"))
            channel.delete()
            return {}
    raise CompatError("该功能尚未接入：AlarmStrage/%s" % action)


def handle(request, endpoint, payload):
    _require_login(request)
    data = _params(request, payload)
    path = str(endpoint or "").strip().strip("/")
    group, _, action = path.partition("/")
    group = group.lower()
    action = action.strip("/").lower()
    if group == "alarmstrage":
        return _strategy_group(request, action, data)
    if group == "event":
        return _event_group(request, action, data)
    if group == "alarm":
        return _alarm_group(request, action, data)
    raise CompatError("该功能尚未接入：%s" % endpoint)
