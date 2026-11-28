"""ONVIF discovery, SOAP probing and RTSP validation.

The module intentionally depends only on the standard library so that device
onboarding does not require the optional ``onvif-zeep`` stack.  Every network
operation is bounded by a timeout and all low-level failures are translated
into :class:`OnvifError` with a Chinese message.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import struct
import subprocess
import time
import uuid
from urllib.parse import unquote, urlsplit, urlunsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

logger = logging.getLogger("services.onvif")

WS_DISCOVERY_ADDR = "239.255.255.250"
WS_DISCOVERY_PORT = 3702
DEFAULT_SOAP_TIMEOUT = 6
MAX_SOAP_BYTES = 4 << 20
MAX_DISCOVERY_TIMEOUT = 15

SOAP_ENV_NS = "http://www.w3.org/2003/05/soap-envelope"
WSA_NS = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
WSD_NS = "http://schemas.xmlsoap.org/ws/2005/04/discovery"
WSSE_NS = ("http://docs.oasis-open.org/wss/2004/01/"
           "oasis-200401-wss-wssecurity-secext-1.0.xsd")
WSU_NS = ("http://docs.oasis-open.org/wss/2004/01/"
          "oasis-200401-wss-wssecurity-utility-1.0.xsd")
PASSWORD_DIGEST = ("http://docs.oasis-open.org/wss/2004/01/"
                   "oasis-200401-wss-username-token-profile-1.0#PasswordDigest")
BASE64_ENCODING = ("http://docs.oasis-open.org/wss/2004/01/"
                   "oasis-200401-wss-soap-message-security-1.0#Base64Binary")

DEVICE_SERVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
MEDIA_SERVICE_NS = "http://www.onvif.org/ver10/media/wsdl"
ONVIF_SCHEMA_NS = "http://www.onvif.org/ver10/schema"

ACTION_GET_DEVICE_INFORMATION = DEVICE_SERVICE_NS + "/GetDeviceInformation"
ACTION_GET_CAPABILITIES = DEVICE_SERVICE_NS + "/GetCapabilities"
ACTION_GET_PROFILES = MEDIA_SERVICE_NS + "/GetProfiles"
ACTION_GET_STREAM_URI = MEDIA_SERVICE_NS + "/GetStreamUri"

DISCOVERY_PROBE = """<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"
            xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"
            xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
            xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
  <e:Header>
    <w:MessageID>uuid:{msg_id}</w:MessageID>
    <w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>
    <w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>
  </e:Header>
  <e:Body>
    <d:Probe>
      <d:Types>dn:NetworkVideoTransmitter</d:Types>
    </d:Probe>
  </e:Body>
</e:Envelope>"""


class OnvifError(RuntimeError):
    """A translated ONVIF failure whose message is safe to show to operators."""


def _local_name(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _first_element(parent, name):
    if parent is None:
        return None
    for element in parent.iter():
        if _local_name(element.tag) == name:
            return element
    return None


def _first_text(parent, name):
    element = _first_element(parent, name)
    if element is None or element.text is None:
        return ""
    return element.text.strip()


def _xml_root(data):
    try:
        return ET.fromstring(data)
    except (ET.ParseError, TypeError, ValueError):
        raise OnvifError("ONVIF 返回的数据格式不正确") from None


def _open_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 2))
    sock.settimeout(0.5)
    return sock


def _scope_values(scopes):
    """Map ``onvif://.../name/Foo`` scopes to ``{"name": "Foo"}``."""
    values = {}
    for scope in str(scopes or "").split():
        try:
            parsed = urlsplit(scope)
        except ValueError:
            continue
        parts = [unquote(part) for part in parsed.path.strip("/").split("/") if part]
        if len(parts) >= 2:
            values[parts[0].lower()] = "/".join(parts[1:])
    return values


def _parse_probe_match(data, source_ip=""):
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, TypeError, ValueError):
        return None

    xaddrs = _first_text(root, "XAddrs").split()
    if not xaddrs:
        return None
    xaddr = xaddrs[0]
    endpoint = _first_text(root, "Address")
    scopes = _scope_values(_first_text(root, "Scopes"))

    try:
        xaddr_ip = urlsplit(xaddr).hostname or ""
    except ValueError:
        xaddr_ip = ""
    return {
        "ip": xaddr_ip or source_ip or "",
        "xaddr": xaddr,
        "name": scopes.get("name", ""),
        "hardware": scopes.get("hardware", ""),
        "endpoint": endpoint,
    }


