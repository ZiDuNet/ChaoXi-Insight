"""Regression tests for the cosmo-edge video/task compatibility layer."""

import json
from unittest.mock import patch

from django.test import RequestFactory, TestCase

from app.models import StreamModel
from app.workflows import edge_api
from app.workflows.compat import api as compat_api
from app.workflows.models import Workflow, WorkflowBinding, WorkflowVersion


def camera_graph():
    return {
        "schema": 1,
        "nodes": [
            {"id": "n-frame", "type": "frame", "config": {}, "x": 0, "y": 0},
            {"id": "n-motion", "type": "motion", "config": {}, "x": 280, "y": 0},
        ],
        "edges": [{"source": "n-frame", "output": "out", "target": "n-motion"}],
    }


def create_stream(**overrides):
    values = {
        "user_id": 1,
        "sort": 0,
        "code": "camera-compat",
        "app": "live",
        "name": "camera-compat",
        "pull_stream_url": "rtsp://127.0.0.1/live",
        "pull_stream_type": 1,
        "pull_stream_transfer_mode": 0,
        "pull_stream_port": 554,
        "nickname": "兼容测试摄像头",
        "remark": "",
        "forward_state": 1,
        "camera_device_id": "camera-compat",
    }
    values.update(overrides)
    return StreamModel.objects.create(**values)


class CompatCoreTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.stream = create_stream()
        self.graph = camera_graph()
        self.workflow = Workflow.objects.create(
            name="兼容场景任务", description="兼容层", draft=json.loads(json.dumps(self.graph)))
        self.version = WorkflowVersion.objects.create(
            workflow=self.workflow, number=1, graph=self.graph, publisher_id=1)
        self.workflow.active_version = self.version
        self.workflow.save(update_fields=["active_version"])

    def call(self, endpoint, payload=None, *, staff=True, authenticated=True,
             method="POST"):
        body = payload if payload is not None else {}
        if method == "GET":
            request = self.factory.get("/gtw/cwai/" + endpoint, body)
        else:
            request = self.factory.post(
                "/gtw/cwai/" + endpoint,
                data=json.dumps(body, ensure_ascii=False),
                content_type="application/json",
            )
        if authenticated:
            request.session = {"user": {"id": 1, "is_staff": staff,
                                        "is_superuser": False}}
        else:
            request.session = {}
        request._dont_enforce_csrf_checks = True
        response = compat_api(request, endpoint)
        return response, json.loads(response.content)

    def test_camera_query_uses_the_console_fields(self):
        _, body = self.call("Camera/Query")
        self.assertEqual(body["resCode"], 1)
        data = body["resData"]
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["list"], data["rows"])
        row = data["list"][0]
        self.assertEqual(row["videoChannelId"], str(self.stream.pk))
        self.assertEqual(row["channelName"], "兼容测试摄像头")
        self.assertEqual(row["channelStatus"], 1)
        self.assertEqual(row["taskList"], [])

        _, alias = self.call("camera/page", {"pageNum": 1, "pageSize": 10})
        self.assertEqual(alias["resCode"], 1)
        self.assertEqual(alias["resData"]["total"], 1)

    def test_camera_task_switch_reflects_the_published_binding(self):
        WorkflowBinding.objects.create(
            stream=self.stream, name="运行中的流程", version=self.version, enabled=True)

        _, body = self.call("Camera/Query")
        task = body["resData"]["list"][0]["taskList"][0]

        self.assertEqual(task["status"], 1)
        self.assertEqual(task["enableStatus"], 1)

    def test_camera_add_update_and_batch_delete(self):
        _, added = self.call("Camera/Add", {
            "channelType": 0,
            "channelName": "新增通道",
            "url": "rtsp://admin:secret@10.0.0.1:554/stream",
            "externalChannelNo": "EXT-1",
        })
        self.assertEqual(added["resCode"], 1)
        stream_id = int(added["resData"]["videoChannelId"])
        stream = StreamModel.objects.get(pk=stream_id)
        self.assertEqual(stream.nickname, "新增通道")
        self.assertEqual(stream.pull_stream_ip, "10.0.0.1")
        self.assertEqual(stream.pull_stream_port, 554)
        self.assertEqual(stream.pull_stream_username, "admin")

        _, updated = self.call("Camera/Update", {
            "videoChannelId": stream_id,
            "channelName": "改名通道",
            "url": "rtsp://10.0.0.2/live",
        })
        self.assertEqual(updated["resCode"], 1)
        stream.refresh_from_db()
        self.assertEqual(stream.nickname, "改名通道")
        self.assertEqual(stream.pull_stream_ip, "10.0.0.2")

        _, deleted = self.call("Camera/BatchDelete", {"videoChannelIds": [stream_id]})
        self.assertEqual(deleted["resCode"], 1)
        self.assertFalse(StreamModel.objects.filter(pk=stream_id).exists())

    def test_usb_camera_list_is_empty_and_get_picture_is_permission_checked(self):
        _, body = self.call("Camera/QueryUsbCameraList")
        self.assertEqual(body["resData"]["rows"], [])

        response, body = self.call("Camera/Add", {
            "channelName": "无权限", "channelType": 0, "url": "rtsp://x/live",
        }, staff=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["resCode"], 0)
        self.assertIn("管理员权限", body["resMsg"][0]["msgText"])

        _, readable = self.call("Camera/Query", staff=False)
        self.assertEqual(readable["resCode"], 1)

    def test_task_config_round_trip_switch_and_delete(self):
        _, initial = self.call("Task/selectConfigByAlgorithmId", {
            "channelId": self.stream.pk,
            "algorithmId": self.workflow.pk,
        })
        self.assertEqual(initial["resCode"], 1)
        self.assertEqual(initial["resData"]["taskEnableStatus"], 0)
        self.assertEqual(initial["resData"]["taskConfig"]["areas"], [])
        self.assertIsInstance(json.loads(initial["resData"]["algorithmMetadata"])["params"], list)

        saved = {
            "channelId": self.stream.pk,
            "channelName": "兼容测试摄像头",
            "algorithmId": self.workflow.pk,
            "category": 0,
            "scheduleId": "all-day",
            "taskConfig": {
                "areas": [{
                    "name": "区域1",
                    "areaId": "area-1",
                    "points": [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5]],
                    "associatedAreas": [],
                    "linePoints": [],
                    "rgb": "24,144,255",
                    "params": [{"key": "id", "value": "area-1"}],
                }],
                "shieldedAreas": [],
                "params": [{"key": "param.conf", "value": "0.45"}],
            },
        }
        _, result = self.call("Task/saveOrUpdate", saved)
        self.assertEqual(result["resCode"], 1)
        binding = WorkflowBinding.objects.get(pk=int(result["resData"]["taskId"]))
        self.assertFalse(binding.enabled)
        self.assertEqual(binding.geometry["areas"][0]["name"], "区域1")

        _, detail = self.call("Task/selectConfigByAlgorithmId", {
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk,
        })
        self.assertEqual(detail["resData"]["taskConfig"]["areas"], saved["taskConfig"]["areas"])
        self.assertEqual(detail["resData"]["taskConfig"]["params"], saved["taskConfig"]["params"])
        self.assertEqual(detail["resData"]["scheduleId"], "all-day")
        self.assertEqual(detail["resData"]["taskEnableStatus"], 0)

        _, switched = self.call("Task/SwitchTask", {
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk, "switch": 1,
        })
        self.assertEqual(switched["resCode"], 1)
        binding.refresh_from_db()
        self.assertTrue(binding.enabled)
        self.stream.refresh_from_db()
        self.assertEqual(self.stream.analysis_enabled, 1)

        _, listed = self.call("Task/listChannel", {"algorithmId": self.workflow.pk})
        self.assertEqual(listed["resCode"], 1)
        self.assertEqual([item["id"] for item in listed["resData"]], [str(self.stream.pk)])

        _, all_info = self.call("Task/selectAllAlgorithmInfo", {"channelId": self.stream.pk})
        self.assertEqual(all_info["resData"]["algorithmIds"], [str(self.workflow.pk)])

        _, running = self.call("Task/runningDetail", {})
        self.assertEqual(len(running["resData"]["status"]), 1)
        self.assertEqual(running["resData"]["status"][0]["algorithmName"], self.workflow.name)
        self.assertTrue(running["resData"]["status"][0]["actionStatus"])

        _, batch = self.call("Task/BatchSwitchTask", {"tasks": [{
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk, "switch": 0,
        }]})
        self.assertEqual(batch["resCode"], 1)
        binding.refresh_from_db()
        self.assertFalse(binding.enabled)
        self.stream.refresh_from_db()
        self.assertEqual(self.stream.analysis_enabled, 0)

        _, deleted = self.call("Task/batchdelete", {"tasks": [{
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk,
        }]})
        self.assertEqual(deleted["resCode"], 1)
        self.assertFalse(WorkflowBinding.objects.filter(pk=binding.pk).exists())

    def test_algorithm_layout_detail_save_round_trip(self):
        _, detail = self.call("algorithm/layout/detail", {"id": self.workflow.pk})
        self.assertEqual(detail["resCode"], 1)
        items = json.loads(detail["resData"]["algorithmProcessdata"])
        self.assertEqual([item["actionId"] for item in items], ["frame", "motion"])

        _, saved = self.call("algorithm/layout/save", detail["resData"])
        self.assertEqual(saved, {"resCode": 1, "resMsg": [],
                                 "resData": {"id": self.workflow.pk}})
        again = self.call("algorithm/layout/detail", {"id": self.workflow.pk})[1]
        self.assertEqual(again["resData"], detail["resData"])

        _, actions = self.call("atomic/action/list", {"actionUsage": "1"})
        self.assertEqual(len(actions["resData"]["list"]), 9)

        _, layouts = self.call("algorithm/layout/list", {"algorithmUsage": "1"})
        self.assertEqual(layouts["resData"]["list"][0]["algorithmCode"], str(self.workflow.pk))

    def test_algorithm_page_add_update_delete_and_pass_flow(self):
        _, added = self.call("algorithm/add", {
            "algorithmName": "新场景任务",
            "algorithmCategory": 2,
            "algorithmUsage": 1,
            "remark": "说明",
        })
        self.assertEqual(added["resCode"], 1)
        workflow_id = int(added["resData"]["algorithmId"])

        _, page = self.call("algorithm/page", {
            "algorithmName": "新场景", "pageNum": 1, "pageSize": 10,
        })
        self.assertEqual(page["resCode"], 1, page)
        self.assertEqual(page["resData"]["total"], 1)
        self.assertEqual(page["resData"]["rows"][0]["algorithmId"], str(workflow_id))

        _, updated = self.call("algorithm/update", {
            "algorithmId": workflow_id, "algorithmName": "改名场景任务",
            "algorithmCategory": 3,
        })
        self.assertEqual(updated["resCode"], 1)
        self.assertEqual(Workflow.objects.get(pk=workflow_id).name, "改名场景任务")

        _, listed = self.call("Algorithm/PassFlowList", {})
        self.assertTrue(any(item["algorithmId"] == str(self.workflow.pk)
                            for item in listed["resData"]["list"]))

        _, deleted = self.call("algorithm/delete", {"algorithmId": workflow_id})
        self.assertEqual(deleted["resCode"], 1)
        self.assertTrue(Workflow.objects.get(pk=workflow_id).archived)

    def test_ptask_detect_pic_forwards_debug_results(self):
        trace = [
            {"node": "n-frame", "type": "frame", "state": "ran", "detail": {}},
            {"node": "n-detect", "type": "detect", "state": "ran", "detail": {
                "out": [{"objects": [{"label": "person", "score": 0.9,
                                      "box": [10, 20, 40, 60]}]}]
            }},
        ]
        with patch("app.workflows.compat.task._picture_bytes", return_value=b"image"), \
                patch("app.workflows.debug.decode_image", return_value=object()), \
                patch("app.workflows.compat.task._debug_run",
                      return_value={"trace": trace, "failed": [], "width": 100,
                                    "height": 200, "warnings": [], "duration": 1.0}):
            _, body = self.call("aihost/PTaskDetectPic", {
                "algorithmCode": self.workflow.pk,
                "image": "aW1hZ2U=",
            })
        self.assertEqual(body["resCode"], 1)
        data = body["resData"]
        self.assertEqual(data["schemaVersion"], 2)
        self.assertEqual(data["targetList"][0]["confidence"][0]["label"], "person")
        self.assertAlmostEqual(data["targetList"][0]["box"]["width"], 0.3)

        _, created = self.call("aihost/PTaskCreate", {
            "taskId": "t-1", "algorithmCode": self.workflow.pk,
        })
        self.assertEqual(created["resData"], {})

    def test_permissions_and_missing_login(self):
        response, body = self.call("Camera/Query", authenticated=False)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["resCode"], 0)

        response, body = self.call("Task/saveOrUpdate", {
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk,
            "taskConfig": {"areas": [], "shieldedAreas": [], "params": []},
        }, staff=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["resCode"], 0)
        self.assertIn("管理员权限", body["resMsg"][0]["msgText"])

        _, readable = self.call("Task/selectConfigByAlgorithmId", {
            "channelId": self.stream.pk, "algorithmId": self.workflow.pk,
        }, staff=False)
        self.assertEqual(readable["resCode"], 1)
