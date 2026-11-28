"""JSON API for ONVIF device discovery, probing and camera registration.

The URL wiring is intentionally left to the caller; this module only provides
``api(request)``.  All actions require an authenticated staff account.
"""
from __future__ import annotations

import json
import logging
import uuid
from urllib.parse import urlsplit

from django.http import JsonResponse

from app.models import StreamModel
from app.services.onvif import OnvifError, discover, probe, test_stream

logger = logging.getLogger("workflows.device_api")

MAX_BODY = 2 << 20
SESSION_USER_KEY = "user"
APP_NAME_LIVE = "live"


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _ok(data=None):
    return JsonResponse({"ok": True, "data": data},
                        json_dumps_params={"ensure_ascii": False})


def _error(message, status=400):
    text = str(message)[:300] or "请求失败，请刷新后重试"
    return JsonResponse({"ok": False, "error": text}, status=status,
                        json_dumps_params={"ensure_ascii": False})


def _user(request):
    try:
        return request.session.get(SESSION_USER_KEY) or None
    except AttributeError:
        return None


def _staff(request):
    user = _user(request)
    return bool(user and (user.get("is_superuser") or user.get("is_staff")))


def _body(request):
    if request.method != "POST":
        raise ApiError("该操作必须使用 POST 请求", 405)
    if len(request.body) > MAX_BODY:
        raise ApiError("请求内容超过 2 MiB")
    try:
        value = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError("请求 JSON 格式不正确") from None
    if not isinstance(value, dict):
        raise ApiError("请求必须是 JSON 对象")
    return value


def _text(value, label, maximum, required=False, strip=True):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ApiError("%s必须是字符串" % label)
    text = value.strip() if strip else value
    if required and not text:
        raise ApiError("%s不能为空" % label)
    if len(text) > maximum:
        raise ApiError("%s不能超过 %d 个字符" % (label, maximum))
    return text


def _timeout(value, default, label="超时时间"):
    if value in (None, ""):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ApiError("%s必须是数字" % label) from None
    if number <= 0:
        raise ApiError("%s必须大于 0" % label)
    return number


def _parse_stream_url(value):
    text = _text(value, "视频流地址", 300, required=True)
    if any(character.isspace() for character in text):
        raise ApiError("视频流地址不能包含空格")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        raise ApiError("视频流地址格式不正确") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("rtsp", "rtsps", "rtmp", "rtmps", "http", "https") \
            or not parsed.hostname:
        raise ApiError("视频流地址必须是有效的 RTSP/RTMP/HTTP(S) 地址")
    host = parsed.hostname
    if len(host) > 50:
        raise ApiError("视频流地址中的主机名过长")
    if scheme in ("rtsp", "rtsps"):
        stream_type = 1
        port = port or 554
    elif scheme in ("rtmp", "rtmps"):
        stream_type = 2
        port = port or 1935
    else:
        port = port or (443 if scheme == "https" else 80)
        stream_type = 4 if parsed.path.lower().endswith(".m3u8") else 3
    if not 1 <= port <= 65535:
        raise ApiError("视频流端口不正确")
    return {"url": text, "type": stream_type, "host": host, "port": port}


def _new_code():
    for _ in range(8):
        code = "onvif-" + uuid.uuid4().hex[:16]
        if not StreamModel.objects.filter(code=code).exists():
            return code
    raise ApiError("生成摄像头编号失败，请重试", 500)


def _onvif_add(body, user_id):
    name = _text(body.get("name"), "设备名称", 50, required=True)
    parsed = _parse_stream_url(body.get("url"))
    username = _text(body.get("username"), "用户名", 50)
    password = _text(body.get("password"), "密码", 50, strip=False)

    raw_stream_id = body.get("stream_id")
    stream = None
    if raw_stream_id not in (None, ""):
        if isinstance(raw_stream_id, int) or (
                isinstance(raw_stream_id, str) and raw_stream_id.isdecimal()):
            stream = StreamModel.objects.filter(pk=int(raw_stream_id)).first()
            if stream is None and isinstance(raw_stream_id, str):
                stream = StreamModel.objects.filter(code=raw_stream_id.strip()).first()
        elif isinstance(raw_stream_id, str):
            stream = StreamModel.objects.filter(code=raw_stream_id.strip()).first()
        else:
            raise ApiError("stream_id 不正确")
        if stream is None:
            raise ApiError("摄像头不存在", 404)

    if stream is not None:
        stream.nickname = name
        stream.pull_stream_url = parsed["url"]
        stream.pull_stream_type = parsed["type"]
        stream.pull_stream_ip = parsed["host"]
        stream.pull_stream_port = parsed["port"]
        stream.pull_stream_username = username
        stream.pull_stream_password = password
        stream.save(update_fields=[
            "nickname", "pull_stream_url", "pull_stream_type", "pull_stream_ip",
            "pull_stream_port", "pull_stream_username", "pull_stream_password",
        ])
        return {"id": stream.pk, "code": stream.code, "name": stream.nickname,
                "updated": True}

    code = _new_code()
    stream = StreamModel(
        user_id=user_id,
        sort=0,
        code=code,
        app=APP_NAME_LIVE,
        name=code,
        pull_stream_url=parsed["url"],
        pull_stream_type=parsed["type"],
        pull_stream_transfer_mode=0,
        pull_stream_ip=parsed["host"],
        pull_stream_port=parsed["port"],
        pull_stream_username=username,
        pull_stream_password=password,
        nickname=name,
        remark="",
        forward_state=0,
        is_audio=0,
        snap_filepath="",
        camera_name=name,
        camera_manufacturer="ONVIF",
        camera_owner="",
        camera_model="",
        camera_device_id=code,
        camera_parent_id="",
        camera_civilcode="",
        add_type=10,
        state=0,
    )
    stream.save()
    return {"id": stream.pk, "code": stream.code, "name": stream.nickname}


def _dispatch(request, body):
    if body is None:
        action = request.GET.get("action", "")
        if action != "onvif_discover":
            raise ApiError("该操作必须使用 POST 请求", 405)
        timeout = _timeout(request.GET.get("timeout"), 3, "扫描超时时间")
        return _ok(discover(timeout=timeout))

    action = body.get("action") or request.GET.get("action", "")
    if action == "onvif_discover":
        timeout = _timeout(body.get("timeout"), 3, "扫描超时时间")
        return _ok(discover(timeout=timeout))
    if action == "onvif_probe":
        xaddr = _text(body.get("xaddr"), "ONVIF 地址", 300, required=True)
        username = _text(body.get("username"), "用户名", 50)
        password = _text(body.get("password"), "密码", 50, strip=False)
        return _ok(probe(xaddr, username, password))
    if action == "onvif_add":
        user = _user(request) or {}
        return _ok(_onvif_add(body, user.get("id")))
    if action == "stream_test":
        url = _text(body.get("url"), "视频流地址", 300, required=True)
        timeout = _timeout(body.get("timeout"), 5, "探测超时时间")
        return _ok(test_stream(url, timeout=timeout))
    if not action:
        raise ApiError("缺少 action 参数")
    raise ApiError("不支持的操作：%s" % action)


def api(request):
    if not _user(request):
        return _error("请先登录", 401)
    if not _staff(request):
        return _error("此操作需要管理员权限", 403)
    try:
        body = None if request.method == "GET" else _body(request)
        return _dispatch(request, body)
    except ApiError as error:
        return _error(error, error.status)
    except OnvifError as error:
        return _error(error)
    except (ValueError, TypeError) as error:
        return _error(str(error) or "参数不正确")
    except Exception:
        logger.exception("Device API failed")
        return _error("操作失败，请稍后重试", 500)
