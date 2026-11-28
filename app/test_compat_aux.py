import json
from datetime import datetime
from unittest import mock

from django.test import RequestFactory, TestCase

from app.models import AlgorithmModel, LLMModel, NotificationChannel
from app.workflows.compat import api as compat_api
from app.workflows.compat import system
from app.workflows.models import Workflow, WorkflowEvent, WorkflowVersion


class CompatAuxTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def call(self, endpoint, data=None, *, method="POST", authenticated=True, staff=False):
        data = data or {}
        if method == "GET":
            request = self.factory.get("/gtw/cwai/" + endpoint, data)
        else:
            request = self.factory.post(
                "/gtw/cwai/" + endpoint,
                data=json.dumps(data, ensure_ascii=False),
                content_type="application/json",
            )
        request.session = (
            {"user": {"id": 1, "is_staff": staff, "is_superuser": False}}
            if authenticated else {}
        )
        response = compat_api(request, endpoint)
        return response, json.loads(response.content)

    def test_alarm_strategy_page_is_paginated(self):
        for index in range(5):
            NotificationChannel.objects.create(
                name="联动策略%d" % index,
                endpoint="http://example.com/hook/%d" % index,
            )

        response, body = self.call("AlarmStrage/Page", {"pageNum": 2, "pageSize": 2})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["resCode"], 1)
        self.assertEqual(body["resData"]["total"], 5)
        self.assertEqual(len(body["resData"]["list"]), 2)
        self.assertEqual(body["resData"]["tasks"], body["resData"]["list"])
        self.assertEqual(body["resData"]["list"][0]["name"], "联动策略2")

    def test_event_page_maps_workflow_events_and_filters(self):
        workflow = Workflow.objects.create(name="事件兼容测试")
        version = WorkflowVersion.objects.create(
            workflow=workflow, number=1, graph={"nodes": [], "edges": []}, publisher_id=1
        )
        WorkflowEvent.objects.create(
            id="evt-1", version=version, kind="entered_zone", title="区域入侵",
            status="observed", severity="warning",
            data={"zone_name": "东门", "biz_algorithm_name": "区域入侵"},
            occurred_at=datetime(2026, 11, 29, 10, 0, 0),
        )
        WorkflowEvent.objects.create(
            id="evt-2", version=version, kind="loiter", title="滞留",
            status="observed", severity="info",
            data={"zone_name": "西门"},
            occurred_at=datetime(2026, 11, 29, 9, 0, 0),
        )

        _, body = self.call("Event/Page", {
            "pageNum": 1,
            "pageSize": 1,
            "timeBegin": int(datetime(2026, 11, 29, 0, 0, 0).timestamp() * 1000),
            "timeEnd": int(datetime(2026, 11, 30, 0, 0, 0).timestamp() * 1000),
            "kind": "entered_zone",
        })

        self.assertEqual(body["resCode"], 1)
        self.assertEqual(body["resData"]["total"], 1)
        self.assertEqual(len(body["resData"]["rows"]), 1)
        self.assertEqual(body["resData"]["rows"][0]["id"], "evt-1")
        self.assertEqual(body["resData"]["rows"][0]["areaName"], "东门")
        self.assertEqual(body["resData"]["list"], body["resData"]["rows"])

    def test_writes_require_staff_but_reads_only_require_login(self):
        _, denied = self.call("AlarmStrage/Add", {"name": "非管理员策略"})
        self.assertEqual(denied["resCode"], 0)
        self.assertIn("管理员", denied["resMsg"][0]["msgText"])
        self.assertFalse(NotificationChannel.objects.filter(name="非管理员策略").exists())

        _, allowed = self.call("AlarmStrage/Add", {
            "name": "管理员策略", "workFlow": json.dumps([{"flowActionId": "notify"}])
        }, staff=True)
        self.assertEqual(allowed["resCode"], 1)
        channel = NotificationChannel.objects.get(pk=int(allowed["resData"]["id"]))
        self.assertEqual(channel.name, "管理员策略")
        self.assertEqual(channel.state, 0)

        _, page = self.call("AlarmStrage/Page", {"pageNum": 1, "pageSize": 10})
        self.assertEqual(page["resCode"], 1)
        self.assertEqual(page["resData"]["total"], 1)
        self.assertEqual(json.loads(page["resData"]["list"][0]["workFlow"]),
                         [{"flowActionId": "notify"}])

        _, model_delete = self.call("atomic/model/delete", {"modelCode": "am_1"})
        self.assertEqual(model_delete["resCode"], 0)
        self.assertIn("管理员", model_delete["resMsg"][0]["msgText"])

    def test_device_status_is_cached_and_does_not_hit_the_database(self):
        system._STATUS_CACHE["expires"] = 0.0
        system._STATUS_CACHE["data"] = None
        with mock.patch.object(system, "_read_boot_id", return_value="boot-test") as boot, \
                mock.patch.object(system, "_software_version", return_value="9.9.9"), \
                self.assertNumQueries(0):
            _, first = self.call("System/QueryDeviceStatus", {})
            _, second = self.call("System/QueryDeviceStatus", {})

        self.assertEqual(first["resData"], {"bootId": "boot-test", "softwareVersion": "9.9.9"})
        self.assertEqual(second["resData"], first["resData"])
        self.assertEqual(boot.call_count, 1)

        system._STATUS_CACHE["expires"] = 0.0
        with mock.patch.object(system, "_read_boot_id", return_value="boot-test-2") as boot, \
                mock.patch.object(system, "_software_version", return_value="9.9.9"):
            _, refreshed = self.call("System/QueryDeviceStatus", {})
        self.assertEqual(refreshed["resData"]["bootId"], "boot-test-2")
        self.assertEqual(boot.call_count, 1)

    def test_audio_network_and_file_capabilities_return_empty_shapes(self):
        _, network = self.call("Network/queryNetworkStatus", {})
        self.assertEqual(network["resCode"], 1)
        self.assertFalse(network["resData"]["available"])
        self.assertEqual(network["resData"]["netCardList"], [])

        _, audio = self.call("Audio/QueryAudioFile", {"pageNum": 1, "pageSize": 10})
        self.assertEqual(audio["resCode"], 1)
        self.assertEqual(audio["resData"]["audioFileList"], [])
        self.assertEqual(audio["resData"]["totalCount"], 0)

        _, imported = self.call("File/QueryImportStatus", {})
        self.assertEqual(imported["resCode"], 1)
        self.assertEqual(imported["resData"]["importStatus"]["status"], "idle")

        _, denied = self.call("Network/connectWifi", {"ssid": "lab"})
        self.assertEqual(denied["resCode"], 0)
        self.assertIn("管理员", denied["resMsg"][0]["msgText"])
        _, allowed = self.call("Network/connectWifi", {"ssid": "lab"}, staff=True)
        self.assertEqual(allowed["resCode"], 1)

    def test_system_dict_time_logo_and_picture_quality(self):
        _, dictionary = self.call("System/Dict", {"keys": ["vehiclecolor", "vehicleorientation"]})
        self.assertEqual(dictionary["resCode"], 1)
        infos = {item["key"]: item["infos"] for item in dictionary["resData"]["infos"]}
        self.assertIn("vehiclecolor", infos)
        self.assertTrue(any(item["key"] == "黑色" for item in infos["vehiclecolor"]))

        _, current = self.call("System/QueryTime", {})
        self.assertEqual(current["resCode"], 1)
        self.assertIn("timeStatus", current["resData"])
        self.assertTrue(current["resData"]["zoneInfoList"])

        _, logo = self.call("System/QuerySystemLogo", {})
        self.assertEqual(logo["resData"]["logoUrl"], "/static/images/logo.png")

        _, quality = self.call("System/QueryPictureQuality", {})
        self.assertEqual(quality["resData"]["fullPictureQuality"], 75)
        self.assertEqual(quality["resData"]["areaOverlay"], 1)

    def test_atomic_model_repository_maps_small_and_large_models(self):
        algorithm = AlgorithmModel.objects.create(
            name="行人检测", task_type="detect", labels='["person","car"]',
            input_width=640, input_height=640, model_file="weights/person.pt",
        )
        llm = LLMModel.objects.create(
            user_id=0, name="视觉大模型", model_name="qwen3-vl", api_url="http://127.0.0.1/v1",
        )

        _, page = self.call("atomic/model/page", {"pageNum": 1, "pageSize": 20})
        self.assertEqual(page["resCode"], 1)
        self.assertGreaterEqual(page["resData"]["total"], 2)
        codes = {row["modelCode"] for row in page["resData"]["rows"]}
        self.assertIn("am_%s" % algorithm.pk, codes)
        self.assertIn("llm_%s" % llm.pk, codes)

        _, detectors = self.call("atomic/model/list", {"modelType": "detector"})
        self.assertEqual([row["atomicCode"] for row in detectors["resData"]["list"]],
                         ["am_%s" % algorithm.pk])
        self.assertEqual(detectors["resData"]["list"][0]["labelList"][0]["class_name"], "person")

        _, vlm = self.call("atomic/model/list", {"modelType": "qwen3vl"})
        self.assertEqual([row["atomicCode"] for row in vlm["resData"]["list"]],
                         ["llm_%s" % llm.pk])

        _, config = self.call("atomic/model/getConfig", {"modelCode": "am_%s" % algorithm.pk})
        parsed = json.loads(config["resData"]["configJson"])
        self.assertEqual(parsed["algorithm_code"], "am_%s" % algorithm.pk)
        self.assertEqual([item["name"] for item in parsed["labels"]], ["person", "car"])

        _, editor_catalog = self.call("atomic/model/list", {"actionId": "detect"})
        self.assertEqual(editor_catalog["resCode"], 1)
        self.assertIn(str(algorithm.pk),
                      {str(row["code"]) for row in editor_catalog["resData"]["list"]})

        _, versions = self.call("Algorithm/version/list", {})
        self.assertEqual(versions["resCode"], 1)
        self.assertIn("am_%s" % algorithm.pk,
                      [row["algorithmCode"] for row in versions["resData"]["list"]])

        _, not_connected = self.call("atomic/model/add", {"modelName": "新模型"}, staff=True)
        self.assertEqual(not_connected["resCode"], 0)
        self.assertIn("暂未接入", not_connected["resMsg"][0]["msgText"])
