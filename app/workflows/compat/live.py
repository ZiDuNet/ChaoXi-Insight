"""Live preview endpoints for the vendored console.

Playback still uses the existing ZLMediaKit output path; this module only maps
the console's request/keepalive/stop contract onto the local stream registry.
"""

import logging
import time
from urllib.parse import urlsplit

from app.models import StreamModel
from app.utils.GlobalUtils import g_zlm
from app.workflows.compat import CompatError, visible_stream_ids


logger = logging.getLogger("workflows.compat.live")
PREFIXES = ("LiveStream/", "livestream/")
SUPPORTED = ("rtsp://", "rtsps://", "rtmp://", "rtmps://", "http://", "https://")


def _stream(request, payload):
    value = payload.get("channelId") or payload.get("videoChannelId") or payload.get("id")
    try:
        stream_id = int(value)
    except (TypeError, ValueError):
        raise CompatError("通道编号不正确") from None
    stream = StreamModel.objects.filter(pk=stream_id).first()
    visible = visible_stream_ids(request)
    if stream is None or (visible is not None and stream.pk not in visible):
        raise CompatError("通道不存在")
    return stream


def _ensure_proxy(stream):
    if stream.forward_state == 1 and _media_online(stream):
        return
    source = str(stream.pull_stream_url or "").lower()
    if source.startswith(("usb://", "upload://")) or not source.startswith(SUPPORTED):
        return
    try:
        from app.utils.GlobalUtils import GlobalUtils

        ok, message = GlobalUtils.addStreamProxy(stream)
    except Exception as exc:
        logger.warning("live proxy start failed stream=%s: %s", stream.pk, exc)
        return
    if ok or _media_online(stream):
        stream.forward_state = 1
        stream.save(update_fields=("forward_state",))
    _wait_media_online(stream, timeout=2.0)


def _media_online(stream):
    """Check ZLM rather than trusting the persisted ``forward_state``.

    ZLM forgets proxies when it restarts while the database still says
    ``forward_state=1``; without this check the console returns a URL for a
    stream that will never appear.
    """
    try:
        medias = g_zlm.getMediaList()
    except Exception:
        return False
    return any(media.get("app") == stream.app and media.get("name") == stream.name
               for media in medias)


def _wait_media_online(stream, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _media_online(stream):
            return True
        time.sleep(0.2)
    return False


def _playback_name(stream, app, name):
    """Return an H.264 stream name for browsers.

    ZLMediaKit keeps the original HEVC stream for analysis and can expose a
    transparent H.264 copy for the console.  Browsers cannot decode HEVC via
    flv.js, so previewing the source would only show "no signal".
    """
    try:
        info = g_zlm.getMediaInfo(app=app, name=name)
    except Exception:
        return name
    codec = info.get("video_codec_name", "")
    if not info.get("success") or not g_zlm.is_hevc_codec(codec):
        return name
    ok, _message, compat_name = g_zlm.ensureH264Compat(
        app=app, name=name, codec_name=codec)
    return compat_name if ok else name


def _loopback_proxy_url(request, app, name):
    """Use the same-origin media proxy when the console is opened locally.

    A deployment may configure a public media domain, which is not reachable
    from a 127.0.0.1 test session.  The signed ``/media/zlmedia`` route has the
    same playback semantics and avoids cross-origin/CORS issues.
    """
    host = (request.get_host() or "").split(":")[0].strip("[]").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None
    path = "%s/%s.live.flv" % (app, name)
    return "%s://%s/media/zlmedia/%s%s" % (
        request.scheme, request.get_host(), path, g_zlm._media_sign_query(path),
    )


def _split_url(url, request):
    parsed = urlsplit(url)
    scheme = parsed.scheme or request.scheme
    host = parsed.hostname or ""
    if parsed.scheme:
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
    else:
        host_header = request.get_host()
        try:
            port = urlsplit("//" + host_header).port
        except ValueError:
            port = None
        port = port or int(request.get_port() or (443 if scheme == "https" else 80))
        path = url if url.startswith("/") else "/" + url
    return {"path": path, "port": port, "url": url, "host": host, "scheme": scheme}


def _request_live(request, payload):
    stream = _stream(request, payload)
    _ensure_proxy(stream)
    app = stream.app or "live"
    name = stream.name or stream.code
    name = _playback_name(stream, app, name)
    url = _loopback_proxy_url(request, app, name)
    if not url:
        try:
            url = g_zlm.get_httpFlvUrl(
                app, name,
                request_ip=request.META.get("REMOTE_ADDR"),
                request_scheme=request.scheme,
                request_host=request.get_host(),
            )
        except Exception as exc:
            logger.warning("live url build failed stream=%s: %s", stream.pk, exc)
            raise CompatError("无法生成预览地址") from None
    if not url:
        raise CompatError("该通道没有可用的播放地址")
    parts = _split_url(url, request)
    return {
        "channelId": str(stream.pk),
        "channelName": stream.nickname or stream.camera_name or stream.name or stream.code,
        "stream": {
            "id": str(stream.pk),
            "channelId": str(stream.pk),
            "protocol": "httpflv",
            "url": parts["url"],
            "flvUrl": parts["path"],
            "httpPort": parts["port"],
            "httpFlvPort": parts["port"],
            "keepAliveInterval": 15,
            "keepAliveUrl": "",
            "app": app,
            "name": name,
        },
    }


def handle(request, endpoint, payload):
    action = str(endpoint or "").strip("/").split("/", 1)[-1].lower()
    data = dict(payload or {})
    if action == "requestlivestream":
        return _request_live(request, data)
    if action == "streamkeepalive":
        stream = _stream(request, data)
        return {"channelId": str(stream.pk), "keepAliveInterval": 15}
    if action == "streamstop":
        # The proxy is shared by the live page and other viewers; stopping the
        # browser session must not tear it down for everybody.
        return {}
    raise CompatError("该预览操作尚未接入：" + endpoint)
