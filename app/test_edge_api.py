import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import RequestFactory, TestCase as DatabaseTestCase, override_settings

from app.models import AlgorithmModel, LLMModel
from app.workflows import edge_api, service
from app.workflows.graph import NODES, PALETTE_NODES
from app.workflows.models import Workflow


def default_config(node_type, **overrides):
    config = {
        key: deepcopy(spec.get("default"))
        for key, spec in NODES[node_type]["fields"].items()
    }
    config.update(overrides)
    return config


class EdgeApiTests(DatabaseTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def request(self, action, data=None, *, method="GET", staff=True, authenticated=True):
        data = data or {}
        if method == "GET":
            request = self.factory.get("/workflow/edge/api", {"action": action, **data})
        else:
            request = self.factory.post(
                f"/workflow/edge/api?action={action}",
                data=json.dumps(data, ensure_ascii=False),
                content_type="application/json",
            )
        if authenticated:
            request.session = {"user": {"id": 1, "is_staff": staff, "is_superuser": False}}
        else:
            request.session = {}
        request._dont_enforce_csrf_checks = True
        return edge_api.api(request)

    def payload(self, action, data=None, **options):
        response = self.request(action, data, **options)
        return response, json.loads(response.content)

    def graph(self):
        return {
            "schema": 1,
            "nodes": [
                {"id": "n-frame", "type": "frame", "config": default_config("frame"), "x": 0, "y": 0},
                {"id": "n-detect", "type": "detect",
                 "config": default_config("detect", model=1, labels=["person"]), "x": 280, "y": 0},
                {"id": "n-zone", "type": "zone_rule",
                 "config": default_config("zone_rule", labels=["person"]), "x": 560, "y": 0},
                {"id": "n-output", "type": "output",
                 "config": default_config("output", kind="entered_zone", title="东门区域入侵"),
                 "x": 840, "y": 0},
            ],
            "edges": [
                {"source": "n-frame", "output": "out", "target": "n-detect"},
                {"source": "n-detect", "output": "out", "target": "n-zone"},
                {"source": "n-zone", "output": "out", "target": "n-output"},
            ],
        }

    def workflow(self):
        return Workflow.objects.create(name="东门区域入侵", draft=self.graph())

    def test_catalog_contains_the_nine_palette_actions(self):
        response, body = self.payload("atomicActionList", {"actionUsage": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["resCode"], 1)
        self.assertEqual(body["resMsg"], [])
        actions = body["resData"]["list"]
        self.assertEqual([item["id"] for item in actions], list(PALETTE_NODES))
        self.assertEqual(len(actions), 9)
        for action in actions:
            self.assertIsInstance(action["inputParamConfig"], str)
            params = json.loads(action["inputParamConfig"])
            self.assertIsInstance(params, list)
            self.assertNotIn("input_map", [param["key"] for param in params])
            for param in params:
                self.assertIn(param["type"], {
                    "text", "textarea", "number", "select", "switch", "radio",
                    "labelsSelect", "modelSelect_detector", "modelSelect_qwen3vl",
                    "trackSelect", "visualQuestions",
                })
                self.assertIn(param["level"], {"1", "2"})
                self.assertEqual(param["regexpr"], "")

        by_id = {item["id"]: json.loads(item["inputParamConfig"]) for item in actions}
        detect = {param["key"]: param for param in by_id["detect"]}
        self.assertEqual(detect["model"]["type"], "modelSelect_detector")
        self.assertEqual(detect["labels"]["type"], "labelsSelect")
        self.assertEqual(detect["track"]["type"], "switch")
        self.assertEqual(detect["min_size"]["level"], "2")
        vlm = {param["key"]: param for param in by_id["vlm"]}
        self.assertEqual(vlm["model"]["type"], "modelSelect_qwen3vl")
        zone = {param["key"]: param for param in by_id["zone_rule"]}
        self.assertEqual(zone["region"]["type"], "select")
        self.assertEqual(zone["line"]["dependsOn"], {"key": "rule", "value": "line_crossing"})
        output = {param["key"]: param for param in by_id["output"]}
        self.assertEqual(output["dataset"]["dependsOn"], {"key": "sample", "value": "1"})

    def test_detail_and_save_round_trip_is_idempotent(self):
        workflow = self.workflow()
        _, detail_body = self.payload("algorithmLayoutDetail", {"id": workflow.pk})
        self.assertEqual(detail_body["resCode"], 1)
        detail = detail_body["resData"]
        items = json.loads(detail["algorithmProcessdata"])
        self.assertEqual(len(items), 4)
        self.assertEqual(items[0]["preFlowActionId"], "-1")
        self.assertTrue(all(item["flowActionId"] for item in items))
        metadata = json.loads(detail["algorithmMetadata"])
        self.assertTrue(metadata["params"])
        self.assertTrue(metadata["scheduleSupport"])
        self.assertIn("region", [head["value"] for head in metadata["region"]["heads"]])
        self.assertIn("主区域", [head["name"] for head in metadata["region"]["heads"]])

        response, saved = self.payload("saveAlgorithmLayout", detail, method="POST")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(saved, {"resCode": 1, "resMsg": [], "resData": {"id": workflow.pk}})
        stored = Workflow.objects.get(pk=workflow.pk)
        self.assertEqual({node["type"] for node in stored.draft["nodes"]},
                         {"frame", "detect", "zone_rule", "output"})
        revision = stored.draft_revision

        _, second_body = self.payload("algorithmLayoutDetail", {"id": workflow.pk})
        self.assertEqual(second_body["resData"], detail)

        self.payload("saveAlgorithmLayout", detail, method="POST")
        saved_again = Workflow.objects.get(pk=workflow.pk)
        self.assertEqual(saved_again.draft, stored.draft)
        self.assertEqual(saved_again.draft_revision, revision)
        _, third_body = self.payload("algorithmLayoutDetail", {"id": workflow.pk})
        self.assertEqual(third_body["resData"], detail)

    def test_invalid_graph_returns_chinese_error(self):
        workflow = self.workflow()
        items = [{
            "flowActionId": "n-bad",
            "preFlowActionId": "-1",
            "actionId": "not_a_node",
            "actionName": "坏节点",
            "configObject": {"params": []},
        }]
        response, body = self.payload("saveAlgorithmLayout", {
            "algorithmId": str(workflow.pk),
            "algorithmName": workflow.name,
            "algorithmProcessdata": json.dumps(items, ensure_ascii=False),
            "algorithmMetadata": "{}",
        }, method="POST")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["resCode"], 0)
        self.assertIn("未知节点类型", body["resMsg"][0]["msgText"])

    def test_non_staff_is_rejected_and_anonymous_is_401(self):
        response, body = self.payload("atomicActionList", staff=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["resCode"], 0)
        self.assertEqual(body["resMsg"][0]["msgText"], "需要管理员权限")

        response, _ = self.payload("atomicActionList", authenticated=False)
        self.assertEqual(response.status_code, 401)

    def test_model_lists_use_the_contract_fields(self):
        detector = AlgorithmModel.objects.create(
            name="YOLOv8 检测", task_type="detect", state=1,
            labels='["person", "car"]', conf_threshold=0.35,
        )
        llm = LLMModel.objects.create(
            user_id=1, code="qwen-vl", name="视觉大模型",
            model_name="qwen3-vl", api_url="http://127.0.0.1:8000/v1",
            inference_tool="OpenAI",
        )

        _, body = self.payload("atomicModelList", {"actionId": "detect"})
        rows = body["resData"]["list"]
        self.assertEqual(rows, [{"code": str(detector.pk), "name": detector.name,
                                 "labels": ["person", "car"], "conf": 0.35}])

        _, body = self.payload("atomicModelList", {"actionId": "vlm"})
        self.assertEqual(body["resData"]["list"], [
            {"code": str(llm.pk), "name": "视觉大模型", "labels": [], "conf": 0.0},
        ])

    def test_sync_publishes_the_saved_layout(self):
        workflow = self.workflow()
        _, detail_body = self.payload("algorithmLayoutDetail", {"id": workflow.pk})
        detail = detail_body["resData"]
        self.payload("saveAlgorithmLayout", detail, method="POST")
        with patch.object(service, "publish_problems", return_value=[]), \
                patch.object(service, "resolve_resources", return_value={"detectors": {}, "vlms": {}, "connectors": {}}):
            _, body = self.payload("syncAlgParamToTaskConfig", {"ids": [workflow.pk]}, method="POST")
        self.assertEqual(body, {"resCode": 1, "resMsg": [], "resData": {}})
        stored = Workflow.objects.get(pk=workflow.pk)
        self.assertIsNotNone(stored.active_version_id)
        self.assertNotIn("params", stored.active_version.graph)
        self.assertEqual(stored.active_version.models_snapshot["params"], stored.draft["params"])

    def test_export_writes_json_under_media(self):
        workflow = self.workflow()
        with TemporaryDirectory() as directory, \
                override_settings(MEDIA_ROOT=directory, MEDIA_URL="/media/"):
            response, body = self.payload("exportSingleAlg", {"id": workflow.pk})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(body["resCode"], 1)
            self.assertTrue(body["resData"]["url"].startswith("/media/edge_exports/"))
            exported = Path(directory) / "edge_exports" / f"algorithm-{workflow.pk}.json"
            self.assertTrue(exported.is_file())
            self.assertEqual(json.loads(exported.read_text("utf-8"))["algorithmId"], str(workflow.pk))
