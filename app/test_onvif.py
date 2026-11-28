import json
import socket
import subprocess
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase, TestCase

from app.models import StreamModel
from app.services.onvif import OnvifError, discover, probe, test_stream
from app.workflows.device_api import api


DISCOVERY_RESPONSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing"
            xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">
  <s:Body>
    <d:ProbeMatches>
      <d:ProbeMatch>
        <wsa:EndpointReference>
          <wsa:Address>urn:uuid:11111111-2222-3333-4444-555555555555</wsa:Address>
        </wsa:EndpointReference>
        <d:Types>dn:NetworkVideoTransmitter</d:Types>
        <d:Scopes>onvif://www.onvif.org/name/Front%20Door onvif://www.onvif.org/hardware/DS-2CD</d:Scopes>
        <d:XAddrs>http://192.168.1.10/onvif/device_service</d:XAddrs>
      </d:ProbeMatch>
    </d:ProbeMatches>
  </s:Body>
</s:Envelope>"""


class FakeDiscoverySocket:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.closed = False

    def setsockopt(self, *args):
        return None

    def settimeout(self, *args):
        return None

    def sendto(self, data, address):
        self.sent.append((data, address))

    def recvfrom(self, size):
        if self.responses:
            return self.responses.pop(0), ("192.168.1.10", 3702)
        raise socket.timeout()

    def close(self):
        self.closed = True


class OnvifDiscoveryTests(SimpleTestCase):
    def test_discover_parses_ws_discovery_scopes_and_deduplicates(self):
        fake = FakeDiscoverySocket([DISCOVERY_RESPONSE, DISCOVERY_RESPONSE])
        with patch("app.services.onvif._open_socket", return_value=fake):
            devices = discover(timeout=0.05)

        self.assertEqual(devices, [{
            "ip": "192.168.1.10",
            "xaddr": "http://192.168.1.10/onvif/device_service",
            "name": "Front Door",
            "hardware": "DS-2CD",
            "endpoint": "urn:uuid:11111111-2222-3333-4444-555555555555",
        }])
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(fake.sent[0][1], ("239.255.255.250", 3702))
        self.assertIn(b"Probe", fake.sent[0][0])
        self.assertTrue(fake.closed)

    def test_discover_converts_socket_errors_to_chinese(self):
        with patch("app.services.onvif._open_socket", side_effect=ConnectionRefusedError()):
            with self.assertRaises(OnvifError) as raised:
                discover(timeout=0.1)
        self.assertIn("发现失败", str(raised.exception))


SOAP_DEVICE_INFORMATION = b"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
  <s:Body>
    <tds:GetDeviceInformationResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
      <tds:Manufacturer>Acme</tds:Manufacturer>
      <tds:Model>IPC-1000</tds:Model>
      <tds:FirmwareVersion>1.2.3</tds:FirmwareVersion>
      <tds:SerialNumber>SN-8888</tds:SerialNumber>
      <tds:HardwareId>HW-1</tds:HardwareId>
    </tds:GetDeviceInformationResponse>
  </s:Body>
</s:Envelope>"""

SOAP_PROFILES = b"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
  <s:Body>
    <trt:GetProfilesResponse xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                             xmlns:tt="http://www.onvif.org/ver10/schema">
      <trt:Profiles token="main" fixed="true">
        <tt:Name>MainStream</tt:Name>
        <tt:VideoEncoderConfiguration>
          <tt:Encoding>H264</tt:Encoding>
          <tt:Resolution><tt:Width>1920</tt:Width><tt:Height>1080</tt:Height></tt:Resolution>
        </tt:VideoEncoderConfiguration>
      </trt:Profiles>
      <trt:Profiles token="sub" fixed="true">
        <tt:Name>SubStream</tt:Name>
        <tt:VideoEncoderConfiguration>
          <tt:Encoding>H265</tt:Encoding>
          <tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution>
        </tt:VideoEncoderConfiguration>
      </trt:Profiles>
    </trt:GetProfilesResponse>
  </s:Body>
</s:Envelope>"""


def _stream_uri_response(token):
    return ("""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
  <s:Body>
    <trt:GetStreamUriResponse xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                              xmlns:tt="http://www.onvif.org/ver10/schema">
      <trt:MediaUri><tt:Uri>rtsp://192.168.1.10/stream/%s</tt:Uri></trt:MediaUri>
    </trt:GetStreamUriResponse>
  </s:Body>
