"""Bridge the vendored console's ONVIF dialogs to the local ONVIF service."""

from urllib.parse import quote, urlsplit

from app.models import StreamModel
from app.services.onvif import OnvifError, discover, probe
from app.utils.GlobalUtils import g_session_key_user
from app.workflows.compat import CompatError


PREFIXES = ("Camera/Onvif", "Camera/onvif", "Camera/Gb28181", "Camera/gb28181")


def _user(request):
    return request.session.get(g_session_key_user) or None


def _require_staff(request):
    user = _user(request) or {}
    if not (user.get("is_superuser") or user.get("is_staff")):
        raise CompatError("此操作需要管理员权限")
    return user


def _int(value, label, default):
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise CompatError("%s必须是数字" % label) from None


def _error_code(message):
    text = str(message or "")
    if "认证" in text or "密码" in text or "401" in text:
        return "unauthorized"
    if "超时" in text:
        return "timeout"
    if "网络" in text or "连接" in text:
        return "network_error"
    if "地址" in text:
        return "invalid_endpoint"
    if "配置" in text or "Profile" in text or "profile" in text:
        return "no_profiles"
    return "stream_probe_failed"


def _resolution(profile):
    value = str(profile.get("resolution") or "").lower()
    if "x" not in value:
        return 0, 0
    width, _, height = value.partition("x")
    try:
        return int(width), int(height)
    except ValueError:
        return 0, 0


def _timeout(data, default_ms, maximum):
    try:
        value = float(data.get("timeoutMs") or default_ms)
    except (TypeError, ValueError):
        raise CompatError("超时时间必须是数字") from None
    return min(maximum, max(1.0, value / 1000.0))


def _profile(profile):
    width, height = _resolution(profile)
    return {
        "token": profile.get("token") or "",
        "name": profile.get("name") or "",
        "width": width,
        "height": height,
        "fps": float(profile.get("fps") or 0),
        "codec": profile.get("encoding") or "",
        "videoSourceToken": profile.get("videoSourceToken") or "",
        "url": profile.get("url") or "",
    }


def _discover(data):
    timeout = _timeout(data, 3000, 15.0)
    try:
        found = discover(timeout=timeout)
    except (OnvifError, ValueError) as exc:
        raise CompatError(str(exc)) from None
    rows = []
    for item in found:
        name = str(item.get("name") or "").strip() or "ONVIF " + str(item.get("ip") or "")
        scopes = "onvif://www.onvif.org/name/" + quote(name, safe="")
        rows.append({
            "endpoint": item.get("xaddr") or "",
            "endpoints": [item.get("xaddr") or ""],
            "uuid": item.get("endpoint") or "",
            "scopes": scopes,
            "ip": item.get("ip") or "",
            "name": name,
            "hardware": item.get("hardware") or "",
        })
    return {"success": True, "rows": rows}


def _probe(data):
    endpoint = str(data.get("endpoint") or data.get("xaddr") or "").strip()
    try:
        info = probe(endpoint, str(data.get("username") or ""),
                     str(data.get("password") or ""),
                     timeout=_timeout(data, 8000, 30.0))
    except (OnvifError, ValueError) as exc:
        raise CompatError(str(exc)) from None
    return {
        "success": True,
        "manufacturer": info.get("manufacturer") or "",
        "model": info.get("model") or "",
        "firmware": info.get("firmware") or "",
        "serial": info.get("serial") or "",
        "profiles": [_profile(profile) for profile in info.get("profiles") or []],
    }


def _save(request, data):
    user = _require_staff(request)
    endpoint = str(data.get("endpoint") or "").strip()
    token = str(data.get("profileToken") or "").strip()
    existing = None
    raw_channel = data.get("videoChannelId") or data.get("channelId") or ""
    if str(raw_channel).strip().isdigit():
        existing = StreamModel.objects.filter(pk=int(raw_channel)).first()
    username = str(data.get("username") or "")
    password = str(data.get("password") or "")
    if existing is not None:
        username = username or existing.pull_stream_username or ""
        password = password or existing.pull_stream_password or ""
    try:
        info = probe(endpoint, username, password, timeout=15)
    except (OnvifError, ValueError) as exc:
        raise CompatError(str(exc)) from None
    profile = next((item for item in info.get("profiles") or []
                    if str(item.get("token") or "") == token), None)
    if profile is None:
        raise CompatError("未找到选择的视频配置，请重新探测设备")
    url = str(profile.get("url") or "").strip()
    if not url:
        raise CompatError("设备没有返回可用的视频流地址")
    from app.workflows.device_api import ApiError, _onvif_add

    body = {
        "name": data.get("channelName") or data.get("name") or "ONVIF 摄像头",
        "url": url,
        "username": data.get("rtspUsername") or username,
        "password": data.get("rtspPassword") or password,
        "stream_id": raw_channel,
    }
    try:
        created = _onvif_add(body, user.get("id"))
    except ApiError as exc:
        raise CompatError(str(exc)) from None
    return {"success": True, "videoChannelId": str(created.get("id")),
            "id": created.get("id"), "channelId": created.get("id")}


def _get(data):
    source = str(data.get("source") or "").strip()
    stream = None
    if source:
        stream = StreamModel.objects.filter(pull_stream_url=source).first()
    if stream is None:
        return {"success": True, "username": "", "rtspUsername": "",
                "separateRtspCredentials": False, "hasPassword": False,
                "hasRtspPassword": False}
    try:
        host = urlsplit(stream.pull_stream_url).hostname or ""
    except ValueError:
        host = ""
    return {
        "success": True,
        "endpoint": "http://%s:%d" % (host, stream.onvif_port or 80) if host else "",
        "username": stream.pull_stream_username or "",
        "hasPassword": bool(stream.pull_stream_password),
        "rtspUsername": stream.pull_stream_username or "",
        "hasRtspPassword": bool(stream.pull_stream_password),
        "separateRtspCredentials": False,
        "channelName": stream.nickname or stream.name or "",
    }


def _gb28181(_data):
    return {"success": False, "error": "service_unavailable",
            "devices": [], "channels": [], "listening": False,
            "platform": {"id": "", "domain": "", "sipIp": "", "sipPort": 0}}


def _dispatch(request, endpoint, payload):
    action = str(endpoint or "").strip("/").split("/", 1)[-1].lower()
    data = dict(payload or {})
    if action == "onvifdiscover":
        return _discover(data)
    if action == "onvifprobe":
        return _probe(data)
    if action == "onvifsave":
        return _save(request, data)
    if action == "onvifget":
        return _get(data)
    if action == "gb28181manage":
        return _gb28181(data)
    raise CompatError("该 ONVIF 操作尚未接入：" + endpoint)


def handle(request, endpoint, payload):
    try:
        return _dispatch(request, endpoint, payload)
    except CompatError as exc:
        return {"success": False, "error": _error_code(exc), "message": str(exc)}