def discover(timeout=3):
    """Send a WS-Discovery Probe and return parsed device rows.

    Each row is ``{ip, xaddr, name, hardware, endpoint}``.  A socket failure is
    raised as :class:`OnvifError`; an empty subnet simply returns ``[]``.
    """
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise OnvifError("扫描超时时间必须是数字") from None
    if timeout <= 0:
        raise OnvifError("扫描超时时间必须大于 0")
    timeout = min(timeout, MAX_DISCOVERY_TIMEOUT)

    message = DISCOVERY_PROBE.format(msg_id=uuid.uuid4()).encode("utf-8")
    sock = None
    results = []
    seen = set()
    try:
        sock = _open_socket()
        try:
            sock.settimeout(max(0.05, min(0.5, timeout)))
        except OSError:
            raise OnvifError("无法设置 ONVIF 扫描超时") from None
        sock.sendto(message, (WS_DISCOVERY_ADDR, WS_DISCOVERY_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, address = sock.recvfrom(65535)
            except socket.timeout:
                continue
            item = _parse_probe_match(data, address[0] if address else "")
            if not item:
                continue
            key = item.get("endpoint") or item.get("xaddr") or item.get("ip")
            if key in seen:
                continue
            seen.add(key)
            results.append(item)
    except OnvifError:
        raise
    except OSError as error:
        raise OnvifError("ONVIF 设备发现失败：%s" % _network_reason(error)) from error
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return results


def _network_reason(error):
    if isinstance(error, socket.timeout):
        return "连接超时，请检查设备网络"
    if isinstance(error, ConnectionRefusedError):
        return "连接被拒绝，请检查端口"
    if isinstance(error, socket.gaierror):
        return "地址解析失败，请检查 IP 或域名"
    if isinstance(error, ConnectionResetError):
        return "连接被设备重置"
    if isinstance(error, TimeoutError):
        return "连接超时，请检查设备网络"
    return "网络不可达"


def _normalize_xaddr(xaddr):
    value = str(xaddr or "").strip()
    if not value:
        raise OnvifError("ONVIF 地址不能为空")
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise OnvifError("ONVIF 地址格式不正确") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise OnvifError("ONVIF 地址必须是有效的 HTTP(S) 服务地址")
    try:
        parsed.port
    except ValueError:
        raise OnvifError("ONVIF 地址中的端口不正确") from None
    path = parsed.path or "/"
    if path == "/":
        path = "/onvif/device_service"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def _service_url(device_url, service):
    parsed = urlsplit(device_url)
    path = (parsed.path or "/").rstrip("/") or "/"
    if "/" in path.strip("/"):
        base = path.rsplit("/", 1)[0]
    else:
        base = path.rstrip("/") or "/onvif"
    target = "%s/%s_service" % (base.rstrip("/"), service)
    return urlunsplit((parsed.scheme, parsed.netloc, target, "", ""))


def _security_header(username, password):
    if not username:
        return ""
    nonce = os.urandom(16)
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    digest = base64.b64encode(
        hashlib.sha1(nonce + created.encode("utf-8") + str(password or "").encode("utf-8")).digest()
    ).decode("ascii")
    return (
        '<s:Header><wsse:Security s:mustUnderstand="1" xmlns:wsse="%s" xmlns:wsu="%s">'
        "<wsse:UsernameToken><wsse:Username>%s</wsse:Username>"
        '<wsse:Password Type="%s">%s</wsse:Password>'
        '<wsse:Nonce EncodingType="%s">%s</wsse:Nonce>'
        "<wsu:Created>%s</wsu:Created>"
        "</wsse:UsernameToken></wsse:Security></s:Header>"
    ) % (WSSE_NS, WSU_NS, escape(str(username)), PASSWORD_DIGEST, digest,
         BASE64_ENCODING, base64.b64encode(nonce).decode("ascii"), created)


def _soap_envelope(body, username="", password=""):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="%s">%s<s:Body>%s</s:Body></s:Envelope>'
    ) % (SOAP_ENV_NS, _security_header(username, password), body)


def _parse_auth_params(header):
    match = re.search(r"Digest\s+(.*)", str(header or ""), re.IGNORECASE | re.DOTALL)
    text = match.group(1) if match else str(header or "")
    pattern = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^,\s]+))')
    params = {}
    for item in pattern.finditer(text):
        key = item.group(1).lower()
        value = item.group(2) if item.group(2) is not None else item.group(3)
        params[key] = value.replace('\\"', '"').replace("\\\\", "\\")
    return params