</s:Envelope>""" % token).encode("utf-8")


class OnvifProbeTests(SimpleTestCase):
    def test_probe_builds_soap_and_retries_with_http_digest(self):
        calls = []

        def fake_post(url, body, headers, timeout):
            calls.append((url, body, dict(headers)))
            if "GetDeviceInformation" in body:
                if len([item for item in calls if "GetDeviceInformation" in item[1]]) == 1:
                    return 401, {
                        "www-authenticate": ('Digest realm="camera", nonce="abc123", '
                                             'qop="auth", algorithm=MD5, opaque="op"')
                    }, b""
                return 200, {}, SOAP_DEVICE_INFORMATION
            if "GetProfiles" in body:
                return 200, {}, SOAP_PROFILES
            if "GetStreamUri" in body:
                token = "main" if "<trt:ProfileToken>main" in body else "sub"
                return 200, {}, _stream_uri_response(token)
            return 500, {}, b""

        with patch("app.services.onvif._http_post", side_effect=fake_post):
            result = probe("192.168.1.10", "admin", "secret")

        self.assertEqual(result["manufacturer"], "Acme")
        self.assertEqual(result["model"], "IPC-1000")
        self.assertEqual(result["firmware"], "1.2.3")
        self.assertEqual(result["serial"], "SN-8888")
        self.assertEqual([item["token"] for item in result["profiles"]], ["main", "sub"])
        self.assertEqual(result["profiles"][0]["resolution"], "1920x1080")
        self.assertEqual(result["profiles"][0]["encoding"], "H264")
        self.assertEqual(result["profiles"][0]["url"], "rtsp://192.168.1.10/stream/main")
        self.assertEqual(result["profiles"][1]["url"], "rtsp://192.168.1.10/stream/sub")

        first = next(item for item in calls if "GetDeviceInformation" in item[1])
        retried = [item for item in calls if "GetDeviceInformation" in item[1]][1]
        self.assertIn("<wsse:UsernameToken>", first[1])
        self.assertIn("PasswordDigest", first[1])
        self.assertNotIn("Authorization", first[2])
        self.assertTrue(retried[2]["Authorization"].startswith("Digest "))
        self.assertIn('uri="/onvif/device_service"', retried[2]["Authorization"])
        self.assertIn("response=", retried[2]["Authorization"])
        profiles_call = next(item for item in calls if "GetProfiles" in item[1])
        self.assertEqual(profiles_call[0], "http://192.168.1.10/onvif/media_service")
        stream_call = next(item for item in calls if "GetStreamUri" in item[1])
        self.assertIn("<trt:ProfileToken>main</trt:ProfileToken>", stream_call[1])
        self.assertIn("RTP-Unicast", stream_call[1])
        self.assertIn("RTSP", stream_call[1])


class StreamProbeTests(SimpleTestCase):
    def test_test_stream_parses_ffprobe_json(self):
        completed = subprocess.CompletedProcess(
            args=["ffprobe"], returncode=0,
            stdout=json.dumps({"streams": [{
                "width": 1280, "height": 720, "codec_name": "h264",
                "avg_frame_rate": "25/1",
            }]}),
            stderr="",
        )
        with patch("app.analysis.ffmpeg_capabilities.resolve_ffprobe", return_value="/usr/bin/ffprobe"), \
                patch("app.services.onvif.subprocess.run", return_value=completed) as run:
            result = test_stream("rtsp://192.168.1.10/stream/main", timeout=5)

        self.assertTrue(result["ok"])
        self.assertEqual((result["width"], result["height"]), (1280, 720))
        self.assertEqual(result["fps"], 25.0)
        self.assertEqual(result["codec"], "h264")
        self.assertEqual(result["error"], "")
        command = run.call_args.args[0]
        self.assertIn("-rtsp_transport", command)
        self.assertIn("rtsp://192.168.1.10/stream/main", command)

    def test_test_stream_reports_timeout_in_chinese(self):
        with patch("app.analysis.ffmpeg_capabilities.resolve_ffprobe", return_value="/usr/bin/ffprobe"), \
                patch("app.services.onvif.subprocess.run",
                      side_effect=subprocess.TimeoutExpired(["ffprobe"], 5)):
            result = test_stream("rtsp://192.168.1.10/stream/main", timeout=5)
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])


class DeviceApiTests(TestCase):
    def payload(self, response):
        return json.loads(response.content.decode("utf-8"))

    def request(self, payload=None, user=None, method="post"):
        if method == "get":
            request = RequestFactory().get("/api/device", payload or {})
        else:
            request = RequestFactory().post(
                "/api/device", data=json.dumps(payload or {}),
                content_type="application/json")
        request.session = {"user": user} if user is not None else {}
        return request

    def post(self, payload, user=None):
        if user is None:
            user = {"id": 7, "is_staff": True}
        return api(self.request(payload, user))

    def test_requires_login_and_staff(self):
        self.assertEqual(api(self.request({"action": "onvif_discover"})).status_code, 401)
        response = self.post({"action": "onvif_discover"},
                             user={"id": 7, "is_staff": False})
        self.assertEqual(response.status_code, 403)

    def test_discover_action_delegates_with_timeout(self):
        request = self.request({"action": "onvif_discover", "timeout": "4"}, method="get")
        request.session = {"user": {"id": 7, "is_staff": True}}
        with patch("app.workflows.device_api.discover",
                   return_value=[{"ip": "192.168.1.10"}]) as mocked:
            response = api(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.payload(response)["data"], [{"ip": "192.168.1.10"}])
        mocked.assert_called_once_with(timeout=4.0)

    def test_probe_action_forwards_credentials(self):
        payload = {"action": "onvif_probe", "xaddr": "192.168.1.10",
                   "username": "admin", "password": "secret"}
        with patch("app.workflows.device_api.probe",
                   return_value={"manufacturer": "Acme", "profiles": []}) as mocked:
            response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        mocked.assert_called_once_with("192.168.1.10", "admin", "secret")

    def test_stream_test_action_returns_probe_result(self):
        payload = {"action": "stream_test", "url": "rtsp://192.168.1.10/stream/main"}
        with patch("app.workflows.device_api.test_stream",
                   return_value={"ok": True, "width": 1920, "height": 1080,
                                 "fps": 25.0, "codec": "h264", "error": ""}) as mocked:
            response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.payload(response)["data"]["ok"])
        mocked.assert_called_once_with(payload["url"], timeout=5.0)

    def test_onvif_add_creates_stream_with_validated_fields(self):
        payload = {
            "action": "onvif_add",
            "name": "前门摄像头",
            "url": "rtsp://192.168.1.10:8554/stream/main",
            "username": "admin",
            "password": "secret",
        }
        response = self.post(payload)
        self.assertEqual(response.status_code, 200, response.content.decode())
        data = self.payload(response)["data"]
        self.assertTrue(data["id"])
        stream = StreamModel.objects.get(pk=data["id"])
        self.assertEqual(stream.nickname, "前门摄像头")
        self.assertEqual(stream.pull_stream_type, 1)
        self.assertEqual(stream.pull_stream_ip, "192.168.1.10")
        self.assertEqual(stream.pull_stream_port, 8554)
        self.assertEqual(stream.pull_stream_username, "admin")
        self.assertEqual(stream.pull_stream_password, "secret")
        self.assertEqual(stream.user_id, 7)
        self.assertEqual(stream.add_type, 10)

    def test_onvif_add_rejects_invalid_parameters(self):
        for payload in (
            {"action": "onvif_add", "name": "", "url": "rtsp://192.168.1.10/1"},
            {"action": "onvif_add", "name": "test", "url": "ftp://192.168.1.10/1"},
            {"action": "onvif_add", "name": "test", "url": "rtsp://"},
            {"action": "onvif_add", "name": "x" * 51, "url": "rtsp://192.168.1.10/1"},
        ):
            response = self.post(payload)
            self.assertEqual(response.status_code, 400, payload)
            self.assertFalse(self.payload(response)["ok"])
        self.assertFalse(StreamModel.objects.exists())

    def test_onvif_add_with_stream_id_updates_existing_camera(self):
        stream = StreamModel.objects.create(
            user_id=7, sort=0, code="camera-1", app="live", name="camera-1",
            pull_stream_url="rtsp://192.168.1.10/old", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_ip="192.168.1.10",
            pull_stream_port=554, pull_stream_username="", pull_stream_password="",
            nickname="旧名称", remark="", forward_state=0, snap_filepath="",
            camera_name="旧名称", camera_manufacturer="", camera_owner="",
            camera_model="", camera_device_id="camera-1", camera_parent_id="",
            camera_civilcode="",
        )
        response = self.post({
            "action": "onvif_add", "stream_id": stream.pk, "name": "新名称",
            "url": "rtsp://192.168.1.10/new", "username": "admin", "password": "pw",
        })
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual(self.payload(response)["data"]["id"], stream.pk)
        stream.refresh_from_db()
        self.assertEqual(stream.nickname, "新名称")
        self.assertEqual(stream.pull_stream_url, "rtsp://192.168.1.10/new")
        self.assertEqual(stream.pull_stream_username, "admin")

    def test_onvif_errors_are_returned_as_json(self):
        with patch("app.workflows.device_api.probe",
                   side_effect=OnvifError("ONVIF 鉴权失败，请检查用户名和密码")):
            response = self.post({"action": "onvif_probe", "xaddr": "192.168.1.10"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("鉴权失败", self.payload(response)["error"])
