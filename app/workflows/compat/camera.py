"""Camera endpoints for the vendored console.

The console calls cameras "video channels".  A channel maps 1:1 to
``StreamModel``; tasks shown on a channel are ``WorkflowBinding`` rows and are
not duplicated into the stream row.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch, Q

from app.models import StreamModel
from app.utils.GlobalUtils import g_session_key_user
from app.workflows.compat import CompatError, scope_streams, visible_stream_ids
from app.workflows.models import WorkflowBinding

PREFIXES = ("Camera/", "camera/", "videoDevice/")

_WRITE_ACTIONS = {
    "add", "update", "batchdelete", "addvideo",
}


def _user(request):
    session = getattr(request, "session", None) or {}
    try:
        return session.get(g_session_key_user)
    except AttributeError:
        return None


def _is_staff(request):
    user = _user(request)
    if isinstance(user, dict):
        return bool(user.get("is_staff") or user.get("is_superuser"))
    return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))


def _user_id(request):
    user = _user(request)
    value = user.get("id") if isinstance(user, dict) else getattr(user, "id", 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _require_staff(request):
    if not _is_staff(request):
        raise CompatError("需要管理员权限")


def _text(value, label, limit=200, required=False):
    if value is None:
        value = ""
    if not isinstance(value, (str, int, float)):
        raise CompatError(f"{label}格式不正确")
    value = str(value).strip()
    if required and not value:
        raise CompatError(f"请填写{label}")
    if len(value) > limit:
        raise CompatError(f"{label}不能超过 {limit} 个字符")
    return value


def _int_value(value, label, *, default=None, minimum=None, maximum=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise CompatError(f"{label}必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CompatError(f"{label}必须是整数") from None
    if minimum is not None and number < minimum:
        raise CompatError(f"{label}不能小于 {minimum}")
    if maximum is not None and number > maximum:
        raise CompatError(f"{label}不能大于 {maximum}")
    return number


def _all_values(payload, request, *keys):
    for key in keys:
        value = payload.get(key)
        if value is not None and value != "":
            return value
    if request is not None and request.method == "GET":
        for key in keys:
            value = request.GET.get(key)
            if value is not None and value != "":
                return value
    return None


def _ids(value, label="通道"):
    if value is None or value == "":
        return []
    if isinstance(value, (str, int)):
        raw = [item for item in str(value).split(",") if item.strip()]
    elif isinstance(value, list):
        raw = value
    else:
        raise CompatError(f"{label}编号格式不正确")
    result = []
    for item in raw:
        number = _int_value(item, f"{label}编号", minimum=1)
        if number not in result:
            result.append(number)
    return result


def _stream_url_parts(url):
    if not url:
        return "", 0, "", ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "", 0, "", ""
    try:
        port = parsed.port or 0
    except ValueError:
        port = 0
    return (parsed.hostname or "", port, unquote(parsed.username or ""),
            unquote(parsed.password or ""))


def _pull_type(channel_type, url):
    if str(url or "").startswith("usb://"):
        return 41
    mapping = {0: 1, 1: 4, 2: 1, 3: 0, 6: 41, 7: 21}
    return mapping.get(channel_type, 0)


def _channel_type(stream):
    if (stream.pull_stream_url or "").startswith("usb://"):
        return 6
    if (stream.pull_stream_url or "").startswith("upload://"):
        return 3
    mapping = {1: 0, 3: 0, 4: 1, 21: 7, 2: 0, 41: 6}
    return mapping.get(stream.pull_stream_type, 0)


def _usb_parts(url):
    if not str(url or "").startswith("usb://"):
        return "", ""
    try:
        parsed = urlsplit(url)
        index = parsed.netloc or (parsed.path or "").strip("/")
        tier = ""
        for part in (parsed.query or "").split("&"):
            if part.startswith("tier="):
                tier = part.split("=", 1)[1]
        return index, tier
    except ValueError:
        return "", ""


def _schedule_name(binding):
    overrides = binding.overrides if isinstance(binding.overrides, dict) else {}
    return overrides.get("scheduleName") or "全天候"


def _tasks_for(stream):
    rows = getattr(stream, "_console_bindings", None)
    if rows is None:
        rows = (WorkflowBinding.objects
                .filter(stream_id=stream.pk)
                .select_related("version__workflow")
                .order_by("id"))
    items = []
    for binding in rows:
        workflow = binding.version.workflow if binding.version_id else None
        if workflow is None or workflow.archived:
            continue
        items.append({
            "taskId": str(binding.pk),
            "algorithmId": str(workflow.pk),
            "algorithmCode": str(workflow.pk),
            "algorithmName": workflow.name,
            "status": 1 if binding.enabled else 0,
            "enableStatus": 1 if binding.enabled else 0,
            "statusText": "运行中" if binding.enabled else "已停止",
            "scheduleName": _schedule_name(binding),
        })
    return items


def _channel_row(stream):
    name = stream.nickname or stream.camera_name or stream.name or stream.code or f"#{stream.pk}"
    usb_index, usb_tier = _usb_parts(stream.pull_stream_url)
    return {
        "id": stream.pk,
        "videoChannelId": str(stream.pk),
        "channelId": str(stream.pk),
        "channelName": name,
        "channelType": _channel_type(stream),
        "channelStatus": 1 if stream.forward_state == 1 else 0,
        "channelCode": stream.code,
        "externalChannelNo": stream.code,
        "url": stream.pull_stream_url or "",
        "codec": "",
        "fps": "",
        "resolution": "",
        "statusReason": "",
        "usbDeviceIndex": usb_index,
        "usbResolutionTier": usb_tier,
        "taskList": _tasks_for(stream),
    }


def _query(request, payload):
    queryset = scope_streams(StreamModel.objects.all(), request, field="id")
    name = _text(_all_values(payload, request, "channelName", "name", "keyword"), "通道名称", 100)
    if name:
        queryset = queryset.filter(
            Q(nickname__icontains=name) | Q(camera_name__icontains=name)
            | Q(name__icontains=name) | Q(code__icontains=name)
        )
    status = _all_values(payload, request, "channelStatus", "status")
    if status not in (None, ""):
        status = _int_value(status, "通道状态")
        if status not in (-1, 0, 1):
            raise CompatError("通道状态只能是 0、1 或 -1")
        if status in (0, 1):
            queryset = queryset.filter(forward_state=status)
    page_num = _int_value(_all_values(payload, request, "pageNum", "page"), "页码",
                          default=1, minimum=1)
    page_size = _int_value(_all_values(payload, request, "pageSize", "size"), "每页数量",
                           default=10, minimum=1, maximum=10000)
    total = queryset.count()
    offset = (page_num - 1) * page_size
    queryset = queryset.prefetch_related(Prefetch(
        "workflow_bindings",
        queryset=WorkflowBinding.objects.select_related("version__workflow").order_by("id"),
        to_attr="_console_bindings",
    ))
    rows = [_channel_row(stream) for stream in queryset.order_by("sort", "id")[offset:offset + page_size]]
    return {
        "total": total,
        "list": rows,
        "rows": rows,
        "pageNum": page_num,
        "pageSize": page_size,
    }


def _stream_by_id(request, value, label="通道"):
    stream_id = _int_value(value, label, minimum=1)
    stream = StreamModel.objects.filter(pk=stream_id).first()
    if stream is None:
        raise CompatError("通道不存在")
    visible = visible_stream_ids(request)
    if visible is not None and stream.pk not in visible:
        raise CompatError("无权操作该摄像头")
    return stream


def _add(request, payload):
    _require_staff(request)
    channel_type = _int_value(payload.get("channelType"), "接入类型", default=0)
    if channel_type not in (0, 1, 2, 3, 6, 7):
        raise CompatError("不支持的接入类型")
    name = _text(payload.get("channelName") or payload.get("name"), "通道名称", 32, required=True)
    url = _text(payload.get("url"), "视频流地址", 2048)
    if not url and channel_type not in (3, 6):
        raise CompatError("请填写视频流地址")
    code = _text(payload.get("externalChannelNo") or payload.get("channelCode"), "通道编号", 50)
    code = code or uuid.uuid4().hex[:12]
    ip, port, username, password = _stream_url_parts(url)
    with transaction.atomic():
        stream = StreamModel(
            user_id=_user_id(request),
            sort=0,
            code=code,
            app="live",
            name=code,
            pull_stream_url=url,
            pull_stream_type=_pull_type(channel_type, url),
            pull_stream_transfer_mode=0,
            pull_stream_ip=ip,
            pull_stream_port=port,
            pull_stream_username=username,
            pull_stream_password=password,
            nickname=name,
            remark="",
            forward_state=0,
            is_audio=0,
            snap_filepath="",
            camera_name=name,
            camera_manufacturer="",
            camera_owner="",
            camera_model="",
            camera_device_id=code,
            camera_parent_id="",
            camera_civilcode="",
            add_type=10,
            state=0,
        )
        stream.save()
    return {"id": stream.pk, "videoChannelId": str(stream.pk), "channelId": str(stream.pk)}


def _update(request, payload):
    _require_staff(request)
    stream = _stream_by_id(
        request,
        payload.get("videoChannelId") or payload.get("channelId") or payload.get("id"))
    with transaction.atomic():
        if "channelName" in payload or "name" in payload:
            name = _text(payload.get("channelName") or payload.get("name"), "通道名称", 32, required=True)
            stream.nickname = name
            stream.camera_name = name
        if "channelType" in payload:
            channel_type = _int_value(payload.get("channelType"), "接入类型")
            if channel_type not in (0, 1, 2, 3, 6, 7):
                raise CompatError("不支持的接入类型")
        if "url" in payload:
            url = _text(payload.get("url"), "视频流地址", 2048)
            stream.pull_stream_url = url
            stream.pull_stream_type = _pull_type(
                _int_value(payload.get("channelType"), "接入类型", default=_channel_type(stream)) or 0, url)
            stream.pull_stream_ip, stream.pull_stream_port, stream.pull_stream_username, \
                stream.pull_stream_password = _stream_url_parts(url)
        if "externalChannelNo" in payload or "channelCode" in payload:
            stream.code = _text(
                payload.get("externalChannelNo") or payload.get("channelCode"),
                "通道编号", 50) or stream.code
        stream.save()
    return {"id": stream.pk, "videoChannelId": str(stream.pk)}


def _batch_delete(request, payload):
    _require_staff(request)
    stream_ids = _ids(payload.get("videoChannelIds") if "videoChannelIds" in payload else payload.get("ids"))
    if not stream_ids:
        raise CompatError("请选择要删除的通道")
    visible = visible_stream_ids(request)
    if visible is not None:
        stream_ids = [value for value in stream_ids if value in visible]
    with transaction.atomic():
        deleted, _ = StreamModel.objects.filter(pk__in=stream_ids).delete()
    return {"deleted": deleted}


def _add_video(request, payload):
    _require_staff(request)
    name = _text(payload.get("channelName"), "通道名称", 32, required=True)
    code = _text(payload.get("channelCode") or payload.get("externalChannelNo"), "通道编号", 50)
    code = code or uuid.uuid4().hex[:12]
    upload_id = _text(payload.get("uploadId"), "上传编号", 128, required=True)
    url = _text(payload.get("url"), "视频地址", 2048) or f"upload://{upload_id}"
    with transaction.atomic():
        stream = StreamModel(
            user_id=_user_id(request),
            sort=0,
            code=code,
            app="live",
            name=code,
            pull_stream_url=url,
            pull_stream_type=0,
            pull_stream_transfer_mode=0,
            pull_stream_ip="",
            pull_stream_port=0,
            pull_stream_username="",
            pull_stream_password="",
            nickname=name,
            remark="",
            forward_state=0,
            is_audio=0,
            snap_filepath="",
            camera_name=name,
            camera_manufacturer="",
            camera_owner="",
            camera_model="",
            camera_device_id=code,
            camera_parent_id="",
            camera_civilcode="",
            add_type=10,
            state=0,
        )
        stream.save()
    return {"id": stream.pk, "videoChannelId": str(stream.pk), "channelId": str(stream.pk)}


def _get_picture(request, payload):
    stream = _stream_by_id(
        request,
        payload.get("videoChannelId") or payload.get("channelId") or payload.get("id"))
    import cv2

    from app.workflows.debug import capture_stream_frame

    try:
        pixels = capture_stream_frame(stream, timeout=3.0)
    except Exception as exc:
        raise CompatError(f"抓图失败，请确认这路视频流在线：{exc}") from None
    ok, encoded = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise CompatError("图片编码失败")
    upload_root = Path(settings.BASE_DIR) / "static" / "upload"
    folder = upload_root / "edge_snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"stream-{stream.pk}-{int(time.time() * 1000)}.jpg"
    target = folder / filename
    target.write_bytes(encoded.tobytes())
    url = f"/upload/edge_snapshots/{filename}"
    return {"url": url, "path": url}


def _usb_list(request, payload):
    return {"rows": [], "list": [], "total": 0}


def _channel_detail(request, payload):
    code = _text(payload.get("channelCode") or payload.get("code"), "通道编号", 50, required=True)
    stream = StreamModel.objects.filter(code=code).order_by("id").first()
    if stream is None:
        raise CompatError("通道不存在")
    row = _channel_row(stream)
    return {"channelId": row["channelId"], "channelName": row["channelName"],
            "videoChannelId": row["videoChannelId"], "url": row["url"]}


_DISPATCH = {
    "query": _query,
    "page": _query,
    "add": _add,
    "update": _update,
    "batchdelete": _batch_delete,
    "addvideo": _add_video,
    "getpicture": _get_picture,
    "queryusbcameralist": _usb_list,
    "channel/detail": _channel_detail,
}


def handle(request, endpoint, payload):
    low = endpoint.lower().strip("/")
    if low.startswith("camera/"):
        action = low[len("camera/"):]
    elif low.startswith("videodevice/"):
        action = low[len("videodevice/"):]
    else:
        raise CompatError("未知的摄像头操作")
    handler = _DISPATCH.get(action)
    if handler is None:
        raise CompatError("该摄像头功能尚未接入：" + endpoint)
    return handler(request, payload)
