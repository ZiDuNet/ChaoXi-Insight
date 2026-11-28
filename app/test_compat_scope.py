"""Camera ownership must survive the cosmo-edge compatibility layer."""

import json
from datetime import datetime

from django.test import RequestFactory, TestCase

from app.models import StreamModel
from app.test_compat_core import create_stream
from app.workflows.compat import api as compat_api
from app.workflows.models import Workflow, WorkflowBinding, WorkflowEvent, WorkflowVersion
from app.workflows.presets import area_v2


class CompatScopeTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def call(self, endpoint, data=None, user=None):
        request = self.factory.post(
            "/gtw/cwai/" + endpoint,
            data=json.dumps(data or {}, ensure_ascii=False),
            content_type="application/json",
        )
        request.session = {"user": user or {"id": 1, "is_staff": False, "is_superuser": False}}
        response = compat_api(request, endpoint)
        return json.loads(response.content)

    def test_camera_query_only_returns_owned_cameras(self):
        mine = create_stream(user_id=1, code="scope-mine")
        other = create_stream(user_id=2, code="scope-other")

        body = self.call("Camera/Query", {"pageNum": 1, "pageSize": 50})

        ids = {row["id"] for row in body["resData"]["list"]}
        self.assertIn(mine.pk, ids)
        self.assertNotIn(other.pk, ids)

    def test_superuser_sees_every_camera(self):
        first = create_stream(user_id=1, code="scope-admin-a")
        second = create_stream(user_id=2, code="scope-admin-b")

        body = self.call("Camera/Query", {"pageNum": 1, "pageSize": 50},
                         user={"id": 9, "is_staff": True, "is_superuser": True})

        ids = {row["id"] for row in body["resData"]["list"]}
        self.assertTrue({first.pk, second.pk} <= ids)

    def test_stream_without_owner_stays_admin_only(self):
        admin_camera = StreamModel.objects.create(
            user_id=0, sort=0, code="scope-no-owner", app="live", name="scope-no-owner",
            pull_stream_url="rtsp://127.0.0.1/none", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, nickname="无主摄像头",
            remark="", forward_state=1, camera_device_id="scope-no-owner",
        )

        body = self.call("Camera/Query", {"pageNum": 1, "pageSize": 50})

        ids = {row["id"] for row in body["resData"]["list"]}
        self.assertNotIn(admin_camera.pk, ids)

    def test_write_endpoints_cannot_touch_another_accounts_camera(self):
        other = create_stream(user_id=2, code="scope-write-other")
        denied = self.call("Camera/BatchDelete", {"videoChannelIds": [other.pk]},
                           user={"id": 1, "is_staff": True, "is_superuser": False})
        self.assertEqual(denied["resCode"], 1)
        self.assertEqual(denied["resData"]["deleted"], 0)
        self.assertTrue(StreamModel.objects.filter(pk=other.pk).exists())

    def test_task_and_event_writes_are_scoped_by_camera_owner(self):
        other = create_stream(user_id=2, code="scope-task-other")
        workflow = Workflow.objects.create(name="越权任务", draft=area_v2())
        version = WorkflowVersion.objects.create(
            workflow=workflow, number=1, graph=area_v2(), publisher_id=1)
        event = WorkflowEvent.objects.create(
            id="scope-other-event", stream=other, version=version,
            kind="entered_zone", title="越权事件",
            occurred_at=datetime(2026, 11, 29, 10, 0, 0), data={})

        switched = self.call("Task/SwitchTask", {
            "channelId": other.pk, "algorithmId": workflow.pk, "switch": 1},
            user={"id": 1, "is_staff": True, "is_superuser": False})
        self.assertEqual(switched["resCode"], 0)
        self.assertIn("无权", switched["resMsg"][0]["msgText"])
        self.assertFalse(WorkflowBinding.objects.filter(stream=other).exists())

        deleted = self.call("Event/Delete", {"ids": [event.pk]}, user={
            "id": 1, "is_staff": True, "is_superuser": False})
        self.assertEqual(deleted["resCode"], 1, deleted)
        self.assertTrue(WorkflowEvent.objects.filter(pk=event.pk).exists())


class CompatGeometryTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.stream = create_stream(user_id=1, code="geo-camera")
        self.workflow = Workflow.objects.create(name="区域几何测试", draft=area_v2())
        version = WorkflowVersion.objects.create(
            workflow=self.workflow, number=1, graph=area_v2(), publisher_id=1)
        self.workflow.active_version = version
        self.workflow.save(update_fields=("active_version",))

    def call(self, endpoint, data):
        request = self.factory.post(
            "/gtw/cwai/" + endpoint,
            data=json.dumps(data, ensure_ascii=False),
            content_type="application/json",
        )
        request.session = {"user": {"id": 1, "is_staff": True, "is_superuser": False}}
        return json.loads(compat_api(request, endpoint).content)

    def test_console_areas_are_mirrored_into_the_runtime_slot(self):
        points = [[0.1, 0.1], [0.6, 0.1], [0.6, 0.6], [0.1, 0.6]]
        body = self.call("Task/saveOrUpdate", {
            "channelId": self.stream.pk,
            "algorithmId": self.workflow.pk,
            "taskConfig": {"areas": [{"name": "主区域", "areaId": "region", "points": points}],
                           "shieldedAreas": [], "params": []},
        })
        self.assertEqual(body["resCode"], 1)

        binding = WorkflowBinding.objects.get(stream=self.stream, version__workflow=self.workflow)
        self.assertEqual(binding.geometry["region"], [points])

        loaded = self.call("Task/selectConfigByAlgorithmId", {
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk})
        self.assertEqual(loaded["resData"]["taskConfig"]["areas"][0]["points"], points)