def _digest_quote(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _digest_authorization(challenge, username, password, method, url):
    params = _parse_auth_params(challenge)
    realm = params.get("realm", "")
    nonce = params.get("nonce", "")
    if not nonce:
        raise OnvifError("ONVIF 返回的 Digest 鉴权信息不完整")

    algorithm = params.get("algorithm", "MD5")
    qop = params.get("qop", "")
    supported_qop = [item.strip() for item in qop.split(",") if item.strip()]
    selected_qop = "auth" if "auth" in [item.lower() for item in supported_qop] else ""
    cnonce = os.urandom(8).hex()
    nc = "00000001"
    uri = urlsplit(url)
    request_uri = uri.path or "/"
    if uri.query:
        request_uri += "?" + uri.query

    ha1 = hashlib.md5(
        ("%s:%s:%s" % (username, realm, password)).encode("utf-8")).hexdigest()
    if algorithm.lower() == "md5-sess":
        ha1 = hashlib.md5(
            ("%s:%s:%s" % (ha1, nonce, cnonce)).encode("utf-8")).hexdigest()
    ha2 = hashlib.md5(("%s:%s" % (method, request_uri)).encode("utf-8")).hexdigest()
    if selected_qop:
        response = hashlib.md5(
            ("%s:%s:%s:%s:%s:%s" % (ha1, nonce, nc, cnonce, selected_qop, ha2)).encode("utf-8")
        ).hexdigest()
    else:
        response = hashlib.md5(
            ("%s:%s:%s" % (ha1, nonce, ha2)).encode("utf-8")).hexdigest()

    fields = [
        'username="%s"' % _digest_quote(username),
        'realm="%s"' % _digest_quote(realm),
        'nonce="%s"' % _digest_quote(nonce),
        'uri="%s"' % _digest_quote(request_uri),
        'response="%s"' % response,
        "algorithm=%s" % algorithm,
    ]
    if selected_qop:
        fields.extend([
            "qop=%s" % selected_qop,
            "nc=%s" % nc,
            'cnonce="%s"' % cnonce,
        ])
    if params.get("opaque"):
        fields.append('opaque="%s"' % _digest_quote(params["opaque"]))
    return "Digest " + ", ".join(fields)


def _http_post(url, body, headers, timeout):
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise OnvifError("ONVIF 地址格式不正确") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise OnvifError("ONVIF 地址必须是有效的 HTTP(S) 服务地址")

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise OnvifError("ONVIF 地址中的端口不正确") from None
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    connection_class = (http.client.HTTPSConnection
                        if parsed.scheme == "https" else http.client.HTTPConnection)
    connection = None
    try:
        connection = connection_class(parsed.hostname, port, timeout=timeout)
        connection.request("POST", target,
                           body=body.encode("utf-8") if isinstance(body, str) else body,
                           headers=headers)
        response = connection.getresponse()
        data = response.read(MAX_SOAP_BYTES + 1)
        if len(data) > MAX_SOAP_BYTES:
            raise OnvifError("ONVIF 响应过大，已中止")
        response_headers = {str(key).lower(): value for key, value in response.getheaders()}
        return response.status, response_headers, data
    except OnvifError:
        raise
    except (OSError, http.client.HTTPException) as error:
        raise OnvifError(
            "无法连接 ONVIF 设备 %s:%s：%s" % (parsed.hostname, port, _network_reason(error))
        ) from error
    finally:
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass


def _soap_call(url, body, action, username, password, timeout):
    headers = {
        "Content-Type": 'application/soap+xml; charset=utf-8; action="%s"' % action,
        "Accept": "application/soap+xml",
        "Connection": "close",
    }
    status, response_headers, data = _http_post(url, body, headers, timeout)
    if status == 401 and username:
        challenge = response_headers.get("www-authenticate", "")
        if "digest" in str(challenge).lower():
            headers["Authorization"] = _digest_authorization(
                challenge, username, password, "POST", url)
            status, response_headers, data = _http_post(url, body, headers, timeout)
    if status in (401, 403):
        raise OnvifError("ONVIF 鉴权失败，请检查用户名和密码")
    if status != 200:
        raise OnvifError("ONVIF 请求失败（HTTP %s）" % status)
    fault_marker = "Fault" if isinstance(data, str) else b"Fault"
    if fault_marker in data:
        try:
            root = ET.fromstring(data)
            reason = _first_text(root, "Text") or _first_text(root, "Reason")
        except (ET.ParseError, TypeError, ValueError):
            reason = ""
        raise OnvifError("ONVIF 返回错误：%s" % (reason or "设备拒绝了请求"))
    return data


def _probe_soap(url, body, action, username, password, timeout):
    """Prefer WS-UsernameToken, then retry bare SOAP with HTTP Digest.

    Some digest-only cameras reject the WS-Security header before they issue a
    401 challenge.  Retrying without that header still lets ``_soap_call``
    perform the normal Digest challenge/response handshake.
    """
    try:
        return _soap_call(
            url, _soap_envelope(body, username, password), action,
            username, password, timeout,
        )
    except OnvifError as first_error:
        message = str(first_error)
        if not username or message.startswith(("无法连接", "ONVIF 地址", "ONVIF 响应过大", "ONVIF 鉴权失败")):
            raise
        try:
            return _soap_call(
                url, _soap_envelope(body), action, username, password, timeout,
            )
        except OnvifError:
            raise first_error


def _device_information_body():
    return '<tds:GetDeviceInformation xmlns:tds="%s"/>' % DEVICE_SERVICE_NS


def _capabilities_body():
    return ('<tds:GetCapabilities xmlns:tds="%s">'
            "<tds:Category>Media</tds:Category>"
            "</tds:GetCapabilities>") % DEVICE_SERVICE_NS


def _profiles_body():
    return '<trt:GetProfiles xmlns:trt="%s"/>' % MEDIA_SERVICE_NS


def _stream_uri_body(token):
    return (
        '<trt:GetStreamUri xmlns:trt="%s" xmlns:tt="%s">'
        "<trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>"
        "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
        "<trt:ProfileToken>%s</trt:ProfileToken>"
        "</trt:GetStreamUri>"
    ) % (MEDIA_SERVICE_NS, ONVIF_SCHEMA_NS, escape(str(token)))


def _parse_device_information(data):
    root = _xml_root(data)
    return {
        "manufacturer": _first_text(root, "Manufacturer"),
        "model": _first_text(root, "Model"),
        "firmware": _first_text(root, "FirmwareVersion"),
        "serial": _first_text(root, "SerialNumber"),
    }


def _media_xaddr_from_capabilities(data):
    root = _xml_root(data)
    media = _first_element(root, "Media")
    xaddr = _first_text(media, "XAddr") if media is not None else ""
    return xaddr.strip()


def _parse_profiles(data):
    root = _xml_root(data)
    profiles = []
    for element in root.iter():
        if _local_name(element.tag) not in ("Profiles", "Profile"):
            continue
        video = _first_element(element, "VideoEncoderConfiguration")
        scope = video if video is not None else element
        width = _first_text(scope, "Width")
        height = _first_text(scope, "Height")
        try:
            resolution = "%dx%d" % (int(width), int(height)) if width and height else ""
        except ValueError:
            resolution = ""
        profiles.append({
            "token": str(element.attrib.get("token", "") or ""),
            "name": _first_text(element, "Name"),
            "resolution": resolution,
            "encoding": _first_text(scope, "Encoding"),
            "url": "",
        })
    return profiles


def _parse_stream_uri(data):
    return _first_text(_xml_root(data), "Uri")


def probe(xaddr, username="", password="", timeout=DEFAULT_SOAP_TIMEOUT):
    """Read device information and every media profile's RTSP address.

    Returns ``{manufacturer, model, firmware, serial, profiles}`` where each
    profile is ``{token, name, resolution, encoding, url}``.  Transport,
    authentication and XML failures are raised as :class:`OnvifError`.
    """
    device_url = _normalize_xaddr(xaddr)
    username = str(username or "")
    password = str(password or "")
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise OnvifError("ONVIF 请求超时时间必须是数字") from None
    timeout = max(1.0, min(timeout, 30.0))

    device_xml = _probe_soap(
        device_url, _device_information_body(), ACTION_GET_DEVICE_INFORMATION,
        username, password, timeout,
    )
    information = _parse_device_information(device_xml)

    media_url = _service_url(device_url, "media")
    try:
        profiles_xml = _probe_soap(
            media_url, _profiles_body(), ACTION_GET_PROFILES,
            username, password, timeout,
        )
    except OnvifError as first_error:
        try:
            capabilities_xml = _probe_soap(
                device_url, _capabilities_body(), ACTION_GET_CAPABILITIES,
                username, password, timeout,
            )
            discovered_url = _media_xaddr_from_capabilities(capabilities_xml)
        except OnvifError:
            raise first_error
        if not discovered_url or discovered_url == media_url:
            raise first_error
        media_url = discovered_url
        profiles_xml = _probe_soap(
            media_url, _profiles_body(), ACTION_GET_PROFILES,
            username, password, timeout,
        )

    profiles = _parse_profiles(profiles_xml)
    for profile in profiles:
        token = profile.get("token")
        if not token:
            continue
        try:
            uri_xml = _probe_soap(
                media_url, _stream_uri_body(token), ACTION_GET_STREAM_URI,
                username, password, timeout,
            )
            profile["url"] = _parse_stream_uri(uri_xml)
        except OnvifError as error:
            logger.warning("ONVIF GetStreamUri(%s) failed: %s", token, error)

    return {
        "manufacturer": information["manufacturer"],
        "model": information["model"],
        "firmware": information["firmware"],
        "serial": information["serial"],
        "profiles": profiles,
    }


def _fps_value(value):
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        if "/" in text:
            numerator, denominator = text.split("/", 1)
            denominator = float(denominator)
            result = float(numerator) / denominator if denominator else 0.0
        else:
            result = float(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0
    if result <= 0:
        return 0.0
    return round(result, 2)


def _friendly_probe_error(stderr):
    text = str(stderr or "").strip()
    lowered = text.lower()
    mappings = [
        ("connection refused", "连接被拒绝，请检查端口"),
        ("no route to host", "网络不可达，请检查设备地址"),
        ("timed out", "连接超时，请检查设备网络"),
        ("timeout", "连接超时，请检查设备网络"),
        ("401 unauthorized", "认证失败，请检查用户名和密码"),
        ("unauthorized", "认证失败，请检查用户名和密码"),
        ("404 not found", "流地址不存在"),
        ("invalid data found", "数据无效，可能不是视频流"),
    ]
    for needle, message in mappings:
        if needle in lowered:
            return message
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:160] if lines else "请检查地址、账号或设备状态"


def test_stream(url, timeout=5):
    """Validate an RTSP URL with ffprobe and return stream metadata."""
    result = {"ok": False, "width": 0, "height": 0, "fps": 0.0, "codec": "", "error": ""}
    value = str(url or "").strip()
    if not value:
        result["error"] = "视频流地址不能为空"
        return result
    try:
        parsed = urlsplit(value)
    except ValueError:
        result["error"] = "视频流地址格式不正确"
        return result
    if parsed.scheme.lower() not in ("rtsp", "rtsps", "rtmp", "rtmps", "http", "https") \
            or not parsed.hostname:
        result["error"] = "视频流地址必须是有效的 RTSP/RTMP/HTTP(S) 地址"
        return result
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        result["error"] = "探测超时时间必须是数字"
        return result
    timeout = max(1.0, min(timeout, 30.0))

    from app.analysis.ffmpeg_capabilities import resolve_ffprobe

    ffprobe = resolve_ffprobe()
    if not ffprobe:
        result["error"] = "未找到 ffprobe，请检查 FFmpeg 安装"
        return result

    command = [ffprobe, "-v", "error"]
    if parsed.scheme.lower() in ("rtsp", "rtsps"):
        command.extend(["-rtsp_transport", "tcp"])
    command.extend([
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate,codec_name",
        "-of", "json",
        value,
    ])
    try:
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, text=True, errors="replace",
        )
    except subprocess.TimeoutExpired:
        result["error"] = "视频流连接超时（%g 秒）" % timeout
        return result
    except OSError:
        result["error"] = "无法启动 ffprobe，请检查 FFmpeg 安装"
        return result

    if completed.returncode != 0:
        result["error"] = "视频流不可读：%s" % _friendly_probe_error(completed.stderr)
        return result
    try:
        payload = json.loads(completed.stdout or "{}")
    except (TypeError, ValueError):
        result["error"] = "ffprobe 返回的数据格式不正确"
        return result
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not streams:
        result["error"] = "未检测到视频流，可能是纯音频或地址错误"
        return result
    stream = streams[0] if isinstance(streams[0], dict) else {}
    try:
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
    except (TypeError, ValueError):
        width = height = 0
    codec = str(stream.get("codec_name") or "")
    fps = _fps_value(stream.get("avg_frame_rate"))
    if not fps:
        fps = _fps_value(stream.get("r_frame_rate"))
    result.update({"width": width, "height": height, "fps": fps, "codec": codec})
    if width <= 0 or height <= 0:
        result["error"] = "已连接到视频流，但未能解析分辨率"
        return result
    result["ok"] = True
    return result
