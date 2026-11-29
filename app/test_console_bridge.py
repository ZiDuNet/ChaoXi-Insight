"""Tests for the console login, onboarding, ONVIF and metrics bridges."""

import json
from datetime import datetime
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.test import Client, RequestFactory, TestCase

from app.models import StreamModel
from app.test_compat_core import create_stream
from app.utils.GlobalUtils import g_session_key_user
from app.workflows import metrics_api
from app.workflows.compat import api as compat_api
from app.workflows.compat.login import login
from app.workflows.models import Workflow, WorkflowAsset, WorkflowEvent, WorkflowVersion


class ConsoleLoginTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user("operator", password="secret-123", is_staff=True)

    def post(self, payload):
        request = self.factory.post(
            "/gtw/adm/login/doLogin",
            data=json.dumps(payload),
            content_type="application/json",
        )
        request.session = SessionStore()
        request.session.create()
        return request, json.loads(login(request).content)

    def test_console_password_is_accepted_and_starts_a_session(self):
        request, body = self.post({"account": "operator", "password": "secret-123"})

        self.assertEqual(body["resCode"], 1)
        self.assertEqual(request.session["user"]["id"], self.user.pk)
        self.assertTrue(body["resData"]["mtk"])

    def test_legacy_pwd_field_and_bad_password(self):
        request, body = self.post({"account": "operator", "pwd": "secret-123"})
        self.assertEqual(body["resCode"], 1)
        self.assertEqual(request.session["user"]["username"], "operator")

        _, denied = self.post({"account": "operator", "password": "wrong"})
        self.assertEqual(denied["resCode"], 0)

    def test_root_and_logout_use_the_single_console_entry(self):
        client = Client()
        session = client.session
        session[g_session_key_user] = {"id": 1, "is_superuser": False, "is_staff": True}
        session.save()

        root = client.get("/")
        self.assertRedirects(root, "/console#/home", fetch_redirect_response=False)

        logout = client.get("/logout")
        self.assertRedirects(logout, "/login", fetch_redirect_response=False)

    def test_login_routes_are_reachable_without_a_session(self):
        for url in ("/gtw/cwai/login/dologin", "/gtw/adm/login/doLogin"):
            response = self.client.post(
                url, data=json.dumps({"account": "operator", "password": "secret-123"}),
                content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["resCode"], 1)


class ConsoleShellTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def call(self, endpoint, payload=None):
        request = self.factory.post(
            "/gtw/cwai/" + endpoint,
            data=json.dumps(payload or {}),
            content_type="application/json",
        )
        request.session = {"user": {"id": 1, "is_staff": True, "is_superuser": False}}
        return json.loads(compat_api(request, endpoint).content)

    def test_onboarding_is_already_complete(self):
        body = self.call("Onboarding/Status")
        self.assertEqual(body["resCode"], 1)
        self.assertTrue(body["resData"]["onboardingCompleted"])

    def test_discover_maps_ws_discovery_rows(self):
        with patch("app.workflows.compat.onvif.discover", return_value=[{
            "xaddr": "http://10.0.0.8/onvif/device_service",
            "endpoint": "urn:uuid:1234",
            "name": "东门球机",
            "hardware": "HK",
            "ip": "10.0.0.8",
        }]):
            body = self.call("Camera/OnvifDiscover", {"timeoutMs": 1000})

        self.assertTrue(body["resData"]["success"])
        row = body["resData"]["rows"][0]
        self.assertEqual(row["endpoint"], "http://10.0.0.8/onvif/device_service")
        self.assertIn("onvif.org/name/", row["scopes"])

    def test_probe_and_save_create_a_camera(self):
        profile = {
            "token": "main", "name": "Main", "resolution": "1920x1080",
            "encoding": "H264", "fps": 25, "url": "rtsp://10.0.0.8/live",
            "videoSourceToken": "vsrc",
        }
        with patch("app.workflows.compat.onvif.probe",
                   return_value={"manufacturer": "Acme", "profiles": [profile]}):
            probe_body = self.call("Camera/OnvifProbe", {
                "endpoint": "http://10.0.0.8/onvif/device_service",
                "username": "admin", "password": "secret",
            })
            self.assertTrue(probe_body["resData"]["success"])
            mapped = probe_body["resData"]["profiles"][0]
            self.assertEqual((mapped["width"], mapped["height"]), (1920, 1080))
            self.assertEqual(mapped["codec"], "H264")

            save_body = self.call("Camera/OnvifSave", {
                "endpoint": "http://10.0.0.8/onvif/device_service",
                "username": "admin", "password": "secret",
                "channelName": "东门-ONVIF", "profileToken": "main",
            })

        self.assertTrue(save_body["resData"]["success"])
        stream = StreamModel.objects.get(pk=save_body["resData"]["videoChannelId"])
        self.assertEqual(stream.nickname, "东门-ONVIF")
        self.assertEqual(stream.pull_stream_url, "rtsp://10.0.0.8/live")


class ConsoleMetricsTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def get(self, user):
        request = self.factory.get("/workflow/metrics")
        request.session = {"user": user} if user is not None else {}
        return metrics_api.view(request)

    def test_requires_login_and_staff(self):
        self.assertEqual(self.get(None).status_code, 401)
        self.assertEqual(self.get({"id": 1, "is_staff": False}).status_code, 403)

    def test_staff_snapshot_contains_runtime_buckets(self):
        response = self.get({"id": 1, "is_staff": True})
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertIn("counters", body)
        self.assertIn("jobs", body)
        self.assertIn("spool", body)


class ConsoleLiveTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.stream = create_stream(user_id=1, code="live-console", forward_state=1)

    def call(self, endpoint, payload):
        request = self.factory.post(
            "/gtw/cwai/" + endpoint,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_HOST="127.0.0.1:10001",
        )
        request.session = {"user": {"id": 1, "is_staff": True, "is_superuser": False}}
        return json.loads(compat_api(request, endpoint).content)

    def test_request_live_stream_maps_proxy_url(self):
        with patch("app.workflows.compat.live._ensure_proxy"), \
                patch("app.workflows.compat.live._playback_name",
                      side_effect=lambda _stream, _app, name: name):
            body = self.call("LiveStream/RequestLiveStream", {"channelId": self.stream.pk})

        stream = body["resData"]["stream"]
        self.assertEqual(stream["protocol"], "httpflv")
        self.assertTrue(stream["flvUrl"].startswith(
            "/media/zlmedia/live/camera-compat.live.flv?exp="))
        self.assertIn("&sign=", stream["flvUrl"])
        self.assertTrue(stream["url"].startswith(
            "http://127.0.0.1:10001/media/zlmedia/live/camera-compat.live.flv?exp="))
        self.assertEqual(stream["httpPort"], 10001)
        self.assertEqual(stream["keepAliveInterval"], 15)

    def test_keepalive_and_stop(self):
        alive = self.call("LiveStream/StreamKeepAlive", {"channelId": self.stream.pk})
        self.assertEqual(alive["resData"]["keepAliveInterval"], 15)
        stopped = self.call("LiveStream/StreamStop", {"channelId": self.stream.pk})
        self.assertEqual(stopped["resCode"], 1)


class ConsoleScheduleTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        bridge = patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": self.directory.name})
        bridge.start()
        self.addCleanup(bridge.stop)

    def call(self, endpoint, payload=None, staff=True):
        request = self.factory.post(
            "/gtw/cwai/" + endpoint,
            data=json.dumps(payload or {}),
            content_type="application/json",
        )
        request.session = {"user": {"id": 1, "is_staff": staff, "is_superuser": False}}
        return json.loads(compat_api(request, endpoint).content)

    def test_builtin_templates_and_crud(self):
        page = self.call("schedule/Page")
        self.assertEqual(page["resCode"], 1)
        self.assertGreaterEqual(page["resData"]["total"], 3)
        self.assertIn("all-day", [row["scheduleId"] for row in page["resData"]["rows"]])

        added = self.call("schedule/Add", {
            "scheduleName": "夜间布控",
            "remark": "22 点以后",
            "scheduleConfig": [{"weekDay": 1,
                                "runTime": [{"timeBegin": "22:00", "timeEnd": "23:59"}]}],
        })
        self.assertEqual(added["resCode"], 1)
        schedule_id = added["resData"]["id"]

        updated = self.call("schedule/Update", {
            "scheduleId": schedule_id, "scheduleName": "夜间布控2",
            "scheduleConfig": [{"weekDay": 2,
                                "runTime": [{"timeBegin": "21:00", "timeEnd": "23:00"}]}],
        })
        self.assertEqual(updated["resCode"], 1)
        rows = self.call("schedule/Page")["resData"]["rows"]
        self.assertEqual(next(row for row in rows if row["scheduleId"] == schedule_id)["scheduleName"],
                         "夜间布控2")

        deleted = self.call("schedule/Delete", {"scheduleId": schedule_id})
        self.assertEqual(deleted["resCode"], 1)
        self.assertNotIn(schedule_id, [row["scheduleId"]
                                       for row in self.call("schedule/Page")["resData"]["rows"]])

    def test_non_staff_cannot_write_templates(self):
        body = self.call("schedule/Add", {"scheduleName": "越权模板", "scheduleConfig": []},
                         staff=False)
        self.assertEqual(body["resCode"], 0)
        self.assertIn("管理员", body["resMsg"][0]["msgText"])


class ConsoleEventEvidenceTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.stream = create_stream(user_id=1, code="console-evidence")
        self.workflow = Workflow.objects.create(name="证据测试")
        self.version = WorkflowVersion.objects.create(
            workflow=self.workflow, number=1, graph={"nodes": [], "edges": []}, publisher_id=1)
        self.asset = WorkflowAsset.objects.create(
            stream=self.stream, path="images/test.jpg", width=64, height=48, size=10,
            captured_at=datetime(2026, 11, 29, 10, 0, 0))
        WorkflowEvent.objects.create(
            id="console-evidence-1", stream=self.stream, version=self.version,
            asset=self.asset, kind="entered_zone", title="区域入侵",
            occurred_at=datetime(2026, 11, 29, 10, 0, 0), data={"zone_name": "东门"})

    def test_event_page_prefers_annotated_evidence(self):
        request = self.factory.post(
            "/gtw/cwai/event/page",
            data=json.dumps({"pageNum": 1, "pageSize": 10}),
            content_type="application/json",
        )
        request.session = {"user": {"id": 1, "is_staff": True, "is_superuser": False}}
        body = json.loads(compat_api(request, "event/page").content)

        row = body["resData"]["rows"][0]
        self.assertTrue(row["detectedPicture"].endswith("?annotate=1"))
        self.assertNotIn("annotate=1", row["fullPicture"])
