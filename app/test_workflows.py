from datetime import datetime, timedelta
from pathlib import Path
import os
import json
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

import numpy as np
from django.test import TestCase as DatabaseTestCase
from django.test import Client, RequestFactory
from django.core.files.uploadedfile import SimpleUploadedFile
from unittest.mock import patch

from app.workflows.engine import Evaluator, Frame, inference_profile, render_template, resolve_config
from app.workflows.graph import GraphError, compile_graph
from app.workflows.models import (Workflow, WorkflowBinding, WorkflowCount, WorkflowJob, WorkflowJoinReceipt,
                                  WorkflowDataset, WorkflowDatasetVersion, WorkflowReport, WorkflowReportSchedule, WorkflowSample,
                                  WorkflowAsset, WorkflowVersion, WorkflowConnector, WorkflowKnowledge)
from app.models import (AlgorithmModel, BizAlgorithmModel, CountBucketModel, NotificationChannel,
                        StreamModel)
from app.workflows.presets import templates


def graph(nodes, edges):
    return {"schema": 1,
            "nodes": [dict(id=ident, type=kind, config=config, x=0, y=0) for ident, kind, config in nodes],
            "edges": [dict(source=source, output=port, target=target) for source, port, target in edges]}


class WorkflowEditorHttpTests(DatabaseTestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        session = self.client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        self.graph = graph([("camera", "frame", {}), ("motion", "motion", {}),
                            ("record", "record", {"kind": "change", "title": "画面变化"})],
                           [("camera", "out", "motion"), ("motion", "changed", "record")])

    def editor_token(self):
        page = self.client.get("/workflow/editor")
        self.assertEqual(page.status_code, 200)
        token = str(page.context["csrf_token"])
        self.assertContains(page, f'<meta name="csrf-token" content="{token}">', html=True)
        return token

    def post_action(self, payload, token=None):
        headers = {"Origin": "http://testserver"}
        if token:
            headers["X-CSRFToken"] = token
        return self.client.post("/workflow/api", payload, content_type="application/json", headers=headers)

    def test_canvas_can_save_and_publish_with_tokens_from_multiple_pages(self):
        first_token = self.editor_token()
        second_token = self.editor_token()
        saved = self.post_action({"action": "save", "name": "回归测试", "graph": self.graph}, first_token)
        self.assertEqual(saved.status_code, 200, saved.content.decode())
        result = saved.json()["data"]
        published = self.post_action({"action": "publish", "id": result["id"], "revision": result["revision"]},
                                     second_token)
        self.assertEqual(published.status_code, 200, published.content.decode())
        workflow = Workflow.objects.get(pk=result["id"])
        self.assertEqual(workflow.active_version_id, published.json()["data"]["id"])
        self.assertEqual(workflow.active_version.graph["edges"], self.graph["edges"])

    def test_save_reports_whether_the_draft_differs_from_the_published_version(self):
        token = self.editor_token()
        saved = self.post_action({"action": "save", "name": "草稿状态", "graph": self.graph}, token).json()["data"]
        self.assertFalse(saved["draft_changed"])
        published = self.post_action({"action": "publish", "id": saved["id"], "revision": saved["revision"]},
                                     token).json()["data"]
        changed = graph([("camera", "frame", {}), ("motion", "motion", {}),
                         ("record", "record", {"kind": "change", "title": "改过的标题"})],
                        [("camera", "out", "motion"), ("motion", "changed", "record")])
        saved = self.post_action({"action": "save", "id": saved["id"], "revision": saved["revision"],
                                  "name": "草稿状态", "graph": changed}, token).json()["data"]
        self.assertTrue(saved["draft_changed"])
        saved = self.post_action({"action": "save", "id": saved["id"], "revision": saved["revision"],
                                  "name": "草稿状态", "graph": changed}, token).json()["data"]
        self.assertTrue(saved["draft_changed"])
        self.post_action({"action": "publish", "id": saved["id"], "revision": saved["revision"]}, token)
        saved = self.post_action({"action": "save", "id": saved["id"], "revision": saved["revision"],
                                  "name": "草稿状态", "graph": changed}, token).json()["data"]
        self.assertFalse(saved["draft_changed"])
        self.assertEqual(published["number"], 1)

    def test_canvas_rejects_missing_csrf_with_a_json_error(self):
        self.editor_token()
        response = self.post_action({"action": "save", "name": "回归测试", "graph": self.graph})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.json()["ok"])
        self.assertFalse(Workflow.objects.exists())

    def test_trusted_external_origin_can_use_workflow_api(self):
        token = self.editor_token()
        response = self.client.post(
            "/workflow/api",
            {"action": "save", "name": "外部域回归测试", "graph": self.graph},
            content_type="application/json",
            HTTP_HOST="yolo.bj.pagep.cn",
            HTTP_ORIGIN="https://yolo.bj.pagep.cn",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertTrue(response.json()["ok"])

    def test_read_only_user_cannot_save_even_with_valid_csrf(self):
        session = self.client.session
        session["user"] = {"id": 1, "is_staff": False}
        session.save()
        token = self.editor_token()
        response = self.post_action({"action": "save", "name": "回归测试", "graph": self.graph}, token)
        self.assertEqual(response.status_code, 403)
        self.assertIn("管理员权限", response.json()["error"])
        self.assertFalse(Workflow.objects.exists())

    def test_workflow_page_exposes_binding_geometry_editor(self):
        page = self.client.get("/workflow/bindings")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="bindingModal"')
        self.assertContains(page, 'id="bindingOverview"')
        self.assertContains(page, 'id="bindingFilterStream"')
        self.assertContains(page, 'id="bindingFilterStatus"')
        self.assertContains(page, 'id="bindingSearch"')
        self.assertContains(page, 'id="bindingList"')
        self.assertContains(page, 'id="bindingWorkflow"')
        self.assertContains(page, 'id="bindingVersion"')
        self.assertContains(page, 'id="bindingSlots"')
        self.assertContains(page, "easyplayer-pro.js")

    def test_workflow_page_alias_and_editor_help_text(self):
        self.assertEqual(self.client.get("/workflow/").status_code, 200)
        self.assertContains(self.client.get("/workflow/"), "新建业务流程")
        self.assertEqual(self.client.get("/workflow/editor").status_code, 200)
        data = self.client.get("/workflow/api?action=bootstrap").json()["data"]
        self.assertTrue(data["templates"])
        self.assertTrue(all(item.get("description") for item in data["templates"]))
        for name in ("detect", "vlm", "lookup", "record"):
            self.assertTrue(data["nodes"][name]["description"])
        self.assertEqual(data["nodes"]["motion"]["output_help"]["changed"]["label"], "有变化")
        self.assertTrue(data["nodes"]["motion"]["output_help"]["still"]["detail"])

    def test_workflow_can_be_created_from_list_with_a_template(self):
        token = self.editor_token()
        response = self.post_action({"action": "create", "name": "列表创建", "template": "area"}, token)
        self.assertEqual(response.status_code, 200, response.content.decode())
        result = response.json()["data"]
        workflow = Workflow.objects.get(pk=result["id"])
        self.assertEqual(workflow.name, "列表创建")
        self.assertGreater(len(workflow.draft["nodes"]), 1)

    def test_bootstrap_reports_unrunnable_versions_before_binding(self):
        model = AlgorithmModel.objects.create(name="历史模型", state=1, task_type="detect",
                                              labels=json.dumps(["person"]))
        workflow = Workflow.objects.create(name="历史坏版本", draft=self.graph)
        broken = WorkflowVersion.objects.create(
            workflow=workflow, number=1, publisher_id=1,
            graph=graph([("camera", "frame", {}),
                         ("detect", "detect", {"model": model.pk, "labels": []})],
                        [("camera", "out", "detect")]))
        Workflow.objects.filter(pk=workflow.pk).update(active_version=broken)

        data = self.client.get("/workflow/api?action=bootstrap").json()["data"]
        row = next(item for item in data["workflows"] if item["id"] == workflow.pk)
        self.assertEqual(row["versions"][0]["number"], 1)
        self.assertTrue(row["versions"][0]["problems"])

    def test_workflow_list_surfaces_dual_trigger_flows(self):
        token = self.editor_token()
        created = self.post_action({"action": "create", "name": "双触发列表", "template": "event_timer"}, token)
        self.assertEqual(created.status_code, 200, created.content.decode())
        timer = self.post_action({"action": "create", "name": "定时巡检列表", "template": "timer_patrol"}, token)
        self.assertEqual(timer.status_code, 200, timer.content.decode())
        result = self.client.get("/workflow/api?action=workflows").json()["data"]
        event_template = next(item for item in result["templates"] if item["key"] == "event_timer")
        self.assertIn("双触发", event_template["tags"])
        row = next(item for item in result["items"] if item["name"] == "双触发列表")
        self.assertEqual(row["trigger_kind"], "hybrid")
        self.assertEqual(row["trigger_label"], "双触发")
        self.assertIn("目标出现", row["trigger_detail"])
        self.assertIn("定时（每 10 分钟）", row["trigger_detail"])
        row = next(item for item in result["items"] if item["name"] == "定时巡检列表")
        self.assertEqual(row["trigger_kind"], "timer")
        self.assertEqual(row["trigger_label"], "定时触发")
        self.assertIn("每 10 分钟", row["trigger_detail"])

    def test_workflow_list_treats_an_inline_interval_as_a_timer_trigger(self):
        value = graph([("camera", "frame", {}), ("timer", "interval", {"seconds": 60}),
                       ("detect", "detect", {})],
                      [("camera", "out", "timer"), ("timer", "out", "detect")])
        Workflow.objects.create(name="串联节流不是双触发", draft=value)
        result = self.client.get("/workflow/api?action=workflows").json()["data"]
        row = next(item for item in result["items"] if item["name"] == "串联节流不是双触发")
        self.assertEqual(row["trigger_kind"], "timer")
        self.assertEqual(row["trigger_label"], "定时触发")
        self.assertIn("每分钟", row["trigger_detail"])

    def test_workflow_list_recognises_shared_video_event_and_timer_branches(self):
        value = graph(
            [("camera", "frame", {}),
             ("person", "detect", {}),
             ("present", "appear", {"grace": 5}),
             ("event", "record", {"kind": "intrusion", "title": "人员出现"}),
             ("timer", "interval", {"seconds": 600}),
             ("patrol", "record", {"kind": "patrol", "title": "定时巡检"})],
            [("camera", "out", "person"), ("person", "out", "present"),
             ("present", "out", "event"), ("camera", "out", "timer"),
             ("timer", "out", "patrol")])
        Workflow.objects.create(name="共享视频入口的双触发", draft=value)
        result = self.client.get("/workflow/api?action=workflows").json()["data"]
        row = next(item for item in result["items"] if item["name"] == "共享视频入口的双触发")
        self.assertEqual(row["trigger_kind"], "hybrid")
        self.assertEqual(row["trigger_label"], "双触发")
        self.assertIn("目标出现", row["trigger_detail"])
        self.assertIn("定时（每 10 分钟）", row["trigger_detail"])

    def test_archived_workflow_can_be_listed_and_restored(self):
        token = self.editor_token()
        created = self.post_action({"action": "create", "name": "可恢复流程", "template": "timer_patrol"}, token)
        self.assertEqual(created.status_code, 200, created.content.decode())
        workflow_id = created.json()["data"]["id"]

        archived = self.post_action({"action": "archive", "id": workflow_id}, token)
        self.assertEqual(archived.status_code, 200, archived.content.decode())
        self.assertTrue(archived.json()["data"]["archived"])
        self.assertTrue(Workflow.objects.get(pk=workflow_id).archived)

        active = self.client.get("/workflow/api?action=workflows").json()["data"]
        self.assertNotIn(workflow_id, [item["id"] for item in active["items"]])
        archived_list = self.client.get("/workflow/api?action=workflows&archived=1").json()["data"]
        self.assertTrue(archived_list["archived"])
        row = next(item for item in archived_list["items"] if item["id"] == workflow_id)
        self.assertTrue(row["archived"])

        restored = self.post_action({"action": "restore", "id": workflow_id}, token)
        self.assertEqual(restored.status_code, 200, restored.content.decode())
        self.assertFalse(restored.json()["data"]["archived"])
        self.assertFalse(Workflow.objects.get(pk=workflow_id).archived)
        active = self.client.get("/workflow/api?action=workflows").json()["data"]
        self.assertIn(workflow_id, [item["id"] for item in active["items"]])

    def test_knowledge_and_unused_connector_can_be_deleted(self):
        token = self.editor_token()
        knowledge = WorkflowKnowledge.objects.create(collection="出库规则", title="核验口径", text="必须有出库单")
        response = self.post_action({"action": "delete_knowledge", "id": knowledge.pk}, token)
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertFalse(WorkflowKnowledge.objects.filter(pk=knowledge.pk).exists())

        connector = WorkflowConnector.objects.create(name="ERP", url="https://example.com/api/orders",
                                                    token_env="ERP_TOKEN")
        response = self.post_action({"action": "delete_connector", "id": connector.pk}, token)
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertFalse(WorkflowConnector.objects.filter(pk=connector.pk).exists())

    def test_knowledge_edit_accepts_the_id_sent_by_the_form(self):
        token = self.editor_token()
        knowledge = WorkflowKnowledge.objects.create(collection="出库规则", title="核验口径", text="必须有出库单")
        for sent_id in (str(knowledge.pk), knowledge.pk):
            response = self.post_action({"action": "knowledge", "id": sent_id, "collection": "出库规则",
                                         "title": f"核验口径{sent_id}", "text": "必须有出库单"}, token)
            self.assertEqual(response.status_code, 200, response.content.decode())
            self.assertEqual(response.json()["data"]["id"], knowledge.pk)
        knowledge.refresh_from_db()
        self.assertEqual(knowledge.title, f"核验口径{knowledge.pk}")

    def test_knowledge_edit_reports_the_offending_field(self):
        token = self.editor_token()
        knowledge = WorkflowKnowledge.objects.create(collection="出库规则", title="核验口径", text="必须有出库单")
        response = self.post_action({"action": "knowledge", "id": knowledge.pk, "collection": "出库规则",
                                    "title": "   ", "text": "必须有出库单"}, token)
        self.assertEqual(response.status_code, 400)
        self.assertIn("标题", response.json()["error"])

    def test_connector_edit_accepts_the_id_sent_by_the_form(self):
        token = self.editor_token()
        with mock.patch.dict(os.environ, {"CHAOXI_WORKFLOW_CONNECTOR_ORIGINS": "https://erp.example.com"}):
            created = self.post_action({"action": "connector", "name": "ERP", "url": "https://erp.example.com/orders",
                                        "token_env": "CHAOXI_WORKFLOW_TOKEN_ERP", "enabled": True}, token)
            self.assertEqual(created.status_code, 200, created.content.decode())
            connector_id = created.json()["data"]["id"]
            edited = self.post_action({"action": "connector", "id": str(connector_id), "name": "ERP2",
                                       "url": "https://erp.example.com/orders", "token_env": "CHAOXI_WORKFLOW_TOKEN_ERP",
                                       "enabled": False}, token)
        self.assertEqual(edited.status_code, 200, edited.content.decode())
        connector = WorkflowConnector.objects.get(pk=connector_id)
        self.assertEqual((connector.name, connector.enabled), ("ERP2", False))
        self.assertEqual(WorkflowConnector.objects.count(), 1)

    def test_empty_dataset_can_be_deleted_but_reviewed_samples_block_it(self):
        token = self.editor_token()
        created = self.post_action({"action": "dataset", "name": "误建数据集", "labels": ["person"]}, token)
        self.assertEqual(created.status_code, 200, created.content.decode())
        empty_id = created.json()["data"]["id"]
        removed = self.post_action({"action": "delete_dataset", "id": str(empty_id)}, token)
        self.assertEqual(removed.status_code, 200, removed.content.decode())
        self.assertFalse(WorkflowDataset.objects.filter(pk=empty_id).exists())

        kept = WorkflowDataset.objects.create(name="已收样本", labels=["person"])
        workflow = Workflow.objects.create(name="样本流程", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)
        asset = WorkflowAsset.objects.create(stream=None, path="assets/delete-guard.jpg", width=10, height=10,
                                             size=8, captured_at=datetime(2026, 11, 26, 9))
        sample = WorkflowSample.objects.create(id="delete-guard-sample", dataset=kept, version=version,
                                               asset=asset, status="pending")
        blocked = self.post_action({"action": "delete_dataset", "id": kept.pk}, token)
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("不能删除", blocked.json()["error"])
        self.assertTrue(WorkflowDataset.objects.filter(pk=kept.pk).exists())
        sample.delete()

    def test_template_prefill_picks_a_model_that_has_the_requested_labels(self):
        chinese = AlgorithmModel.objects.create(name="A 中文模型", state=1, task_type="detect",
                                                labels=json.dumps(["人"], ensure_ascii=False))
        coco = AlgorithmModel.objects.create(name="B COCO 模型", state=1, task_type="detect",
                                             labels=json.dumps(["person", "car"]))
        token = self.editor_token()
        response = self.post_action({"action": "create", "name": "模板预填", "template": "area"}, token)
        self.assertEqual(response.status_code, 200, response.content.decode())
        workflow = Workflow.objects.get(pk=response.json()["data"]["id"])
        detect = next(item for item in workflow.draft["nodes"] if item["type"] == "detect")
        self.assertEqual(detect["config"]["model"], coco.id)
        self.assertNotEqual(detect["config"]["model"], chinese.id)

    def test_duplicate_workflow_name_returns_a_friendly_error(self):
        token = self.editor_token()
        first = self.post_action({"action": "create", "name": "重复流程", "template": "area"}, token)
        self.assertEqual(first.status_code, 200, first.content.decode())
        duplicate = self.post_action({"action": "create", "name": "重复流程", "template": "area"}, token)
        self.assertEqual(duplicate.status_code, 400)
        self.assertFalse(duplicate.json()["ok"])
        self.assertIn("名称已存在", duplicate.json()["error"])
        self.assertEqual(Workflow.objects.filter(name="重复流程").count(), 1)

    def test_version_action_returns_published_graph(self):
        token = self.editor_token()
        saved = self.post_action({"action": "save", "name": "版本图读取", "graph": self.graph}, token)
        self.assertEqual(saved.status_code, 200, saved.content.decode())
        result = saved.json()["data"]
        published = self.post_action({"action": "publish", "id": result["id"], "revision": result["revision"]}, token)
        self.assertEqual(published.status_code, 200, published.content.decode())
        version_id = published.json()["data"]["id"]
        response = self.client.get("/workflow/api", {"action": "version", "id": str(version_id)})
        self.assertEqual(response.status_code, 200, response.content.decode())
        data = response.json()["data"]
        self.assertEqual(data["id"], version_id)
        self.assertEqual(data["graph"], WorkflowVersion.objects.get(pk=version_id).graph)

    def test_camera_binding_can_be_saved_and_read_while_analysis_is_offline(self):
        token = self.editor_token()
        camera = StreamModel.objects.create(user_id=1, sort=0, code="canvas", app="live", name="canvas",
            nickname="画布测试摄像头", pull_stream_url="rtsp://127.0.0.1/canvas", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=0)
        workflow = Workflow.objects.create(name="画布测试流程", draft=self.graph)
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph=self.graph, publisher_id=1)
        with patch("app.analysis.manager.AnalysisManager") as manager:
            manager.return_value.reload_zones.side_effect = RuntimeError("分析未运行")
            saved = self.post_action({"action": "bind", "workflow": workflow.pk, "stream": camera.pk,
                                      "version": version.pk, "name": "验收布控"}, token)
        self.assertEqual(saved.status_code, 200, saved.content.decode())
        self.assertFalse(saved.json()["data"]["reload_requested"])
        binding_id = saved.json()["data"]["id"]
        response = self.client.get("/workflow/api", {"action": "binding", "stream": str(camera.pk)})
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual([item["id"] for item in response.json()["data"]], [binding_id])
        duplicate = self.post_action({"action": "bind", "workflow": workflow.pk, "stream": camera.pk,
                                      "version": version.pk, "name": "验收布控"}, token)
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("已经启用了该流程", duplicate.json()["error"])
        invalid = self.client.get("/workflow/api?action=binding&stream=invalid")
        self.assertEqual(invalid.status_code, 400)

    def test_batch_disable_and_enable_bindings(self):
        token = self.editor_token()
        camera = StreamModel.objects.create(user_id=1, sort=0, code="batch", app="live", name="batch",
            nickname="批量布控摄像头", pull_stream_url="rtsp://127.0.0.1/batch", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=0)
        workflow = Workflow.objects.create(name="批量布控流程", draft=self.graph)
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph=self.graph, publisher_id=1)
        binding = WorkflowBinding.objects.create(stream=camera, version=version, name="批量布控",
                                                 enabled=True, geometry={})
        with patch("app.analysis.manager.AnalysisManager") as manager:
            manager.return_value.reload_zones.side_effect = RuntimeError("分析未运行")
            disabled = self.post_action({"action": "disable_bindings", "ids": [binding.pk]}, token)
            self.assertEqual(disabled.status_code, 200, disabled.content.decode())
            self.assertEqual(disabled.json()["data"]["disabled"], 1)
            binding.refresh_from_db()
            self.assertFalse(binding.enabled)
            enabled = self.post_action({"action": "enable_bindings", "ids": [binding.pk]}, token)
            self.assertEqual(enabled.status_code, 200, enabled.content.decode())
            self.assertEqual(enabled.json()["data"]["enabled"], 1)
            binding.refresh_from_db()
            self.assertTrue(binding.enabled)

    def test_batch_binding_actions_reject_empty_selection(self):
        token = self.editor_token()
        for action in ("disable_bindings", "enable_bindings"):
            response = self.post_action({"action": action, "ids": []}, token)
            self.assertEqual(response.status_code, 400)
            self.assertFalse(response.json()["ok"])

    def test_validate_graph_api_returns_ok_errors_structure(self):
        valid = graph([("camera", "frame", {}), ("motion", "motion", {}),
                       ("record", "record", {"kind": "change", "title": "画面变化"})],
                      [("camera", "out", "motion"), ("motion", "changed", "record")])
        response = self.client.get("/workflow/api", {"action": "validate_graph",
                                                     "graph": json.dumps(valid)})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["warnings"], [])

        invalid = graph([("camera", "frame", {}),
                         ("detector", "detect", {"model": 1, "labels": ["person"]}),
                         ("area", "area", {"scope": "region"})],
                        [("camera", "out", "detector"), ("detector", "out", "area")])
        response = self.client.get("/workflow/api", {"action": "validate_graph",
                                                     "graph": json.dumps(invalid)})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["errors"])
        self.assertEqual(payload["warnings"], [])
        error = payload["errors"][0]
        self.assertEqual(set(error), {"node", "message"})
        self.assertEqual(error["node"], "area")
        self.assertIn("目标检测", error["message"])
        self.assertIn("区域入侵", error["message"])

    def test_validate_graph_api_accepts_post_and_requires_login(self):
        token = self.editor_token()
        response = self.post_action({"action": "validate_graph", "graph": self.graph}, token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        anonymous = Client().get("/workflow/api", {"action": "validate_graph", "graph": "{}"})
        self.assertEqual(anonymous.status_code, 302)
        self.assertEqual(anonymous.headers["Location"], "/login")

    def test_validate_graph_api_rejects_malformed_and_oversized_payloads(self):
        malformed = self.client.get("/workflow/api", {"action": "validate_graph", "graph": "{not-json"})
        self.assertEqual(malformed.status_code, 400)
        self.assertFalse(malformed.json()["ok"])
        self.assertEqual(malformed.json()["warnings"], [])

        token = self.editor_token()
        nodes = [{"id": f"r{index}", "type": "record",
                  "config": {"kind": "x", "title": "y" * 4000}} for index in range(45)]
        oversized = self.post_action({"action": "validate_graph",
                                      "graph": {"schema": 1, "nodes": nodes, "edges": []}}, token)
        self.assertEqual(oversized.status_code, 200)
        self.assertFalse(oversized.json()["ok"])
        self.assertIn("大小", oversized.json()["errors"][0]["message"])


class WorkflowDebugHttpTests(DatabaseTestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        session = self.client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        self.graph = graph([("camera", "frame", {}), ("motion", "motion", {}),
                            ("record", "record", {"kind": "debug", "title": "调试"})],
                           [("camera", "out", "motion"), ("motion", "changed", "record")])
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patch = patch("app.workflows.views._debug_dir", return_value=Path(self.temp.name))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def token(self):
        page = self.client.get("/workflow/editor")
        self.assertEqual(page.status_code, 200)
        return str(page.context["csrf_token"])

    def image(self):
        import cv2

        ok, encoded = cv2.imencode(".jpg", np.full((64, 96, 3), 180, dtype=np.uint8))
        self.assertTrue(ok)
        return SimpleUploadedFile("frame.jpg", encoded.tobytes(), content_type="image/jpeg")

    def test_debug_returns_trace_and_reuses_the_uploaded_frame(self):
        response = self.client.post("/workflow/debug", {
            "graph": json.dumps(self.graph, ensure_ascii=False), "geometry": "{}", "fps": "2",
            "image": self.image(),
        }, headers={"X-CSRFToken": self.token()})
        self.assertEqual(response.status_code, 200, response.content.decode())
        data = response.json()["data"]
        self.assertEqual([item["node"] for item in data["trace"]], ["camera", "motion", "record"])
        self.assertEqual(data["failed"], [])
        self.assertTrue(data["token"])
        image = self.client.get(data["image"])
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image["Content-Type"], "image/jpeg")

        rerun = self.client.post("/workflow/debug", json.dumps({
            "token": data["token"], "until": "motion", "live_vlm": False,
        }), content_type="application/json", headers={"X-CSRFToken": self.token()})
        self.assertEqual(rerun.status_code, 200, rerun.content.decode())
        trace = rerun.json()["data"]["trace"]
        self.assertEqual([item["node"] for item in trace], ["camera", "motion"])

    def test_debug_requires_staff_and_a_valid_token(self):
        session = self.client.session
        session["user"] = {"id": 2, "is_staff": False}
        session.save()
        denied = self.client.post("/workflow/debug", {
            "graph": json.dumps(self.graph), "image": self.image(),
        }, headers={"X-CSRFToken": self.token()})
        self.assertEqual(denied.status_code, 403)
        session = self.client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        missing = self.client.post("/workflow/debug", json.dumps({"token": "0" * 32}),
                                   content_type="application/json",
                                   headers={"X-CSRFToken": self.token()})
        self.assertEqual(missing.status_code, 400)
        self.assertIn("不存在或已过期", missing.json()["error"])

    def test_debug_action_nodes_are_dry_run_and_do_not_write_alarms(self):
        from app.models import AlarmModel
        from app.workflows.models import WorkflowEvent

        value = graph([("camera", "frame", {}), ("motion", "motion", {}),
                       ("alarm", "alarm", {"kind": "entered_zone", "title": "调试告警",
                                           "severity": "warning", "require_review": False})],
                      [("camera", "out", "motion"), ("motion", "changed", "alarm")])
        alarms, events = AlarmModel.objects.count(), WorkflowEvent.objects.count()
        response = self.client.post("/workflow/debug", {
            "graph": json.dumps(value, ensure_ascii=False), "geometry": "{}", "fps": "2",
            "image": self.image(),
        }, headers={"X-CSRFToken": self.token()})
        self.assertEqual(response.status_code, 200, response.content.decode())
        data = response.json()["data"]
        self.assertEqual(data["failed"], [])
        trace = next(item for item in data["trace"] if item["node"] == "alarm")
        packet = trace["detail"]["out"][0]
        self.assertTrue(packet["alarm"]["dry_run"])
        self.assertTrue(packet["alarm"]["id"].startswith("debug-"))
        self.assertEqual(AlarmModel.objects.count(), alarms)
        self.assertEqual(WorkflowEvent.objects.count(), events)

    def test_debug_runs_single_node_before_downstream_is_configured(self):
        from app.workflows.debug import run_debug

        value = graph([("camera", "frame", {}),
                       ("detect", "detect", {"model": 1, "labels": ["person"]})],
                      [("camera", "out", "detect")])
        models = {"1": {"id": 1, "labels": ["person"], "model_file": "/tmp/model.pt", "revision": None}}
        with patch("app.workflows.debug.debug_models", return_value=models), \
                patch("app.workflows.debug.DebugAdapter.infer", return_value={"status": "ok", "detections": []}):
            result = run_debug(value, {}, np.zeros((16, 16, 3), dtype=np.uint8), until="detect")
        self.assertEqual([item["node"] for item in result["trace"]], ["camera", "detect"])
        self.assertEqual(result["trace"][-1]["state"], "ran")
        self.assertTrue(any("当前流程尚未完成" in item["message"] for item in result["warnings"]))

    def test_debug_reports_missing_upstream_for_until_node(self):
        from app.workflows.debug import run_debug

        value = graph([("camera", "frame", {}), ("detect", "detect", {})], [])
        result = run_debug(value, {}, np.zeros((16, 16, 3), dtype=np.uint8), until="detect")
        self.assertTrue(any(item["node"] == "detect" and "缺少上游输入" in item["message"]
                            for item in result["warnings"]))


class WorkflowGraphTests(TestCase):
    def test_strict_compile_requires_geometry_slot_names(self):
        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("region", "presence", {"region": ""}),
                       ("event", "record", {"kind": "entered", "title": "entered"})],
                      [("camera", "out", "detector"), ("detector", "out", "region"),
                       ("region", "out", "event")])
        with self.assertRaises(GraphError):
            compile_graph(value)
        self.assertEqual(compile_graph(value, strict=False).nodes["region"]["config"]["region"], "")

    def test_yolo_nodes_accept_selected_model_categories_and_all_categories(self):
        for node_type in ("detect", "detect_async"):
            with self.subTest(node_type=node_type):
                selected = graph([("camera", "frame", {}),
                                  ("detector", node_type, {"model": 1, "labels": ["person", "car"]}),
                                  ("event", "record", {"kind": "detected", "title": "detected"})],
                                 [("camera", "out", "detector"), ("detector", "out", "event")])
                self.assertEqual(compile_graph(selected).nodes["detector"]["config"]["labels"], ["person", "car"])
                selected["nodes"][1]["config"]["labels"] = []
                self.assertEqual(compile_graph(selected).nodes["detector"]["config"]["labels"], [])

    def test_input_map_and_template_are_resolved_from_upstream_fields(self):
        value = graph([("camera", "frame", {}), ("motion", "motion", {}),
                       ("event", "record", {"kind": "ticket", "title": "{{vision.fields.box_code}}",
                                            "input_map": {"kind": "vision.fields.ticket_type"}})],
                      [("camera", "out", "motion"), ("motion", "changed", "event")])
        compiled = compile_graph(value)
        data = {"vision": {"fields": {"box_code": "SF-2048", "ticket_type": "dispatch"}}}
        missing = []
        resolved = resolve_config("record", compiled.nodes["event"]["config"], data, missing)
        self.assertEqual(resolved["kind"], "dispatch")
        self.assertEqual(resolved["title"], "SF-2048")
        self.assertEqual(missing, [])
        self.assertEqual(render_template("{{vision.fields.missing}}/x", data, missing), "/x")
        self.assertEqual(missing, ["vision.fields.missing"])

    def test_input_map_rejects_unknown_or_unmappable_parameters(self):
        value = graph([("camera", "frame", {}), ("motion", "motion", {}),
                       ("event", "record", {"kind": "x", "title": "x",
                                            "input_map": {"missing": "fact.kind"}})],
                      [("camera", "out", "motion"), ("motion", "changed", "event")])
        with self.assertRaises(GraphError):
            compile_graph(value)
        value["nodes"][2]["config"]["input_map"] = {"require_review": "fact.kind"}
        with self.assertRaises(GraphError):
            compile_graph(value)

    def test_probe_and_vision_results_tolerate_model_aliases(self):
        from app.workflows.providers import parse_probe, parse_vision

        parsed = parse_vision('{"summary":"ok","scenes":{"smoke":{"status":"match","score":92,"reason":"可见"}},'
                              '"fields":{"box_code":"SF-1"}}',
                              {"scenes": [{"key": "smoke"}], "fields_out": ["box_code"]})
        self.assertEqual(parsed["scenes"]["smoke"]["status"], "hit")
        self.assertEqual(parsed["scenes"]["smoke"]["score"], 0.92)
        self.assertEqual(parsed["fields"], {"box_code": "SF-1"})
        probe = parse_probe("```json\n" + '{"summary":"ok","fields":{"ticket":"A1"},'
                            '"scenes":{"carrying":{"prompt":"是否搬箱？","status":"active","score":90,'
                            '"reason":"可见"}}}' + "\n```")
        self.assertTrue(probe["probe"])
        self.assertEqual(probe["scenes"]["carrying"]["status"], "hit")
        self.assertEqual(probe["scenes"]["carrying"]["score"], 0.9)
        self.assertEqual(probe["scenes"]["carrying"]["prompt"], "是否搬箱？")

    def test_vision_mode_separates_understanding_and_judgement(self):
        from app.workflows.providers import parse_vision, vision_mode, vision_requests

        config = {"mode": "understand", "fields_out": ["box_code"],
                  "scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}
        self.assertEqual(vision_mode(config), "understand")
        self.assertEqual(vision_requests(config), (["box_code"], []))
        understood = parse_vision('{"summary":"读到箱码","fields":{"box_code":"A-1"}}', config)
        self.assertEqual(understood["mode"], "understand")
        self.assertEqual(understood["fields"], {"box_code": "A-1"})
        self.assertEqual(understood["scenes"], {})

        config = {"mode": "judge", "fields_out": ["box_code"],
                  "scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}
        self.assertEqual(vision_requests(config), ([], config["scenes"]))
        judged = parse_vision('{"summary":"看到吸烟","scenes":{"smoke":{"status":"hit","score":0.9,'
                              '"reason":"手靠近嘴"}}}', config)
        self.assertEqual(judged["mode"], "judge")
        self.assertEqual(judged["fields"], {})
        self.assertEqual(judged["scenes"]["smoke"]["status"], "hit")

        config = {"mode": "both", "fields_out": ["box_code"],
                  "scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}
        both = parse_vision('{"summary":"同时返回","fields":{"box_code":"A-1"},'
                            '"scenes":{"smoke":{"status":"miss","score":0,"reason":"无动作"}}}', config)
        self.assertEqual(both["fields"], {"box_code": "A-1"})
        self.assertEqual(both["scenes"]["smoke"]["status"], "miss")

    def test_legacy_vision_config_infers_mode_from_declared_parts(self):
        from app.workflows.providers import vision_mode

        self.assertEqual(vision_mode({"fields_out": ["box_code"]}), "understand")
        self.assertEqual(vision_mode({"scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}), "judge")
        self.assertEqual(vision_mode({"fields_out": ["box_code"],
                                      "scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}), "both")
        self.assertEqual(vision_mode({}), "both")

    def test_vlm_node_mode_compiles_and_rejects_unknown_mode(self):
        value = graph([("camera", "frame", {}),
                       ("vision", "vlm", {"model": 1, "prompt": "分析", "mode": "judge"}),
                       ("record", "record", {"kind": "vision", "title": "识别"})],
                      [("camera", "out", "vision"), ("vision", "out", "record")])
        compiled = compile_graph(value)
        self.assertEqual(compiled.nodes["vision"]["config"]["mode"], "judge")
        value["nodes"][1]["config"].pop("mode")
        self.assertEqual(compile_graph(value).nodes["vision"]["config"]["mode"], "auto")
        value["nodes"][1]["config"]["mode"] = "review"
        with self.assertRaises(GraphError):
            compile_graph(value)

    def test_vision_probe_and_analysis_follow_mode(self):
        from unittest.mock import patch
        from app.workflows.providers import analyze_vision, probe_vision

        image = b"not-a-real-image"
        understand = {"mode": "understand", "prompt": "读取箱码", "fields_out": ["box_code"]}
        with patch("app.workflows.providers.chat", return_value='{"summary":"箱码 A-1","fields":{"box_code":"A-1"}}'):
            result = analyze_vision(object(), understand, image, [])
        self.assertEqual(result["fields"], {"box_code": "A-1"})
        self.assertEqual(result["scenes"], {})
        with patch("app.workflows.providers.chat",
                   return_value='{"summary":"建议字段","fields":{"box_code":"A-1"}}'):
            probe = probe_vision(object(), understand, image, [])
        self.assertEqual(probe["fields"], {"box_code": "A-1"})
        self.assertEqual(probe["scenes"], {})

        judge = {"mode": "judge", "prompt": "判断吸烟",
                 "scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}
        with patch("app.workflows.providers.chat",
                   return_value='{"summary":"看到吸烟","scenes":{"smoke":{"status":"hit","score":0.8,'
                                '"reason":"可见"}}}'):
            result = analyze_vision(object(), judge, image, [])
        self.assertEqual(result["fields"], {})
        self.assertEqual(result["scenes"]["smoke"]["status"], "hit")
        with patch("app.workflows.providers.chat",
                   return_value='{"summary":"建议场景","scenes":{"smoke":{"prompt":"是否吸烟？",'
                                '"status":"unknown","score":0,"reason":"看不清"}}}'):
            probe = probe_vision(object(), judge, image, [])
        self.assertEqual(probe["fields"], {})
        self.assertEqual(probe["scenes"]["smoke"]["prompt"], "是否吸烟？")

    def test_debug_warnings_respect_vision_mode(self):
        from app.workflows.debug import _warnings

        compiled = compile_graph(graph(
            [("camera", "frame", {}),
             ("vision", "vlm", {"model": 1, "prompt": "分析", "mode": "understand",
                                "fields_out": ["box_code"]}),
             ("record", "record", {"kind": "vision", "title": "识别"})],
            [("camera", "out", "vision"), ("vision", "out", "record")]))
        messages = [item["message"] for item in _warnings(compiled, [], [])]
        self.assertFalse(any("场景" in message for message in messages))

        compiled = compile_graph(graph(
            [("camera", "frame", {}),
             ("vision", "vlm", {"model": 1, "prompt": "分析", "mode": "judge"}),
             ("record", "record", {"kind": "vision", "title": "识别"})],
            [("camera", "out", "vision"), ("vision", "out", "record")]))
        messages = [item["message"] for item in _warnings(compiled, [], [])]
        self.assertTrue(any("场景判定模式没有场景定义" in message for message in messages))
        self.assertFalse(any("提取字段" in message for message in messages))

    def test_object_json_extracts_fenced_and_prose_wrapped_objects(self):
        from app.workflows.providers import object_json

        expected = {"summary": "ok"}
        self.assertEqual(object_json('```json\n{"summary":"ok"}\n```'), expected)
        self.assertEqual(object_json('```JSON\n{"summary":"ok"}\n```'), expected)
        self.assertEqual(object_json('```\n{"summary":"ok"}\n```'), expected)
        self.assertEqual(object_json('模型输出如下：\n{"summary":"ok"}\n以上。'), expected)

    def test_object_json_keeps_braces_inside_strings(self):
        from app.workflows.providers import object_json

        value = {"summary": "花括号 { } 与转义 \" 引号"}
        self.assertEqual(object_json("前言 " + json.dumps(value, ensure_ascii=False) + " 后缀"), value)

    def test_object_json_accepts_fullwidth_quotes_and_chinese_colon(self):
        from app.workflows.providers import object_json

        self.assertEqual(object_json('{"summary"：“全角引号”}'), {"summary": "全角引号"})

    def test_object_json_rejects_duplicate_keys_and_oversized_payloads(self):
        from app.workflows.providers import ProviderError, object_json

        with self.assertRaises(ProviderError):
            object_json('{"summary":"a","summary":"b"}')
        with self.assertRaises(ProviderError):
            object_json('{"summary":"' + "a" * 20000 + '"}')

    def test_parse_vision_tolerates_schema_and_chinese_status(self):
        from app.workflows.providers import parse_vision

        config = {"mode": "judge", "scenes": [{"key": "smoke", "prompt": "是否吸烟？"}]}
        parsed = parse_vision('{"summary":null,"scenes":{"smoke":{"status":"是","score":"85%",'
                              '"reason":"可见"}}}', config)
        self.assertEqual(parsed["summary"], "")
        self.assertEqual(parsed["scenes"]["smoke"]["status"], "hit")
        self.assertEqual(parsed["scenes"]["smoke"]["score"], 0.85)
        self.assertEqual(parse_vision('{"summary":"ok","scenes":{"smoke":{"status":"否"}}}',
                                      config)["scenes"]["smoke"]["status"], "miss")
        self.assertEqual(parse_vision('{"summary":"ok","scenes":{"smoke":{"status":"不确定"}}}',
                                      config)["scenes"]["smoke"]["status"], "unknown")
        self.assertEqual(parse_vision('{"summary":"ok","scenes":{"smoke":{"score":85}}}',
                                      config)["scenes"]["smoke"]["score"], 0.85)
        self.assertEqual(parse_vision('{"summary":"ok","scenes":{"smoke":{"score":"0.85"}}}',
                                      config)["scenes"]["smoke"]["score"], 0.85)
        self.assertEqual(parse_vision('{"summary":"ok"}', {"mode": "judge"})["scenes"], {})

    def test_debug_warns_when_secondary_detection_has_no_crop(self):
        from app.workflows.debug import _warnings

        compiled = compile_graph(graph(
            [("camera", "frame", {}),
             ("person", "detect", {"model": 1, "labels": ["person"]}),
             ("smoke", "detect_async", {"model": 1, "labels": ["smoking"]}),
             ("record", "record", {"kind": "smoke", "title": "吸烟"})],
            [("camera", "out", "person"), ("person", "out", "smoke"), ("smoke", "out", "record")]))
        messages = [item["message"] for item in _warnings(compiled, [], [])]
        self.assertTrue(any("逐目标裁剪" in message for message in messages))

    def test_every_template_compiles_after_resource_defaults(self):
        for item in templates():
            with self.subTest(template=item["key"]):
                compile_graph(item["graph"], strict=False)

    def test_area_template_uses_v2_business_contract(self):
        template = next(item for item in templates() if item["key"] == "area")
        nodes = {node["type"]: node for node in template["graph"]["nodes"]}
        self.assertEqual(nodes["zone_rule"]["config"]["rule"], "intrusion")
        self.assertTrue(nodes["output"]["config"]["alarm"])
        self.assertTrue(nodes["output"]["config"]["notify"])
        compiled = compile_graph(template["graph"], strict=False)
        types = {item["type"] for item in compiled.nodes.values()}
        self.assertTrue({"intrusion", "vlm", "record", "alarm", "notify"} <= types)
        self.assertNotIn("zone_rule", types)
        self.assertNotIn("output", types)

    def test_confidence_review_template_separates_auto_alarm_from_review(self):
        template = next(item for item in templates() if item["key"] == "confidence_review")
        nodes = {node["type"]: node for node in template["graph"]["nodes"]}
        condition = nodes["condition"]
        self.assertEqual(condition["config"]["path"], "vision.scenes.smoking.score")
        self.assertEqual((condition["config"]["op"], condition["config"]["value"]), ("ge", 0.85))
        self.assertFalse(nodes["alarm"]["config"]["require_review"])
        self.assertEqual(nodes["record"]["config"]["status"], "pending")
        targets = {(edge["source"], edge["output"]): edge["target"] for edge in template["graph"]["edges"]}
        self.assertEqual(targets[(condition["id"], "yes")], nodes["alarm"]["id"])
        self.assertEqual(targets[(condition["id"], "no")], nodes["merge"]["id"])
        self.assertEqual(targets[(nodes["scene"]["id"], "unknown")], nodes["merge"]["id"])

    def test_every_output_port_has_human_readable_help(self):
        from app.workflows.graph import NODES

        for name, spec in NODES.items():
            with self.subTest(node=name):
                self.assertEqual(set(spec.get("output_help", {})), set(spec["outputs"]))
                for port, help_text in spec.get("output_help", {}).items():
                    self.assertTrue(help_text["label"], port)
                    self.assertTrue(help_text["detail"], port)

    def test_node_fields_are_human_readable(self):
        """字段标签必须是中文人话，高级参数必须有说明，方便快速搭建流程。"""
        from app.workflows.graph import NODES

        for name, spec in NODES.items():
            with self.subTest(node=name):
                labels = []
                for key, field in spec["fields"].items():
                    self.assertTrue(field.get("label"), f"{name}.{key} 缺少字段标签")
                    self.assertNotEqual(field["label"], key, f"{name}.{key} 直接显示了英文标识")
                    self.assertNotRegex(field["label"], r"[A-Za-z_]{4,}",
                                        f"{name}.{key} 的标签混入了英文标识")
                    if field.get("advanced"):
                        self.assertTrue(field.get("help"), f"{name}.{key} 是高级参数但没有说明")
                        self.assertFalse(field.get("required"), f"{name}.{key} 是必填项，不能折叠进高级参数")
                    labels.append(field["label"])
                self.assertEqual(len(labels), len(set(labels)), f"{name} 存在重复字段标签")

    def test_node_contracts_expose_targets_and_input_help(self):
        from app.workflows.graph import INPUT_HELP, NODES

        detect = NODES["detect"]
        self.assertEqual(detect["input_help"], INPUT_HELP)
        self.assertEqual(set(detect["allowed_targets_by_port"]), set(detect["outputs"]))
        self.assertTrue({"filter", "track", "crop"} <= set(detect["allowed_targets_by_port"]["out"]))
        self.assertEqual(set(detect["allowed_targets"]),
                         set(detect["allowed_targets_by_port"]["out"])
                         | set(detect["allowed_targets_by_port"]["error"]))
        self.assertEqual(NODES["area"]["input_help"], {"presence": "区域在场"})
        self.assertEqual(NODES["frame"]["input_help"], {})
        self.assertEqual(set(NODES["interval"]["allowed_targets_by_port"]["out"]),
                         {name for name, spec in NODES.items() if spec["input_types"]})

    def test_every_declared_node_has_a_runtime_handler(self):
        """Every node the editor can place must be executable by the runtime.

        A node contract is only trustworthy when the engine implements the
        matching branch; otherwise the graph publishes cleanly and fails later
        with ``No runtime for ...``.
        """
        import ast
        import inspect
        import textwrap

        from app.workflows.adapter import Adapter
        from app.workflows.engine import Evaluator
        from app.workflows.graph import COMPILE_ONLY_NODES, NODES

        handled = set()
        for function in (Evaluator._run, Evaluator._run_node, Adapter.execute, Adapter._dry_run):
            tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
            for item in ast.walk(tree):
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    handled.add(item.value)
        handled |= {name for name in NODES if callable(getattr(Adapter, name, None))}
        self.assertEqual(sorted(set(NODES) - handled - COMPILE_ONLY_NODES), [])

    def test_every_preset_template_compiles(self):
        # Presets are resource-agnostic drafts (model/connector ids are filled
        # in later), so compilation goes through the non-strict save path.
        for item in templates():
            with self.subTest(template=item["key"]):
                compiled = compile_graph(item["graph"], strict=False)
                self.assertEqual(compiled.graph["schema"], 1)
                self.assertGreaterEqual(len(compiled.order), len(item["graph"]["nodes"]))
                self.assertEqual(len(compiled.order), len(compiled.nodes))

    def test_business_templates_pass_strict_compilation(self):
        from app.workflows.service import publish_problems

        for key in ("area_interpret", "people_entries", "area_vlm_judge", "vehicle_count"):
            with self.subTest(template=key):
                value = json.loads(json.dumps(next(item for item in templates() if item["key"] == key)["graph"]))
                for node in value["nodes"]:
                    if node["type"] in {"detect", "detect_async"}:
                        node["config"]["model"] = 2
                    elif node["type"] == "vlm":
                        node["config"]["model"] = 1
                compiled = compile_graph(value, strict=True)
                self.assertEqual(publish_problems(compiled.graph), [])

    def test_type_mismatch_names_source_target_port_and_suggestion(self):
        value = graph([("camera", "frame", {}),
                       ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("area", "area", {"scope": "region"})],
                      [("camera", "out", "detector"), ("detector", "out", "area")])
        with self.assertRaises(GraphError) as caught:
            compile_graph(value)
        message = str(caught.exception)
        self.assertEqual(caught.exception.node, "area")
        for fragment in ("detector", "目标检测", "out", "objects", "目标框",
                         "area", "区域入侵", "presence", "区域在场", "可改接"):
            self.assertIn(fragment, message)

    def test_contract_errors_are_actionable(self):
        cases = [
            ("notify_non_alarm", graph(
                [("camera", "frame", {}),
                 ("detector", "detect", {"model": 1, "labels": ["person"]}),
                 ("notify", "notify", {})],
                [("camera", "out", "detector"), ("detector", "out", "notify")]),
             ("发送通知", "alarm")),
            ("review_non_event", graph(
                [("camera", "frame", {}),
                 ("vision", "vlm", {"model": 1, "prompt": "分析"}),
                 ("review", "review", {})],
                [("camera", "out", "vision"), ("vision", "out", "review")]),
             ("提交人工复核", "event", "alarm")),
            ("scene_non_data", graph(
                [("camera", "frame", {}),
                 ("detector", "detect", {"model": 1, "labels": ["person"]}),
                 ("scene", "scene", {"key": "issue"})],
                [("camera", "out", "detector"), ("detector", "out", "scene")]),
             ("场景分流", "data")),
            ("merge_single_input", graph(
                [("camera", "frame", {}),
                 ("detector", "detect", {"model": 1, "labels": ["person"]}),
                 ("join", "merge", {})],
                [("camera", "out", "detector"), ("detector", "out", "join")]),
             ("分支汇合", "至少需要两个输入")),
            ("continuous_after_motion", graph(
                [("timer", "interval", {}), ("motion", "motion", {}), ("observer", "observe", {})],
                [("timer", "out", "motion"), ("motion", "changed", "observer")]),
             ("连续视频输入", "不能有输入")),
            ("single_input_multiple_edges", graph(
                [("camera", "frame", {}),
                 ("first", "detect", {"model": 1, "labels": ["person"]}),
                 ("second", "detect", {"model": 1, "labels": ["person"]}),
                 ("filtered", "filter", {}), ("record", "record", {"kind": "x", "title": "x"})],
                [("camera", "out", "first"), ("camera", "out", "second"),
                 ("first", "out", "filtered"), ("second", "out", "filtered"),
                 ("filtered", "out", "record")]),
             ("只能连接一个输入", "分支汇合")),
            ("cycle", graph(
                [("camera", "frame", {}), ("first", "cooldown", {}), ("second", "cooldown", {})],
                [("first", "out", "second"), ("second", "out", "first")]),
             ("循环",)),
            ("deferred_before_ordered", graph(
                [("camera", "frame", {}),
                 ("detector", "detect", {"model": 1, "labels": ["person"]}),
                 ("async", "detect_async", {"model": 1, "labels": ["person"]}),
                 ("tracker", "track", {}), ("record", "record", {"kind": "x", "title": "x"})],
                [("camera", "out", "detector"), ("detector", "out", "async"),
                 ("async", "out", "tracker"), ("tracker", "out", "record")]),
             ("有序采样",)),
            ("conditional_before_continuous", graph(
                [("camera", "frame", {}),
                 ("detector", "detect", {"model": 1, "labels": ["person"]}),
                 ("gate", "object_gate", {}), ("tracker", "track", {}),
                 ("record", "record", {"kind": "x", "title": "x"})],
                [("camera", "out", "detector"), ("detector", "out", "gate"),
                 ("gate", "yes", "tracker"), ("tracker", "out", "record")]),
             ("连续观测", "抽样或条件过滤")),
            ("detect_missing_model", graph(
                [("camera", "frame", {}), ("detector", "detect", {"labels": ["person"]}),
                 ("record", "record", {"kind": "x", "title": "x"})],
                [("camera", "out", "detector"), ("detector", "out", "record")]),
             ("目标检测", "未选择检测模型")),
            ("missing_terminal", graph(
                [("camera", "frame", {}), ("motion", "motion", {})],
                [("camera", "out", "motion")]),
             ("记录、计数、告警或采样",)),
        ]
        for label, value, fragments in cases:
            with self.subTest(case=label):
                with self.assertRaises(GraphError) as caught:
                    compile_graph(value)
                message = str(caught.exception)
                for fragment in fragments:
                    self.assertIn(fragment, message)

    def test_compiler_rejects_unknown_graph_properties_and_multiple_single_inputs(self):
        value = graph([("camera", "frame", {}), ("one", "filter", {}), ("two", "filter", {}),
                       ("out", "object_gate", {})],
                      [("camera", "out", "one"), ("camera", "out", "two"),
                       ("one", "out", "out"), ("two", "out", "out")])
        with self.assertRaises(GraphError):
            compile_graph(value)
        value["unexpected"] = True
        with self.assertRaises(GraphError):
            compile_graph(value, strict=False)

    def test_ports_route_only_the_selected_branch_and_propagate_empty(self):
        value = graph([("camera", "frame", {}), ("motion", "motion", {}),
                       ("changed", "interval", {"seconds": 1}),
                       ("changed_event", "record", {"kind": "change", "title": "change"}),
                       ("still", "interval", {"seconds": 1}),
                       ("still_event", "record", {"kind": "still", "title": "still"})],
                      [("camera", "out", "motion"), ("motion", "changed", "changed"),
                       ("changed", "out", "changed_event"), ("motion", "still", "still"),
                       ("still", "out", "still_event")])
        evaluator = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        pixels = np.zeros((32, 32, 3), dtype=np.uint8)
        first = evaluator.fast(Frame("1", 1, 32, 32, pixels))
        carried = {(item["source"], item["port"]): item["packets"] for item in first.carry}
        self.assertEqual(set(carried), {("changed", "out"), ("still", "out")})
        self.assertEqual(len(carried[("changed", "out")]), 1)
        self.assertEqual(carried[("still", "out")], [])
        second = evaluator.fast(Frame("2", 2, 32, 32, pixels))
        carried = {(item["source"], item["port"]): item["packets"] for item in second.carry}
        self.assertEqual(carried[("changed", "out")], [])
        self.assertEqual(len(carried[("still", "out")]), 1)

    def test_empty_node_result_marks_output_ports_for_downstream_joins(self):
        value = graph([("camera", "frame", {}), ("gate", "cooldown", {"seconds": 10}),
                       ("event", "record", {"kind": "gated", "title": "gated"})],
                      [("camera", "out", "gate"), ("gate", "out", "event")])
        evaluator = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        pixels = np.zeros((32, 32, 3), dtype=np.uint8)
        frame = Frame("1", 1, 32, 32, pixels)
        evaluator.state[("gate", "")] = 0
        result = evaluator.fast(frame)
        outputs = {(item["source"], item["port"]): item["packets"] for item in result.carry}
        self.assertEqual(outputs[("gate", "out")], [])

    def test_one_zone_slot_can_hold_several_polygons(self):
        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("tracker", "track", {}),
                       ("region", "presence", {"region": "zone"}), ("event", "area", {"scope": "region"}),
                       ("record", "record", {"kind": "zone", "title": "zone"})],
                      [("camera", "out", "detector"), ("detector", "out", "tracker"),
                       ("tracker", "out", "region"), ("region", "out", "event"), ("event", "out", "record")])
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 100, "input_height": 100,
                        "device": "cpu", "artifact_digest": "digest-1"}}

        def infer(_spec, _pixels):
            return {"status": "ok", "detections": [
                {"box": [5, 45, 15, 55], "label": "person", "score": 0.9, "track_id": 1},
                {"box": [75, 45, 85, 55], "label": "person", "score": 0.9, "track_id": 2}]}

        geometry = {"zone": [[[0, 0], [0.5, 0], [0.5, 1], [0, 1]],
                             [[0.5, 0], [1, 0], [1, 1], [0.5, 1]]]}
        evaluator = Evaluator(value, geometry, models, infer, fps=1)
        result = evaluator.fast(Frame("1", 1, 100, 100, np.zeros((100, 100, 3), dtype=np.uint8)))
        facts = [packet.data["fact"] for packet in result.outputs[("event", "out")]]
        self.assertEqual(sorted(fact["area_index"] for fact in facts), [0, 1])

    def test_overlapping_regions_can_each_report_the_same_target(self):
        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("tracker", "track", {}),
                       ("region", "presence", {"region": "zone"}), ("event", "area", {"scope": "region"}),
                       ("record", "record", {"kind": "zone", "title": "zone"})],
                      [("camera", "out", "detector"), ("detector", "out", "tracker"),
                       ("tracker", "out", "region"), ("region", "out", "event"), ("event", "out", "record")])
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 100, "input_height": 100,
                        "device": "cpu", "artifact_digest": "digest-1"}}

        def infer(_spec, _pixels):
            return {"status": "ok", "detections": [
                {"box": [35, 45, 45, 55], "label": "person", "score": 0.9, "track_id": 1}]}

        geometry = {"zone": [[[0, 0], [0.5, 0], [0.5, 1], [0, 1]],
                             [[0.25, 0], [0.75, 0], [0.75, 1], [0.25, 1]]]}
        evaluator = Evaluator(value, geometry, models, infer, fps=1)
        result = evaluator.fast(Frame("1", 1, 100, 100, np.zeros((100, 100, 3), dtype=np.uint8)))
        facts = [packet.data["fact"] for packet in result.outputs[("event", "out")]]
        self.assertEqual(sorted(fact["area_index"] for fact in facts), [0, 1])

    def test_zone_node_is_skipped_when_its_slot_was_never_drawn(self):
        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("tracker", "track", {}),
                       ("region", "presence", {"region": "zone"}), ("event", "area", {"scope": "region"}),
                       ("record", "record", {"kind": "zone", "title": "zone"})],
                      [("camera", "out", "detector"), ("detector", "out", "tracker"),
                       ("tracker", "out", "region"), ("region", "out", "event"), ("event", "out", "record")])
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 100, "input_height": 100,
                        "device": "cpu", "artifact_digest": "digest-1"}}
        evaluator = Evaluator(value, {}, models,
                              lambda *_: {"status": "ok", "detections": []}, fps=1)
        result = evaluator.fast(Frame("1", 1, 100, 100, np.zeros((100, 100, 3), dtype=np.uint8)))
        self.assertEqual(evaluator.missing_slots, ["zone"])
        self.assertEqual(result.outputs.get(("event", "out"), []), [])

    def test_one_line_slot_can_hold_several_warning_lines(self):
        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("tracker", "track", {}), ("cross", "line", {"line": "gate"}),
                       ("record", "record", {"kind": "cross", "title": "cross"})],
                      [("camera", "out", "detector"), ("detector", "out", "tracker"),
                       ("tracker", "out", "cross"), ("cross", "out", "record")])
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 100, "input_height": 100,
                        "device": "cpu", "artifact_digest": "digest-1"}}
        boxes = iter([[40, 25, 60, 45], [45, 25, 65, 45]])
        evaluator = Evaluator(value, {"gate": [[[0.52, 0], [0.52, 1]], [[0, 0.95], [1, 0.95]]]}, models,
                              lambda *_: {"status": "ok", "detections": [
                                  {"box": next(boxes), "label": "person", "score": 0.9, "track_id": 1}]}, fps=1)
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)
        evaluator.fast(Frame("1", 1, 100, 100, pixels))
        result = evaluator.fast(Frame("2", 2, 100, 100, pixels))
        facts = [packet.data["fact"] for packet in result.outputs[("cross", "out")]]
        self.assertEqual([(fact["line_index"], fact["direction"]) for fact in facts], [(0, "forward")])

    def test_binding_overrides_replace_node_defaults_at_runtime(self):
        value = graph([("camera", "frame", {}), ("gate", "interval", {"seconds": 60}),
                       ("record", "record", {"kind": "tick", "title": "tick"})],
                      [("camera", "out", "gate"), ("gate", "out", "record")])
        evaluator = Evaluator(value, {}, {}, lambda *_: {}, fps=1, overrides={"seconds": 0.5})
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)
        self.assertEqual(len(evaluator.fast(Frame("1", 1, 16, 16, pixels)).outputs[("gate", "out")]), 1)
        self.assertEqual(len(evaluator.fast(Frame("2", 2, 16, 16, pixels)).outputs[("gate", "out")]), 1)
        default = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        self.assertEqual(len(default.fast(Frame("1", 1, 16, 16, pixels)).outputs[("gate", "out")]), 1)
        self.assertEqual(default.fast(Frame("2", 2, 16, 16, pixels)).outputs.get(("gate", "out"), []), [])

    def test_daily_timer_fires_once_at_each_scheduled_time(self):
        from datetime import datetime

        value = graph([("camera", "frame", {}), ("timer", "interval", {"mode": "daily", "at": "08:00"}),
                       ("record", "record", {"kind": "patrol", "title": "巡检"})],
                      [("camera", "out", "timer"), ("timer", "out", "record")])
        evaluator = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)

        def fired(*parts):
            moment = datetime(*parts).timestamp()
            result = evaluator.fast(Frame(str(moment), moment, 16, 16, pixels))
            return len(result.outputs.get(("timer", "out"), []))

        self.assertEqual(fired(2026, 11, 27, 7, 59, 59), 0)
        self.assertEqual(fired(2026, 11, 27, 8, 0, 5), 1)
        self.assertEqual(fired(2026, 11, 27, 8, 0, 40), 0)
        self.assertEqual(fired(2026, 11, 27, 12, 0, 0), 0)
        self.assertEqual(fired(2026, 11, 28, 8, 0, 3), 1)

    def test_daily_timer_fires_once_for_many_frames_in_same_window(self):
        from datetime import datetime

        value = graph([("camera", "frame", {}), ("timer", "interval", {"mode": "daily", "at": "08:00"}),
                       ("record", "record", {"kind": "patrol", "title": "巡检"})],
                      [("camera", "out", "timer"), ("timer", "out", "record")])
        evaluator = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)
        base = datetime(2026, 11, 27, 8, 0, 1).timestamp()
        fired = [len(evaluator.fast(Frame(f"frame-{index}", base + index, 16, 16, pixels))
                     .outputs.get(("timer", "out"), [])) for index in range(10)]
        self.assertEqual(sum(fired), 1)
        self.assertEqual(fired[0], 1)

    def test_debug_force_timers_ignores_schedule_without_touching_runtime_state(self):
        from datetime import datetime

        value = graph([("camera", "frame", {}), ("timer", "interval", {"mode": "daily", "at": "08:00"}),
                       ("record", "record", {"kind": "patrol", "title": "巡检"})],
                      [("camera", "out", "timer"), ("timer", "out", "record")])
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)
        debugger = Evaluator(value, {}, {}, lambda *_: {}, fps=1, force_timers=True)
        moment = datetime(2026, 11, 27, 12, 0, 0).timestamp()
        self.assertEqual(len(debugger.fast(Frame("debug-1", moment, 16, 16, pixels))
                             .outputs.get(("timer", "out"), [])), 1)
        self.assertEqual(len(debugger.fast(Frame("debug-2", moment + 1, 16, 16, pixels))
                             .outputs.get(("timer", "out"), [])), 1)
        runtime = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        self.assertEqual(runtime.fast(Frame("runtime", moment, 16, 16, pixels))
                         .outputs.get(("timer", "out"), []), [])

    def test_daily_timer_does_not_consume_a_missed_occurrence(self):
        from datetime import datetime

        value = graph([("camera", "frame", {}), ("timer", "interval", {"mode": "daily", "at": "08:00"}),
                       ("record", "record", {"kind": "patrol", "title": "巡检"})],
                      [("camera", "out", "timer"), ("timer", "out", "record")])
        evaluator = Evaluator(value, {}, {}, lambda *_: {}, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)

        def fired(*parts):
            moment = datetime(*parts).timestamp()
            result = evaluator.fast(Frame(str(moment), moment, 16, 16, pixels))
            return len(result.outputs.get(("timer", "out"), []))

        self.assertEqual(fired(2026, 11, 27, 8, 20, 0), 0)
        self.assertEqual(fired(2026, 11, 27, 12, 0, 0), 0)
        self.assertEqual(fired(2026, 11, 28, 8, 0, 3), 1)

    def test_clock_field_normalizes_and_rejects_bad_times(self):
        value = graph([("camera", "frame", {}), ("timer", "interval", {"mode": "daily", "at": "8:05, 08:00"}),
                       ("record", "record", {"kind": "patrol", "title": "巡检"})],
                      [("camera", "out", "timer"), ("timer", "out", "record")])
        self.assertEqual(compile_graph(value).nodes["timer"]["config"]["at"], "08:00,08:05")
        for bad in ("25:00", "08:60", "8点"):
            value["nodes"][1]["config"]["at"] = bad
            with self.assertRaises(GraphError):
                compile_graph(value)

    def test_template_nodes_leave_room_for_port_legends(self):
        from app.workflows.presets import templates

        for template in templates():
            nodes = template["graph"]["nodes"]
            for index, left in enumerate(nodes):
                for right in nodes[index + 1:]:
                    separated = abs(left["x"] - right["x"]) >= 240 or abs(left["y"] - right["y"]) >= 190
                    self.assertTrue(separated,
                                    f"模板 {template['key']} 的节点 {left['id']} 与 {right['id']} 间距不足，端口图例会重叠")

    def test_one_flow_can_combine_event_and_timer_triggers(self):
        from app.workflows.presets import templates

        template = next(item for item in templates() if item["key"] == "event_timer")
        value = json.loads(json.dumps(template["graph"]))
        for node in value["nodes"]:
            if node["type"] in {"detect", "vlm"}:
                node["config"]["model"] = 1
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 16, "input_height": 16,
                        "device": "cpu", "artifact_digest": "digest-1"}}
        calls, present = [], [True]

        def infer(_spec, _pixels):
            return {"status": "ok", "detections":
                    [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}] if present[0] else []}

        class Adapter:
            def execute(self, ident, name, config, packet, frame):
                calls.append((round(frame.timestamp), ident))
                if name == "vlm":
                    key = (config.get("scenes") or [{"key": "x"}])[0]["key"]
                    return {"out": [packet.alter("vision", vision={"scenes": {key: {"status": "hit", "score": 0.9}}})]}
                return {"out": [packet]}

        evaluator = Evaluator(value, {}, models, infer, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)

        def run(second):
            frame = Frame(str(second), second, 16, 16, pixels)
            carried = {(item["source"], item["port"]): item["packets"] for item in evaluator.fast(frame).carry}
            for group in evaluator.compiled.groups:
                edges = [(source, port) for source, port, _ in group["entries"]
                         if source not in evaluator.compiled.deferred]
                if not any(edge in carried for edge in edges):
                    continue
                inputs = [dict(source=source, port=port, packets=carried.get((source, port), []))
                          for source, port in edges]
                if not any(item["packets"] for item in inputs):
                    continue
                evaluator.slow(frame, inputs, Adapter(), members=set(group["nodes"]))

        def vision_calls(second):
            return sorted(ident for stamp, ident in calls if stamp == second and ident.endswith("vision"))

        run(0)
        self.assertEqual(vision_calls(0), ["event_vision", "patrol_vision"])
        run(30)
        self.assertEqual(vision_calls(30), [])
        run(600)
        self.assertEqual(vision_calls(600), ["patrol_vision"])
        present[0] = False
        run(610)
        present[0] = True
        run(620)
        self.assertEqual(vision_calls(620), ["event_vision"])

    def test_timer_can_be_a_standalone_trigger_root_for_vlm(self):
        value = graph([("timer", "interval", {"seconds": 60}),
                       ("vision", "vlm", {"model": 1, "mode": "judge", "prompt": "巡检画面",
                                          "scenes": [{"key": "issue", "prompt": "是否有异常？"}]}),
                       ("record", "record", {"kind": "patrol", "title": "巡检记录"})],
                      [("timer", "out", "vision"), ("vision", "out", "record")])
        compiled = compile_graph(value)
        self.assertEqual(compiled.order, ["timer", "vision", "record"])
        self.assertNotIn(("frame", "out", "timer"), compiled.graph["edges"])

        calls = []

        class Adapter:
            def execute(self, _ident, name, _config, packet, _frame):
                calls.append(name)
                if name == "vlm":
                    return {"out": [packet.alter("vision", vision={
                        "scenes": {"issue": {"status": "miss", "score": 0.9}}})]}
                return {"out": [packet]}

        evaluator = Evaluator(value, {}, {"1": {"id": 1}}, lambda *_: {}, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)

        def run(second):
            frame = Frame(f"timer-{second}", second, 16, 16, pixels)
            carried = {(item["source"], item["port"]): item["packets"]
                       for item in evaluator.fast(frame).carry}
            return carried

        def deliver(frame, carried):
            if ("timer", "out") not in carried:
                return
            evaluator.slow(frame, [{"source": source, "port": port, "packets": packets}
                                   for (source, port), packets in carried.items()],
                           Adapter(), members={"vision", "record"})

        frame = Frame("timer-0", 0, 16, 16, pixels)
        deliver(frame, run(0))
        self.assertEqual(calls, ["vlm", "record"])
        calls.clear()
        frame = Frame("timer-30", 30, 16, 16, pixels)
        deliver(frame, run(30))
        self.assertEqual(calls, [])
        frame = Frame("timer-60", 60, 16, 16, pixels)
        deliver(frame, run(60))
        self.assertEqual(calls, ["vlm", "record"])

    def test_event_trigger_and_timer_can_join_into_one_vlm(self):
        value = graph([("camera", "frame", {}),
                       ("person", "detect", {"model": 1, "labels": ["person"]}),
                       ("present", "object_gate", {}),
                       ("timer", "interval", {"seconds": 60}),
                       ("join", "merge", {"mode": "any"}),
                       ("vision", "vlm", {"model": 1, "mode": "judge", "prompt": "双触发",
                                          "scenes": [{"key": "issue", "prompt": "是否有异常？"}]}),
                       ("record", "record", {"kind": "patrol", "title": "双触发记录"})],
                      [("camera", "out", "person"), ("person", "out", "present"),
                       ("present", "yes", "join"), ("timer", "out", "join"),
                       ("join", "out", "vision"), ("vision", "out", "record")])
        compiled = compile_graph(value)
        self.assertEqual(compiled.inputs["join"], [("present", "yes"), ("timer", "out")])
        self.assertIn("vision", compiled.deferred)

        calls, detections = [], [True]

        def infer(_spec, _pixels):
            return {"status": "ok", "detections":
                    [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}] if detections[0] else []}

        class Adapter:
            def execute(self, _ident, name, _config, packet, _frame):
                calls.append(name)
                return {"out": [packet.alter("vision", vision={
                    "scenes": {"issue": {"status": "miss", "score": 0.9}}})]}

        evaluator = Evaluator(value, {}, {"1": {"id": 1}}, infer, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)
        branches = {}

        def run(second):
            frame = Frame(f"dual-{second}", second, 16, 16, pixels)
            carried = {(item["source"], item["port"]): item["packets"]
                       for item in evaluator.fast(frame).carry}
            merged = carried.get(("join", "out"), [])
            branches[second] = len(merged[0]["data"].get("branches") or {}) if merged else 0
            for group in evaluator.compiled.groups:
                edges = [(source, port) for source, port, _ in group["entries"]
                         if source not in evaluator.compiled.deferred]
                if not any(edge in carried for edge in edges):
                    continue
                inputs = [dict(source=source, port=port, packets=carried.get((source, port), []))
                          for source, port in edges]
                if not any(item["packets"] for item in inputs):
                    continue
                evaluator.slow(frame, inputs, Adapter())

        run(0)
        self.assertEqual(calls, ["vlm", "record"])
        self.assertEqual(branches[0], 2)
        calls.clear()
        run(30)
        self.assertEqual(calls, ["vlm", "record"])
        self.assertEqual(branches[30], 1)
        calls.clear()
        detections[0] = False
        run(45)
        self.assertEqual(calls, [])
        self.assertEqual(branches[45], 0)
        detections[0] = True
        run(60)
        self.assertEqual(calls, ["vlm", "record"])
        self.assertEqual(branches[60], 2)
        calls.clear()
        detections[0] = False
        run(120)
        self.assertEqual(calls, ["vlm", "record"])
        self.assertEqual(branches[120], 1)

    def test_dual_trigger_template_compiles_and_joins_two_roots(self):
        template = next(item for item in templates() if item["key"] == "dual_trigger")
        value = json.loads(json.dumps(template["graph"]))
        for node in value["nodes"]:
            if node["type"] in {"detect", "vlm"}:
                node["config"]["model"] = 1
        compiled = compile_graph(value)
        self.assertEqual(compiled.inputs["join"], [("present", "out"), ("timer", "out")])
        roots = [ident for ident, node in compiled.nodes.items()
                 if node["type"] in {"frame", "interval"} and not compiled.inputs.get(ident)]
        self.assertEqual(sorted(roots), ["camera", "timer"])

    def test_appearance_trigger_fires_once_and_rearms_after_absence(self):
        value = graph([("camera", "frame", {}),
                       ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("trigger", "appear", {"grace": 5}),
                       ("record", "record", {"kind": "person", "title": "person"})],
                      [("camera", "out", "detector"), ("detector", "out", "trigger"),
                       ("trigger", "out", "record")])
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 16, "input_height": 16,
                        "device": "cpu", "artifact_digest": "digest-1"}}
        present = [True]

        def infer(_spec, _pixels):
            return {"status": "ok", "detections": ([{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}]
                                                    if present[0] else [])}

        evaluator = Evaluator(value, {}, models, infer, fps=1)
        pixels = np.zeros((16, 16, 3), dtype=np.uint8)

        def fired(second):
            frame = Frame(str(second), second, 16, 16, pixels)
            return len(evaluator.fast(frame).outputs.get(("trigger", "out"), []))

        self.assertEqual(fired(0), 1)
        self.assertEqual(fired(1), 0)
        present[0] = False
        self.assertEqual(fired(3), 0)
        self.assertEqual(fired(4), 0)
        present[0] = True
        self.assertEqual(fired(5), 0)
        present[0] = False
        self.assertEqual(fired(10), 0)
        present[0] = True
        self.assertEqual(fired(11), 1)

    def test_async_yolo_runs_from_retained_frame_and_shares_inference(self):
        value = graph([("camera", "frame", {}), ("first", "detect", {"model": 1, "labels": ["person"]}),
                       ("second", "detect_async", {"model": 2, "labels": ["person"]}),
                       ("third", "detect_async", {"model": 2, "labels": ["person"]}),
                       ("event", "record", {"kind": "detected", "title": "detected"})],
                      [("camera", "out", "first"), ("first", "out", "second"),
                       ("first", "out", "third"), ("second", "out", "event")])
        models = {str(key): {"id": key, "model_file": f"model-{key}", "input_width": 32,
                             "input_height": 32, "device": "cpu", "artifact_digest": f"digest-{key}"}
                  for key in (1, 2)}
        calls = []

        def infer(spec, pixels):
            calls.append(spec["id"])
            return {"status": "ok", "detections": [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}]}

        class Adapter:
            def execute(self, _ident, _name, _config, packet, _frame):
                return {"out": [packet.alter("event", event={"kind": "detected"})]}

        evaluator = Evaluator(value, {}, models, infer, fps=1)
        self.assertTrue(any(group["needs_image"] for group in evaluator.compiled.groups))
        pixels = np.zeros((32, 32, 3), dtype=np.uint8)
        frame = Frame("cascade", 1, 32, 32, pixels)
        fast = evaluator.fast(frame)
        slow = evaluator.slow(frame, fast.carry, Adapter(), members={"second", "third", "event"})
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(slow.outputs[("second", "out")]), 1)
        self.assertEqual(len(slow.outputs[("third", "out")]), 1)

    def test_detect_without_labels_is_blocked_instead_of_watching_every_class(self):
        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1}),
                       ("event", "record", {"kind": "detected", "title": "detected"})],
                      [("camera", "out", "detector"), ("detector", "out", "event")])
        models = {"1": {"id": 1, "model_file": "model-1", "input_width": 32,
                        "input_height": 32, "device": "cpu", "artifact_digest": "digest-1"}}
        calls = []

        def infer(spec, pixels):
            calls.append(spec["id"])
            return {"status": "ok", "detections": [{"box": [1, 1, 8, 8], "label": "chair", "score": 0.9}]}

        evaluator = Evaluator(value, {}, models, infer, fps=1)
        result = evaluator.fast(Frame("guard", 1, 32, 32, np.zeros((32, 32, 3), dtype=np.uint8)))
        self.assertEqual(calls, [])
        self.assertIn("detector", result.failed)
        self.assertEqual(result.outputs.get(("detector", "out"), []), [])

    def test_detect_min_score_controls_the_real_decode_threshold(self):
        """节点里的 min_score 必须是最终召回阈值，不能被模型自带的 0.4 截断。"""
        value = graph([("camera", "frame", {}),
                       ("detector", "detect", {"model": 1, "labels": ["person"], "min_score": 0.25}),
                       ("sink", "record", {"kind": "person", "title": "person"})],
                      [("camera", "out", "detector"), ("detector", "out", "sink")])
        models = {"1": {"id": 1, "model_file": "model.onnx", "conf_threshold": 0.4,
                        "input_width": 32, "input_height": 32, "device": "cpu"}}
        seen = []

        def infer(spec, _pixels):
            seen.append(spec["conf_threshold"])
            return {"status": "ok", "detections": [
                {"box": [1, 1, 8, 8], "label": "person", "score": 0.33},
                {"box": [10, 10, 20, 20], "label": "person", "score": 0.52},
            ]}

        evaluator = Evaluator(value, {}, models, infer, fps=1)
        result = evaluator.fast(Frame("threshold", 1, 32, 32, np.zeros((32, 32, 3), dtype=np.uint8)))
        self.assertEqual(seen, [0.05])
        objects = result.outputs[("detector", "out")][0].data["objects"]
        self.assertEqual([round(item["score"], 2) for item in objects], [0.33, 0.52])

    def test_runtime_state_store_round_trips_timers_but_skips_frames(self):
        from tempfile import TemporaryDirectory
        from app.workflows.state_store import RuntimeStateStore

        with TemporaryDirectory() as directory:
            store = RuntimeStateStore(directory, 7)
            state = {
                ("cooldown", "person-1"): 123.5,
                ("daily", ""): 456.0,
                ("appear", "gate-1"): {"armed": True, "last_seen": 12.5},
                ("presence", ("a", 2), 1, (("x", 0.5),)): {"areas": {0: {"last": 9.0}}},
                ("motion", "motion"): (np.zeros((2, 2), dtype=np.uint8), 1.0),
            }
            self.assertTrue(store.save({11: (3, "layout-a", state)}))
            restored = store.load(11, 3, "layout-a")
            self.assertEqual(restored[("cooldown", "person-1")], 123.5)
            self.assertEqual(restored[("appear", "gate-1")], {"armed": True, "last_seen": 12.5})
            self.assertEqual(restored[("presence", ("a", 2), 1, (("x", 0.5),))]["areas"][0]["last"], 9.0)
            self.assertNotIn(("motion", "motion"), restored)
            self.assertEqual(store.load(11, 4, "layout-a"), {})
            self.assertEqual(store.load(11, 3, "layout-b"), {})

    def test_camera_workflow_reuses_legacy_inference_by_model_signature(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("event", "record", {"kind": "person", "title": "person"})],
                      [("camera", "out", "detector"), ("detector", "out", "event")])
        # 工作流会把解码阈值归一化到 0.05；只有旧链路也用同一阈值时才允许复用，
        # 否则 0.05~0.4 之间的目标会在旧链路里被提前丢掉。
        spec = {"id": 1, "model_file": "model.onnx", "artifact_digest": "weights-v1", "conf_threshold": 0.05,
                "input_width": 32, "input_height": 32, "device": "cpu"}
        outcome = {"status": "ok", "detections": [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}]}
        class Infer:
            request = None
            remotes = {}

            def infer_many(self, specs, pixels):
                raise AssertionError("matching legacy inference should be reused")

        class Writer:
            def submit(self, *args):
                return True

            def close(self, timeout=None):
                return None

        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", Infer(),
                [dict(id=1, version=1, updated="now", geometry={}, fps=1, graph=value, models={"1": spec})])
            runtime.writers = {lane: Writer() for lane in runtime.writers}
            pixels = np.zeros((32, 32, 3), dtype=np.uint8)
            self.assertTrue(runtime.tick(pixels, 1, 1, [(spec, outcome)]))
            runtime.close()
        self.assertIsNotNone(inference_profile(spec))

    def test_camera_runtime_hands_off_a_standalone_timer_root(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph([("timer", "interval", {"seconds": 60}),
                       ("record", "record", {"kind": "patrol", "title": "巡检"})],
                      [("timer", "out", "record")])
        batches = []

        class Infer:
            request = None
            remotes = {}

            def infer_many(self, specs, pixels):
                return {}

        class Writer:
            def submit(self, batch, image, request, response):
                batches.append(batch)
                return True

            def close(self, timeout=None):
                return None

        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", Infer(),
                                      [dict(id=1, version=1, updated="now", geometry={}, fps=1,
                                            graph=value, models={})])
            runtime.writers = {lane: Writer() for lane in runtime.writers}
            pixels = np.zeros((32, 32, 3), dtype=np.uint8)
            self.assertTrue(runtime.tick(pixels, 1, 1))
            local = [batch for batch in batches if batch["lane"] == "local"]
            self.assertEqual(len(local), 1)
            root = local[0]["roots"][0]
            self.assertEqual(local[0]["carry_by_root"][root][0]["source"], "timer")
            batches.clear()
            self.assertTrue(runtime.tick(pixels, 30, 30))
            self.assertEqual([batch for batch in batches if batch["lane"] == "local"], [])
            runtime.close()

    def test_camera_runtime_runs_video_and_timer_branches_in_parallel(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph(
            [("camera", "frame", {}),
             ("person", "detect", {"model": 1, "labels": ["person"]}),
             ("event", "record", {"kind": "video_event", "title": "视频事件"}),
             ("timer", "interval", {"seconds": 10}),
             ("patrol", "record", {"kind": "patrol", "title": "定时巡检"})],
            [("camera", "out", "person"), ("person", "out", "event"),
             ("timer", "out", "patrol")])
        spec = {"id": 1, "model_file": "model.onnx", "artifact_digest": "weights-v1",
                "input_width": 32, "input_height": 32, "device": "cpu"}
        batches = []

        class Infer:
            request = None
            remotes = {}

            def infer_many(self, specs, pixels):
                return {inference_profile(item): {
                    "status": "ok",
                    "detections": [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}]}
                    for item in specs}

        class Writer:
            def submit(self, batch, image, request, response):
                batches.append(batch)
                return True

            def close(self, timeout=None):
                return None

        def sources(batch):
            root = batch["roots"][0]
            return {item["source"] for item in batch["carry_by_root"][root]}

        def runtime_batches():
            return [batch for batch in batches if batch.get("roots")]

        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", Infer(),
                                      [dict(id=1, version=1, updated="now", geometry={}, fps=1,
                                            graph=value, models={"1": spec})])
            runtime.writers = {lane: Writer() for lane in runtime.writers}
            pixels = np.zeros((32, 32, 3), dtype=np.uint8)
            self.assertTrue(runtime.tick(pixels, 0, 0))
            self.assertTrue(any("timer" in sources(batch) for batch in runtime_batches()))
            self.assertTrue(any("timer" not in sources(batch) for batch in runtime_batches()))
            batches.clear()
            self.assertTrue(runtime.tick(pixels, 5, 5))
            self.assertTrue(runtime_batches())
            self.assertFalse(any("timer" in sources(batch) for batch in runtime_batches()))
            batches.clear()
            self.assertTrue(runtime.tick(pixels, 10, 10))
            self.assertTrue(any("timer" in sources(batch) for batch in runtime_batches()))
            self.assertTrue(any("timer" not in sources(batch) for batch in runtime_batches()))
            runtime.close()

    def test_camera_runtime_shares_one_video_input_between_event_and_timer_branches(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph(
            [("camera", "frame", {}),
             ("person", "detect", {"model": 1, "labels": ["person"]}),
             ("event", "record", {"kind": "video_event", "title": "视频事件"}),
             ("timer", "interval", {"seconds": 10}),
             ("patrol", "record", {"kind": "patrol", "title": "定时巡检"})],
            [("camera", "out", "person"), ("person", "out", "event"),
             ("camera", "out", "timer"), ("timer", "out", "patrol")])
        spec = {"id": 1, "model_file": "model.onnx", "artifact_digest": "weights-v1",
                "input_width": 32, "input_height": 32, "device": "cpu"}
        batches = []

        class Infer:
            request = None
            remotes = {}

            def infer_many(self, specs, pixels):
                return {inference_profile(item): {
                    "status": "ok",
                    "detections": [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}]}
                    for item in specs}

        class Writer:
            def submit(self, batch, image, request, response):
                batches.append(batch)
                return True

            def close(self, timeout=None):
                return None

        def sources(batch):
            root = batch["roots"][0]
            return {item["source"] for item in batch["carry_by_root"][root]}

        def tick_sources(stamp):
            batches.clear()
            pixels = np.zeros((32, 32, 3), dtype=np.uint8)
            self.assertTrue(runtime.tick(pixels, stamp, stamp))
            return {source for batch in batches if batch.get("roots") for source in sources(batch)}

        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", Infer(),
                                      [dict(id=1, version=1, updated="now", geometry={}, fps=1,
                                            graph=value, models={"1": spec})])
            runtime.writers = {lane: Writer() for lane in runtime.writers}
            first = tick_sources(0)
            self.assertIn("person", first)
            self.assertIn("timer", first)
            middle = tick_sources(5)
            self.assertIn("person", middle)
            self.assertNotIn("timer", middle)
            third = tick_sources(10)
            self.assertIn("person", third)
            self.assertIn("timer", third)
            runtime.close()

    def test_one_camera_can_run_multiple_bindings_and_share_inference(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph([("camera", "frame", {}), ("detector", "detect", {"model": 1, "labels": ["person"]}),
                       ("event", "record", {"kind": "person", "title": "person"})],
                      [("camera", "out", "detector"), ("detector", "out", "event")])
        spec = {"id": 1, "model_file": "model.onnx", "artifact_digest": "weights-v1",
                "input_width": 32, "input_height": 32, "device": "cpu"}
        outcome = {"status": "ok", "detections": [{"box": [1, 1, 8, 8], "label": "person", "score": 0.9}]}

        class Infer:
            request = None
            remotes = {}

            def __init__(self):
                self.calls = []

            def infer_many(self, specs, pixels):
                self.calls.append(len(specs))
                return {inference_profile(specs[0]): outcome}

        class Writer:
            def __init__(self):
                self.submissions = []

            def submit(self, payload, image=None, *args):
                self.submissions.append(payload)
                return True

            def close(self, timeout=None):
                return None

            def status(self):
                return {"depth": 0, "capacity": 1}

        infer, writer = Infer(), Writer()
        rows = [dict(id=11, version=1, updated="a", geometry={}, fps=2, name="front desk",
                     workflow_name="office smoking", graph=value, models={"1": spec}),
                dict(id=12, version=2, updated="b", geometry={}, fps=1, name="back door",
                     workflow_name="office intrusion", graph=value, models={"1": spec})]
        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", infer, rows)
            runtime.writers = {lane: writer for lane in runtime.writers}
            self.assertTrue(runtime.tick(np.zeros((32, 32, 3), dtype=np.uint8), 1, 1))
            status = runtime.status()
            runtime.close()

        self.assertEqual(infer.calls, [1])
        self.assertEqual(set(status["bindings"]), {11, 12})
        self.assertEqual(status["bindings"][11]["name"], "front desk")
        self.assertEqual(status["bindings"][12]["workflow"], "office intrusion")
        jobs = [item for item in writer.submissions if item.get("lane") != "coverage"]
        self.assertEqual(len(jobs), 2)

    def test_deferred_group_ids_are_stable_and_bounded(self):
        value = graph([("camera", "frame", {}), ("motion", "motion", {}),
                       ("event", "record", {"kind": "x", "title": "x"})],
                      [("camera", "out", "motion"), ("motion", "changed", "event")])
        compiled = compile_graph(value)
        self.assertTrue(compiled.groups[0]["id"].startswith("g_"))
        self.assertLessEqual(len(compiled.groups[0]["id"]), 26)


class WorkflowV2NodeContractTests(TestCase):
    DETECT = {"model": 1, "labels": ["person"]}

    def test_palette_exposes_only_the_nine_business_nodes(self):
        from app.workflows.graph import NODES, PALETTE_NODES

        expected = {"motion", "detect", "zone_rule", "vlm", "condition",
                    "lookup", "knowledge", "count", "output"}
        self.assertEqual(set(PALETTE_NODES), expected)
        self.assertEqual({name for name, spec in NODES.items() if spec["palette"]}, expected)
        for old in ("intrusion", "zone_density", "zone_dwell", "zone_absence", "line_crossing",
                    "detect_async", "object_gate", "appear", "track", "crop", "presence",
                    "area", "line", "direction", "dwell", "density", "absence", "frame",
                    "observe", "interval", "merge", "scene", "record", "review", "alarm",
                    "notify", "sample", "filter", "cooldown", "count_gate"):
            with self.subTest(node=old):
                self.assertFalse(NODES[old]["palette"])

    def test_detect_expands_tracking_crop_and_size_filter(self):
        value = graph(
            [("camera", "frame", {}),
             ("person", "detect", dict(self.DETECT)),
             ("smoke", "detect", {"model": 1, "labels": ["smoking"], "scope": "upstream",
                                  "track": True, "min_size": 20}),
             ("sink", "record", {"kind": "smoke", "title": "抽烟"})],
            [("camera", "out", "person"), ("person", "out", "smoke"), ("smoke", "out", "sink")])
        compiled = compile_graph(value)
        types = {ident: item["type"] for ident, item in compiled.nodes.items()}
        self.assertEqual(types["smoke"], "detect")
        self.assertEqual(types["smoke__crop"], "crop")
        self.assertEqual(types["smoke__filter"], "filter")
        self.assertEqual(types["smoke__track"], "track")
        self.assertEqual(compiled.nodes["smoke__filter"]["config"]["min_size"], 20)
        self.assertEqual(compiled.nodes["smoke__filter"]["config"]["labels"], ["smoking"])
        self.assertNotIn("track", compiled.nodes["smoke"]["config"])
        self.assertNotIn("scope", compiled.nodes["smoke"]["config"])
        edges = {(edge["source"], edge["output"], edge["target"]) for edge in compiled.graph["edges"]}
        self.assertIn(("person", "out", "smoke__crop"), edges)
        self.assertIn(("smoke__crop", "out", "smoke"), edges)
        self.assertIn(("smoke", "out", "smoke__filter"), edges)
        self.assertIn(("smoke__filter", "out", "smoke__track"), edges)
        self.assertIn(("smoke__track", "out", "sink"), edges)

    def test_detect_without_new_switches_keeps_legacy_shape(self):
        value = graph(
            [("camera", "frame", {}), ("detector", "detect", dict(self.DETECT)),
             ("sink", "record", {"kind": "x", "title": "x"})],
            [("camera", "out", "detector"), ("detector", "out", "sink")])
        compiled = compile_graph(value)
        self.assertEqual(set(compiled.nodes), {"camera", "detector", "sink"})
        self.assertEqual(compiled.nodes["detector"]["type"], "detect")

    def test_zone_rule_rewrites_every_rule_and_maps_parameters(self):
        expected = {
            "intrusion": "intrusion",
            "line_crossing": "line_crossing",
            "dwell": "dwell",
            "density": "density",
            "absence": "absence",
            "count_gate": "count_gate",
        }
        for rule, target in expected.items():
            with self.subTest(rule=rule):
                value = graph(
                    [("camera", "frame", {}), ("detector", "detect", dict(self.DETECT)),
                     ("rule", "zone_rule", {
                         "rule": rule, "region": "zone", "line": "line", "labels": ["person"],
                         "direction": "forward", "count": 3, "seconds": 7, "sensitivity": 0.4,
                         "missed": 5, "grace": 4, "scope": "track", "once": True}),
                     ("sink", "record", {"kind": "x", "title": "x"})],
                    [("camera", "out", "detector"), ("detector", "out", "rule"),
                     ("rule", "out", "sink")])
                compiled = compile_graph(value)
                config = compiled.nodes["rule"]["config"]
                self.assertEqual(compiled.nodes["rule"]["type"], target)
                self.assertNotIn("rule", config)
                if target == "intrusion":
                    self.assertEqual((config["region"], config["scope"], config["grace"],
                                      config["iou"], config["missed"]),
                                     ("zone", "track", 4, 0.4, 5))
                elif target == "line_crossing":
                    self.assertEqual((config["line"], config["region"], config["direction"],
                                      config["once"], config["iou"], config["missed"]),
                                     ("line", "zone", "forward", True, 0.4, 5))
                elif target == "density":
                    self.assertEqual(config["count"], 3)
                    self.assertEqual(compiled.nodes["rule__presence"]["config"]["region"], "zone")
                    self.assertEqual(compiled.nodes["rule__track"]["config"]["iou"], 0.4)
                elif target in {"dwell", "absence"}:
                    self.assertEqual(config["seconds"], 7)
                    self.assertEqual(compiled.nodes["rule__presence"]["config"]["region"], "zone")
                    self.assertEqual(compiled.nodes["rule__track"]["config"]["missed"], 5)
                else:
                    self.assertEqual(config, {"input_map": {}})

    def test_zone_rule_reuses_upstream_tracks_instead_of_adding_a_tracker(self):
        value = graph(
            [("camera", "frame", {}),
             ("detector", "detect", {**self.DETECT, "track": True}),
             ("rule", "zone_rule", {"rule": "dwell", "region": "zone", "labels": ["person"],
                                    "seconds": 5}),
             ("sink", "record", {"kind": "stay", "title": "停留"})],
            [("camera", "out", "detector"), ("detector", "out", "rule"),
             ("rule", "out", "sink")])
        compiled = compile_graph(value)
        self.assertIn("detector__track", compiled.nodes)
        self.assertIn("rule__presence", compiled.nodes)
        self.assertNotIn("rule__track", compiled.nodes)
        edges = {(edge["source"], edge["output"], edge["target"]) for edge in compiled.graph["edges"]}
        self.assertIn(("detector__track", "out", "rule__presence"), edges)
        self.assertIn(("rule__presence", "out", "rule"), edges)

    def test_output_expands_the_fixed_action_chain_once(self):
        value = graph(
            [("camera", "frame", {}),
             ("output", "output", {"record": True, "alarm": True, "notify": True,
                                   "review": True, "sample": True, "dataset": 1,
                                   "kind": "entered_zone", "title": "区域入侵"})],
            [("camera", "out", "output")])
        compiled = compile_graph(value)
        order = [compiled.nodes[ident]["type"] for ident in compiled.order]
        self.assertEqual(order[1:], ["record", "alarm", "notify", "review", "sample"])
        edges = {(edge["source"], edge["output"], edge["target"]) for edge in compiled.graph["edges"]}
        self.assertIn(("camera", "out", "output__record"), edges)
        self.assertIn(("output__record", "out", "output__alarm"), edges)
        self.assertIn(("output__alarm", "out", "output__notify"), edges)
        self.assertIn(("output__alarm", "out", "output__review"), edges)
        self.assertIn(("output__review", "out", "output__sample"), edges)
        self.assertEqual(compiled.nodes["output__record"]["config"]["kind"], "entered_zone")
        self.assertEqual(compiled.nodes["output__alarm"]["config"]["title"], "区域入侵")
        self.assertEqual(compiled.nodes["output__notify"]["config"]["policy"], "confirmed")
        self.assertEqual(compiled.nodes["output__sample"]["config"]["dataset"], 1)
        # 展开结果已经全部是旧节点，再次编译不会重复插入动作节点。
        self.assertEqual(compile_graph(compiled.graph).graph, compiled.graph)

    def test_output_rejects_notify_without_alarm(self):
        value = graph([("camera", "frame", {}),
                       ("output", "output", {"notify": True, "record": True})],
                      [("camera", "out", "output")])
        with self.assertRaises(GraphError) as caught:
            compile_graph(value)
        self.assertEqual(caught.exception.node, "output")
        self.assertIn("生成告警", str(caught.exception))

    def test_legacy_saved_flow_still_compiles(self):
        value = graph(
            [("camera", "frame", {}),
             ("detector", "detect", dict(self.DETECT)),
             ("rule", "intrusion", {"region": "region"}),
             ("alarm", "alarm", {"kind": "entered_zone", "title": "区域入侵"}),
             ("notify", "notify", {})],
            [("camera", "out", "detector"), ("detector", "out", "rule"),
             ("rule", "out", "alarm"), ("alarm", "out", "notify")])
        compiled = compile_graph(value)
        self.assertEqual(set(compiled.nodes), {"camera", "detector", "rule", "alarm", "notify"})
        self.assertEqual(compiled.nodes["rule"]["type"], "intrusion")

    def test_v2_business_templates_compile_after_resource_defaults(self):
        for key in ("area", "people_count", "smoking"):
            value = json.loads(json.dumps(next(item for item in templates() if item["key"] == key)["graph"]))
            for node in value["nodes"]:
                if node["type"] == "detect":
                    node["config"]["model"] = 2
                elif node["type"] == "vlm":
                    node["config"]["model"] = 1
            with self.subTest(template=key):
                compiled = compile_graph(value)
                types = {item["type"] for item in compiled.nodes.values()}
                self.assertNotIn("zone_rule", types)
                self.assertNotIn("output", types)
                self.assertTrue({"detect", "record"} <= types)


class WorkflowContinuousFrameTests(TestCase):
    """连续帧节点的行为必须与旧版算法一致。

    旧版 pipeline 的跟踪、越线、滞留、密度、离岗已经在现场验证过；这里把
    workflow 引擎钉在同一套语义上，避免出现“能发布但连续帧不生效”的问题。
    """

    SPEC = {"id": 1, "model_file": "model.onnx", "artifact_digest": "weights-v1",
            "input_width": 32, "input_height": 32, "device": "cpu"}

    def _evaluator(self, nodes, edges, boxes, *, geometry=None, fps=2):
        frames = [list(box) for box in boxes]
        calls = {"count": 0}

        def infer(_spec, _pixels):
            index = min(calls["count"], len(frames) - 1)
            calls["count"] += 1
            return {"status": "ok",
                    "detections": [{"box": frames[index], "label": "person", "score": 0.9}]}

        return Evaluator(graph(nodes, edges), geometry or {}, {"1": self.SPEC}, infer, fps=fps)

    @staticmethod
    def _objects(result, ident, port="out"):
        packets = result.outputs.get((ident, port), [])
        return packets[0].data["objects"] if packets else []

    def test_track_keeps_identity_across_frames_and_restarts_after_gap(self):
        evaluator = self._evaluator(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("sink", "record", {"kind": "person", "title": "person"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"), ("tracker", "out", "sink")],
            [[10, 10, 30, 30], [12, 10, 32, 30], [14, 10, 34, 30], [14, 10, 34, 30]])
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)

        ids = []
        for moment in (1.0, 1.5, 2.0, 10.0):
            objects = self._objects(evaluator.fast(Frame(str(moment), moment, 100, 100, pixels)), "tracker")
            self.assertEqual(len(objects), 1)
            ids.append(objects[0]["track_id"])

        # 1.25s 的跟踪窗口内同一个目标保持同一个 track_id。
        self.assertEqual(len(set(ids[:3])), 1)
        # 超过窗口后必须换命名空间，避免把“离开又回来”的人算成同一次。
        self.assertNotEqual(ids[0].split("-")[0], ids[3].split("-")[0])

    def test_line_crossing_fires_once_per_track_in_configured_direction(self):
        evaluator = self._evaluator(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("crossing", "line", {"line": "gate", "direction": "forward", "once": True}),
             ("sink", "record", {"kind": "line_cross", "title": "越线"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"), ("tracker", "out", "crossing"),
             ("crossing", "out", "sink")],
            # 相邻帧框必须有重叠，IoU 关联才能把两帧串成同一条轨迹；
            # 这也是旧版 pipeline 的既有约束（track 节点 iou 默认 0.3）。
            [[36, 40, 56, 60], [44, 40, 64, 60], [44, 40, 64, 60], [36, 40, 56, 60]],
            geometry={"gate": [[[0.5, 0.0], [0.5, 1.0]]]})
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)

        facts = []
        for moment in (10.0, 10.5, 11.0, 11.5):
            facts.extend(evaluator.fast(Frame(str(moment), moment, 100, 100, pixels))
                         .outputs.get(("crossing", "out"), []))

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].data["fact"]["kind"], "line_cross")
        self.assertEqual(facts[0].data["fact"]["direction"], "forward")

    def test_direction_node_fires_once_for_matching_movement(self):
        evaluator = self._evaluator(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("heading", "direction", {"region": "zone", "labels": ["person"], "angle": 0, "tolerance": 45,
                                        "displacement": 0.02}),
             ("sink", "record", {"kind": "direction", "title": "方向"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"), ("tracker", "out", "heading"),
             ("heading", "out", "sink")],
            [[40, 40, 60, 60], [48, 40, 68, 60], [56, 40, 76, 60], [64, 40, 84, 60]],
            geometry={"zone": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]]})
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)

        facts = []
        for moment in (10.0, 10.5, 11.0, 11.5):
            facts.extend(evaluator.fast(Frame(str(moment), moment, 100, 100, pixels))
                         .outputs.get(("heading", "out"), []))

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].data["fact"]["kind"], "direction")

    def test_dwell_and_area_fire_once_per_track_episode(self):
        geometry = {"region": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]]}
        evaluator = self._evaluator(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("zone", "presence", {"region": "region"}),
             ("staying", "dwell", {"seconds": 2}),
             ("sink", "record", {"kind": "dwell", "title": "滞留"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"), ("tracker", "out", "zone"),
             ("zone", "out", "staying"), ("staying", "out", "sink")],
            [[40, 40, 60, 60]] * 5, geometry=geometry, fps=1)
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)

        fired = [len(evaluator.fast(Frame(str(moment), float(moment), 100, 100, pixels))
                     .outputs.get(("staying", "out"), [])) for moment in range(5)]

        # 0、1 秒还没满足滞留时长；2 秒触发一次；3、4 秒不重复。
        self.assertEqual(fired, [0, 0, 1, 0, 0])

    def test_density_and_absence_use_tracked_presence(self):
        geometry = {"region": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]]}
        value = graph(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("zone", "presence", {"region": "region"}),
             ("crowd", "density", {"count": 2}),
             ("empty", "absence", {"seconds": 2}),
             ("sink", "record", {"kind": "crowd", "title": "聚集"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"), ("tracker", "out", "zone"),
             ("zone", "out", "crowd"), ("zone", "out", "empty"), ("crowd", "out", "sink")])
        models = {"1": self.SPEC}
        crowds = [2, 2, 1, 2, 0, 0, 0]
        calls = {"count": 0}

        def infer(_spec, _pixels):
            count = crowds[min(calls["count"], len(crowds) - 1)]
            calls["count"] += 1
            return {"status": "ok", "detections": [
                {"box": [10 + index * 30, 10, 30 + index * 30, 40], "label": "person", "score": 0.9}
                for index in range(count)]}

        evaluator = Evaluator(value, geometry, models, infer, fps=1)
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)
        density, absence = [], []
        for moment in range(7):
            result = evaluator.fast(Frame(str(moment), float(moment), 100, 100, pixels))
            density.append(len(result.outputs.get(("crowd", "out"), [])))
            absence.append(len(result.outputs.get(("empty", "out"), [])))

        # 2 人跨过阈值触发一次，掉到 1 人后再回到 2 人再触发一次。
        self.assertEqual(density, [1, 0, 0, 1, 0, 0, 0])
        # 画面清空后持续 2 秒才报离岗，且只报一次。
        self.assertEqual(absence, [0, 0, 0, 0, 0, 0, 1])

    def test_business_intrusion_node_composes_tracking_and_region(self):
        """业务节点「区域入侵」应自带跟踪和区域判定，不需要手动接底层节点。"""
        geometry = {"region": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]]}
        evaluator = self._evaluator(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("rule", "intrusion", {"region": "region"}),
             ("sink", "record", {"kind": "entered_zone", "title": "入侵"})],
            [("camera", "out", "detector"), ("detector", "out", "rule"), ("rule", "out", "sink")],
            [[40, 40, 60, 60]] * 4, geometry=geometry, fps=1)
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)

        facts = []
        for moment in range(4):
            facts.extend(evaluator.fast(Frame(str(moment), float(moment), 100, 100, pixels))
                         .outputs.get(("rule", "out"), []))

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].data["fact"]["kind"], "entered_zone")
        self.assertIn("track_id", facts[0].data["fact"])

    def test_business_density_node_composes_tracking_and_region(self):
        """业务节点「人员密度」应自带跟踪和区域判定。"""
        geometry = {"region": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]]}
        value = graph(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("rule", "zone_density", {"region": "region", "count": 2}),
             ("sink", "record", {"kind": "density", "title": "密度"})],
            [("camera", "out", "detector"), ("detector", "out", "rule"), ("rule", "out", "sink")])
        models = {"1": self.SPEC}
        counts = [1, 2, 2, 1, 2]
        calls = {"count": 0}

        def infer(_spec, _pixels):
            count = counts[min(calls["count"], len(counts) - 1)]
            calls["count"] += 1
            return {"status": "ok", "detections": [
                {"box": [10 + index * 30, 10, 30 + index * 30, 40], "label": "person", "score": 0.9}
                for index in range(count)]}

        evaluator = Evaluator(value, geometry, models, infer, fps=1)
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)
        fired = []
        for moment in range(5):
            fired.append(len(evaluator.fast(Frame(str(moment), float(moment), 100, 100, pixels))
                             .outputs.get(("rule", "out"), [])))

        # 1 人不动；到 2 人触发一次；回落到 1 人后再次到 2 人再触发一次。
        self.assertEqual(fired, [0, 1, 0, 0, 1])

    def test_business_absence_node_composes_presence(self):
        """业务节点「离岗检测」应在区域持续无人达到阈值时触发。"""
        geometry = {"region": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]]}
        value = graph(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("rule", "zone_absence", {"region": "region", "seconds": 2}),
             ("sink", "record", {"kind": "absence", "title": "离岗"})],
            [("camera", "out", "detector"), ("detector", "out", "rule"), ("rule", "out", "sink")])
        models = {"1": self.SPEC}
        counts = [0, 0, 0, 0]
        calls = {"count": 0}

        def infer(_spec, _pixels):
            count = counts[min(calls["count"], len(counts) - 1)]
            calls["count"] += 1
            return {"status": "ok", "detections": [
                {"box": [10, 10, 30, 40], "label": "person", "score": 0.9}] * count}

        evaluator = Evaluator(value, geometry, models, infer, fps=1)
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)
        fired = []
        for moment in range(4):
            fired.append(len(evaluator.fast(Frame(str(moment), float(moment), 100, 100, pixels))
                             .outputs.get(("rule", "out"), [])))

        self.assertEqual(fired, [0, 0, 1, 0])

    def test_business_line_crossing_node_composes_tracking(self):
        """业务节点「越线计数」应自带跟踪，不需要手动接「多帧跟踪」。"""
        evaluator = self._evaluator(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("rule", "line_crossing", {"line": "gate", "direction": "forward", "once": True}),
             ("sink", "record", {"kind": "line_cross", "title": "越线"})],
            [("camera", "out", "detector"), ("detector", "out", "rule"), ("rule", "out", "sink")],
            [[36, 40, 56, 60], [44, 40, 64, 60], [44, 40, 64, 60], [36, 40, 56, 60]],
            geometry={"gate": [[[0.5, 0.0], [0.5, 1.0]]]})
        pixels = np.zeros((100, 100, 3), dtype=np.uint8)

        facts = []
        for moment in (10.0, 10.5, 11.0, 11.5):
            facts.extend(evaluator.fast(Frame(str(moment), moment, 100, 100, pixels))
                         .outputs.get(("rule", "out"), []))

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].data["fact"]["kind"], "line_cross")

    def test_binding_fps_gates_ticks_without_breaking_tracking(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph(
            [("camera", "frame", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("sink", "record", {"kind": "person", "title": "person"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"), ("tracker", "out", "sink")])
        outcome = {"status": "ok", "detections": [{"box": [10, 10, 30, 30], "label": "person", "score": 0.9}]}

        class Infer:
            request = None
            remotes = {}
            captured_at = None

            @staticmethod
            def infer_many(specs, _pixels):
                return {inference_profile(spec): outcome for spec in specs}

        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", Infer(),
                                      [dict(id=1, version=1, updated="now", geometry={}, fps=2,
                                            graph=value, models={"1": self.SPEC})])
            pixels = np.zeros((100, 100, 3), dtype=np.uint8)
            ticks = [runtime.tick(pixels, moment, moment) for moment in (0.0, 0.2, 0.4, 0.6)]
            tracker = next(iter(runtime.trackers.values()))[0]
            again = runtime.tick(pixels, 1.0, 1.0)
            self.assertIs(next(iter(runtime.trackers.values()))[0], tracker)
            runtime.gap(2.0, "camera_disconnected")
            status = runtime.states[1]
            dropped = dict(runtime.trackers)
            runtime.close()

        # 2fps 布控在 5fps 的帧流上只处理到期帧。
        self.assertEqual(ticks, [True, False, False, True])
        self.assertTrue(again)
        self.assertEqual(status["status"], "unobserved")
        self.assertEqual(dropped, {})

    def test_observe_root_batches_detection_instead_of_running_inline(self):
        from tempfile import TemporaryDirectory
        from app.workflows.live import CameraWorkflows

        value = graph(
            [("camera", "observe", {}),
             ("detector", "detect", {"model": 1, "labels": ["person"]}),
             ("tracker", "track", {}),
             ("sink", "record", {"kind": "person", "title": "person"})],
            [("camera", "out", "detector"), ("detector", "out", "tracker"),
             ("tracker", "out", "sink")])
        outcome = {"status": "ok", "detections": [{"box": [10, 10, 30, 30], "label": "person", "score": 0.9}]}
        calls = {"batched": 0, "inline": 0}

        class Infer:
            request = None
            remotes = {}
            captured_at = None

            def infer_many(self, specs, _pixels):
                calls["batched"] += 1
                return {inference_profile(spec): outcome for spec in specs}

            def __call__(self, _spec, _pixels):
                calls["inline"] += 1
                return outcome

        with TemporaryDirectory() as directory:
            runtime = CameraWorkflows(1, f"{directory}/spool.sqlite3", Infer(),
                                      [dict(id=1, version=1, updated="now", geometry={}, fps=2,
                                            graph=value, models={"1": self.SPEC})])
            self.assertTrue(runtime.tick(np.zeros((100, 100, 3), dtype=np.uint8), 0.0, 0.0))
            runtime.close()

        # 连续视频输入必须和视频输入一样走批量预推理，不能在分析线程里同步调用。
        self.assertEqual(calls, {"batched": 1, "inline": 0})


class WorkflowReportTests(DatabaseTestCase):
    def setUp(self):
        workflow = Workflow.objects.create(name="report workflow", draft={})
        self.version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)

    def test_daily_report_is_idempotent(self):
        from app.workflows.reports import run_due_reports

        schedule = WorkflowReportSchedule.objects.create(name="daily", period="daily", hour=8)
        now = datetime(2026, 11, 26, 9)
        self.assertEqual(run_due_reports(now), 1)
        self.assertEqual(run_due_reports(now), 0)
        report = WorkflowReport.objects.get(schedule=schedule)
        self.assertEqual(report.start, datetime(2026, 11, 25))
        self.assertEqual(report.end, datetime(2026, 11, 26))

    def test_weekly_report_uses_previous_completed_monday_window(self):
        from app.workflows.reports import _period

        schedule = WorkflowReportSchedule(period="weekly")
        self.assertEqual(_period(schedule, datetime(2026, 11, 26, 9)),
                         (datetime(2026, 11, 16), datetime(2026, 11, 23)))

    def test_due_reports_backfill_every_missed_day(self):
        from app.workflows.reports import run_due_reports

        schedule = WorkflowReportSchedule.objects.create(name="backfill", period="daily", hour=8,
                                                         last_run=datetime(2026, 11, 27, 9))
        self.assertEqual(run_due_reports(datetime(2026, 11, 30, 9)), 3)
        self.assertEqual(list(WorkflowReport.objects.filter(schedule=schedule)
                              .order_by("start").values_list("start", flat=True)),
                         [datetime(2026, 11, 27), datetime(2026, 11, 28), datetime(2026, 11, 29)])

    def test_large_report_backfill_resumes_instead_of_skipping_older_periods(self):
        from app.workflows.reports import run_due_reports

        schedule = WorkflowReportSchedule.objects.create(
            name="long-backfill", period="daily", hour=8, last_run=datetime(2026, 1, 1, 9))
        now = datetime(2026, 3, 10, 9)

        self.assertEqual(run_due_reports(now), 62)
        schedule.refresh_from_db()
        self.assertEqual(schedule.last_run, datetime(2026, 3, 4))
        self.assertEqual(WorkflowReport.objects.filter(schedule=schedule).count(), 62)

        self.assertEqual(run_due_reports(now), 6)
        schedule.refresh_from_db()
        self.assertEqual(schedule.last_run, datetime(2026, 3, 10))
        self.assertEqual(WorkflowReport.objects.filter(schedule=schedule).count(), 68)
        self.assertEqual(run_due_reports(now), 0)

    def test_generate_now_serializes_event_timestamps(self):
        from app.workflows.models import WorkflowEvent
        from app.workflows.reports import generate_now

        schedule = WorkflowReportSchedule.objects.create(name="manual", period="daily", hour=8)
        WorkflowEvent.objects.create(id="t" * 32, version=self.version, kind="entered_zone", title="事件",
                                     status="confirmed", severity="warning",
                                     occurred_at=datetime(2026, 11, 26, 9), data={})
        report, created = generate_now(schedule.pk, now=datetime(2026, 11, 27, 10))
        self.assertTrue(created)
        self.assertEqual(report.data["events"][0]["occurred_at"], "2026-11-26T09:00:00")
        json.dumps(report.data)

    def test_generate_now_refreshes_existing_period(self):
        from app.workflows.models import WorkflowEvent
        from app.workflows.reports import generate_now

        schedule = WorkflowReportSchedule.objects.create(name="manual", period="daily", hour=8)
        now = datetime(2026, 11, 27, 10)
        report, created = generate_now(schedule.pk, now=now)
        self.assertTrue(created)

        WorkflowEvent.objects.create(id="u" * 32, version=self.version, kind="entered_zone", title="事件",
                                     status="confirmed", severity="warning",
                                     occurred_at=datetime(2026, 11, 26, 11), data={})
        report2, created2 = generate_now(schedule.pk, now=datetime(2026, 11, 27, 11))
        self.assertFalse(created2)
        self.assertEqual(report2.pk, report.pk)
        self.assertEqual(len(report2.data["events"]), 1)
        schedule.refresh_from_db()
        self.assertEqual(schedule.last_run, datetime(2026, 11, 27, 11))


class WorkflowQueryTests(DatabaseTestCase):
    def setUp(self):
        workflow = Workflow.objects.create(name="query workflow", draft={})
        self.version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)

    def create_stream(self):
        return StreamModel.objects.create(user_id=1, sort=0, code="camera-query", app="live", name="camera-query",
            pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1, pull_stream_transfer_mode=0,
            pull_stream_port=554, nickname="东门", remark="", forward_state=1, camera_device_id="camera-query")

    def create_binding(self, stream):
        return WorkflowBinding.objects.create(stream=stream, version=self.version, name="query binding")

    def test_metric_queries_group_deterministically(self):
        self.assertEqual(WorkflowCount.objects.filter(metric="vehicles").count(), 0)

    def test_export_events_returns_utf8_csv_with_filters(self):
        from app.workflows.models import WorkflowEvent

        stream = self.create_stream()
        now = datetime.now()
        WorkflowEvent.objects.create(id="x" * 32, stream=stream, version=self.version, kind="entered_zone",
            title="东门入侵", status="confirmed", severity="warning", occurred_at=now,
            data={"objects": [{"label": "person", "score": 0.91}]})
        session = self.client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        response = self.client.get("/workflow/events/export", {"stream": stream.pk})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("attachment", response["Content-Disposition"])
        text = response.content.decode("utf-8-sig")
        self.assertIn("东门入侵", text)
        self.assertIn("person", text)
        self.assertIn("事件编号", text)

    def test_agent_queries_today_counts_and_camera_filter(self):
        from app.workflows.views import _agent

        stream = self.create_stream()
        now = datetime.now()
        WorkflowCount.objects.create(id="a" * 32, stream=stream, version=self.version, binding=None,
            counter="vehicle_counter", metric="vehicles", direction="forward", label="car",
            occurred_at=now, window=now.replace(hour=0, minute=0, second=0, microsecond=0), total=3)
        result = _agent("今天东门进了多少辆车？")
        self.assertIn("3", result["answer"])
        self.assertEqual(result["camera"], "东门")
        self.assertEqual(result["kind"], "count")
        self.assertEqual(result["metrics"][0]["label"], "车辆进入")
        self.assertEqual(result["metrics"][0]["value"], 3)

    def test_agent_does_not_report_zero_without_count_records(self):
        from app.workflows.views import _agent

        result = _agent("今天进了几辆车？")
        self.assertIn("没有找到车辆", result["answer"])
        self.assertNotIn("计数为 0", result["answer"])

    def test_vehicle_direction_does_not_count_unknown_direction_as_both(self):
        from app.workflows.views import _agent

        stream = self.create_stream()
        now = datetime.now()
        WorkflowCount.objects.create(id="u" * 32, stream=stream, version=self.version, binding=None,
            counter="vehicle_counter", metric="vehicles", direction="", label="car",
            occurred_at=now, window=now.replace(hour=0, minute=0, second=0, microsecond=0), total=9)
        result = _agent("今天东门进了多少辆车？")
        self.assertEqual(result["metrics"][0]["value"], 0)
        self.assertIn("没有找到车辆进入", result["answer"])

    def test_vehicle_count_template_matches_agent_metric_and_labels(self):
        from app.workflows.presets import templates
        from app.workflows.views import _agent

        template = next(item for item in templates() if item["key"] == "vehicle_count")
        detector = next(node for node in template["graph"]["nodes"] if node["type"] == "detect")
        counter = next(node for node in template["graph"]["nodes"] if node["type"] == "count")
        self.assertIn("car", detector["config"]["labels"])
        self.assertIn("vehicle", counter["config"]["metric"])

        stream = self.create_stream()
        now = datetime.now()
        WorkflowCount.objects.create(id="v" * 32, stream=stream, version=self.version, binding=None,
            counter=counter["id"], metric=counter["config"]["metric"], direction="forward", label="car",
            occurred_at=now, window=now.replace(hour=0, minute=0, second=0, microsecond=0), total=5)
        result = _agent("今天东门进了多少辆车？")
        self.assertIn("5", result["answer"])
        self.assertEqual(result["kind"], "count")

    def test_agent_span_supports_common_relative_phrasings(self):
        from app.workflows.views import _agent_span

        today = datetime(2026, 11, 27).date()
        expected = (datetime(2026, 11, 21), datetime(2026, 11, 28))
        for question in ("过去7天", "最近七天", "近7天", "最近一周", "前七日"):
            with self.subTest(question=question):
                self.assertEqual(_agent_span(question, today), expected)
        self.assertEqual(_agent_span("上周", today),
                         (datetime(2026, 11, 16), datetime(2026, 11, 23)))

    def test_event_range_accepts_iso_timestamps_with_timezone(self):
        from datetime import timedelta
        from app.workflows.views import _range

        start, end = _range("2026-11-26T08:00:00+08:00", "2026-11-26T09:00:00+08:00")
        self.assertIsNone(start.tzinfo)
        self.assertIsNone(end.tzinfo)
        self.assertEqual(end - start, timedelta(hours=1))

    def test_agent_queries_legacy_vehicle_buckets(self):
        from app.workflows.views import _agent

        rule = BizAlgorithmModel.objects.create(name="车辆出入口计数", domain=BizAlgorithmModel.DOMAIN_VEHICLE)
        now = datetime.now()
        CountBucketModel.objects.create(stream_id=99, zone_id=1, biz_id=rule.pk, direction="forward",
            label="car", bucket_start=now.replace(minute=0, second=0, microsecond=0), count=7)
        result = _agent("今天车辆通行多少？")
        self.assertIn("7", result["answer"])

    def test_agent_pending_query_only_returns_pending_events(self):
        from app.workflows.models import WorkflowEvent
        from app.workflows.views import _agent

        now = datetime.now()
        WorkflowEvent.objects.create(id="p" * 32, version=self.version, kind="entered_zone", title="待复核入侵",
                                     status="pending", severity="warning", occurred_at=now, data={})
        WorkflowEvent.objects.create(id="c" * 32, version=self.version, kind="entered_zone", title="已确认入侵",
                                     status="confirmed", severity="warning", occurred_at=now, data={})
        result = _agent("今天有哪些待复核的事件？")
        self.assertIn("1 条待复核事件", result["answer"])
        self.assertEqual([row["id"] for row in result["records"]], ["p" * 32])
        self.assertEqual(result["kind"], "pending")

    def test_agent_ranks_cameras_and_breaks_down_event_types(self):
        from app.workflows.models import WorkflowEvent
        from app.workflows.views import _agent

        east = self.create_stream()
        west = StreamModel.objects.create(user_id=1, sort=0, code="camera-west", app="live", name="camera-west",
            pull_stream_url="rtsp://127.0.0.1/west", pull_stream_type=1, pull_stream_transfer_mode=0,
            pull_stream_port=554, nickname="西门", remark="", forward_state=1, camera_device_id="camera-west")
        now = datetime.now()
        for index in range(3):
            WorkflowEvent.objects.create(id=("e" + str(index)).ljust(32, "0"), stream=east, version=self.version,
                kind="entered_zone", title="东门入侵", status="confirmed", severity="warning",
                occurred_at=now, data={})
        west_event = WorkflowEvent.objects.create(id="w" * 32, stream=west, version=self.version, kind="smoking",
            title="西门吸烟", status="pending", severity="critical", occurred_at=now, data={})

        ranking = _agent("今天哪个摄像头事件最多？")
        self.assertEqual(ranking["kind"], "ranking")
        self.assertIn("东门 3 条", ranking["answer"])
        self.assertEqual(ranking["records"][0]["camera"], "东门")
        self.assertEqual(ranking["metrics"][0]["label"], "业务事件总数")
        self.assertEqual(ranking["metrics"][0]["value"], 4)

        from app.models import AlarmModel

        alarm = AlarmModel.objects.create(timestamp=datetime.now(), event_type="smoking", metadata="{}")
        west_event.alarm = alarm
        west_event.save(update_fields=["alarm"])
        alarm_ranking = _agent("今天哪个摄像头报警最多？")
        self.assertEqual(alarm_ranking["kind"], "ranking")
        self.assertIn("西门 1 条", alarm_ranking["answer"])
        self.assertEqual(alarm_ranking["metrics"][0]["label"], "告警总数")
        self.assertEqual(alarm_ranking["metrics"][0]["value"], 1)

        from app.workflows.models import WorkflowCoverage

        moment = datetime.now().replace(second=0, microsecond=0)
        for name, mask in (("coverage-a", (1 << 10) | (1 << 11)), ("coverage-b", 1 << 11)):
            binding = WorkflowBinding.objects.create(stream=east, version=self.version, name=name)
            WorkflowCoverage.objects.create(binding=binding, version=self.version, started_at=moment,
                                            ended_at=moment, observed_mask=mask, failed_mask=0,
                                            observed=mask.bit_count(), failed=0)
        coverage = _agent("今天有什么事件")
        self.assertEqual(coverage["coverage"]["observed_seconds"], 2)

        distribution = _agent("今天事件类型分布")
        self.assertEqual(distribution["kind"], "distribution")
        self.assertIn("区域入侵 3 条", distribution["answer"])
        self.assertIn("吸烟 1 条", distribution["answer"])
        self.assertEqual(distribution["metrics"][0]["label"], "事件类型")
        self.assertEqual(distribution["metrics"][0]["value"], 2)

    def test_agent_coverage_counts_silent_gap_as_unobserved(self):
        from unittest.mock import patch

        from app.workflows.models import WorkflowCoverage
        from app.workflows.views import _agent

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 27, 12, 0, 0)

        stream = self.create_stream()
        binding = self.create_binding(stream)
        WorkflowCoverage.objects.create(
            binding=binding, version=self.version, started_at=datetime(2026, 11, 27, 11, 0, 0),
            ended_at=datetime(2026, 11, 27, 11, 0, 0), observed_mask=1 << 10, failed_mask=0,
            observed=1, failed=0)
        with patch("app.workflows.views.datetime", FixedDateTime):
            result = _agent("今天有什么事件")
        self.assertEqual(result["coverage"]["observed_seconds"], 1)
        self.assertGreaterEqual(result["coverage"]["unobserved_seconds"], 3599)

    def test_agent_coverage_counts_enabled_camera_that_never_reported(self):
        from unittest.mock import patch

        from app.workflows.views import _agent

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 27, 12, 0, 0)

        stream = self.create_stream()
        binding = self.create_binding(stream)
        WorkflowBinding.objects.filter(pk=binding.pk).update(created_at=datetime(2026, 11, 27, 11, 0, 0))
        with patch("app.workflows.views.datetime", FixedDateTime):
            result = _agent("今天有什么事件")
        self.assertEqual(result["coverage"]["observed_seconds"], 0)
        self.assertGreaterEqual(result["coverage"]["unobserved_seconds"], 3599)

    def test_event_query_returns_readable_stats(self):
        from app.workflows.models import WorkflowEvent
        from app.workflows.views import _events

        now = datetime.now()
        WorkflowEvent.objects.create(id="s" * 32, version=self.version, kind="entered_zone", title="事件",
                                     status="pending", severity="critical", occurred_at=now, data={})
        result = _events({"page": "1"})
        self.assertEqual(result["stats"]["status"], {"pending": 1})
        self.assertEqual(result["stats"]["severity"], {"critical": 1})
        self.assertEqual(result["stats"]["alarms"], 0)

    def test_event_review_updates_status_once(self):
        from app.workflows.models import WorkflowEvent
        from app.workflows.views import _review_event

        event = WorkflowEvent.objects.create(id="r" * 32, version=self.version, kind="entered_zone",
                                             title="待复核", status="pending", severity="warning",
                                             occurred_at=datetime.now(), data={})
        result = _review_event({"id": event.pk, "status": "confirmed"}, 9)
        self.assertEqual(result, {"status": "confirmed"})
        event.refresh_from_db()
        self.assertEqual((event.status, event.reviewed_by_id), ("confirmed", 9))
        with self.assertRaises(WorkflowEvent.DoesNotExist):
            _review_event({"id": event.pk, "status": "rejected"}, 9)

    def test_failed_job_is_visible_and_can_be_requeued(self):
        from app.workflows.views import _job_stats, _retry_job

        stream = self.create_stream()
        binding = self.create_binding(stream)
        now = datetime.now()
        job = WorkflowJob.objects.create(
            id="9" * 32, stream=stream, version=self.version, binding=binding, occurred_at=now,
            payload={"failures": [{"node": "vision", "message": "provider timeout"}]},
            status="failed", error="TimeoutError: provider timeout", attempts=12,
            lane="external", available_at=now)
        stats = _job_stats(stream.pk)
        self.assertEqual(stats["recent"][0]["id"], job.pk)
        self.assertEqual(stats["recent"][0]["failures"][0]["node"], "vision")

        self.assertEqual(_retry_job({"id": job.pk}), {"id": job.pk, "status": "queued"})
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts, job.error), ("queued", 0, ""))
        self.assertEqual(job.payload.get("failures"), [])

    def test_done_partial_job_is_visible_but_not_offer_unsafe_replay(self):
        from app.workflows.views import _job_stats

        stream = self.create_stream()
        binding = self.create_binding(stream)
        now = datetime.now()
        WorkflowJob.objects.create(
            id="p" * 32, stream=stream, version=self.version, binding=binding, occurred_at=now,
            payload={"failures": []},
            status="done", error="partial_failure: record failed", attempts=1,
            lane="local", available_at=now)
        stats = _job_stats(stream.pk)
        self.assertEqual(stats["partial_jobs"][0]["id"], "p" * 32)
        self.assertFalse(stats["partial_jobs"][0]["retryable"])

    def test_runtime_job_stats_ignore_unbound_debug_jobs(self):
        from app.workflows.views import _job_stats

        stream = self.create_stream()
        now = datetime.now()
        WorkflowJob.objects.create(
            id="d" * 32, stream=stream, version=self.version, occurred_at=now, payload={"failures": []},
            status="done", error="partial_failure: vlm failed", attempts=1,
            lane="local", available_at=now)
        stats = _job_stats(stream.pk)
        self.assertEqual(stats["partial"], 0)
        self.assertEqual(stats["partial_jobs"], [])

    def test_branch_join_persists_empty_receipt_until_all_parents_arrive(self):
        from types import SimpleNamespace
        from app.workflows.graph import compile_graph
        from app.workflows.workers import Runner

        value = graph([("camera", "frame", {}),
                       ("vision_a", "vlm", {"model": 1, "prompt": "analyze"}),
                       ("vision_b", "vlm", {"model": 1, "prompt": "analyze"}),
                       ("merge", "merge", {"mode": "all"}),
                       ("record", "record", {"kind": "joined", "title": "joined"})],
                      [("camera", "out", "vision_a"), ("camera", "out", "vision_b"),
                       ("vision_a", "out", "merge"), ("vision_b", "out", "merge"),
                       ("merge", "out", "record")])
        compiled = compile_graph(value)
        groups = {node: item for item in compiled.groups for node in item["nodes"]}
        parent_a, parent_b, target = groups["vision_a"], groups["vision_b"], groups["merge"]
        job = SimpleNamespace(payload={"frame": "frame-key", "graph": value, "fast_entries": []},
                              binding_id=None, version_id=self.version.pk, asset_id=None, stream_id=None,
                              occurred_at=datetime(2026, 11, 26, 9))

        def output(node, packets):
            return [dict(source=node, port="out", packets=packets)]

        Runner._handoff_next(job, parent_a, output("vision_a", []))
        from app.workflows.engine import stable_id
        batch_id = stable_id("frame-key", None, self.version.pk, target["id"])
        waiting = WorkflowJob.objects.get(pk=batch_id)
        self.assertEqual(waiting.status, "waiting")
        remaining = waiting.available_at - datetime.now()
        self.assertGreater(remaining, timedelta(minutes=14))
        self.assertLess(remaining, timedelta(minutes=16))
        self.assertEqual(WorkflowJoinReceipt.objects.filter(batch_id=batch_id).count(), 1)

        packet = {"kind": "data", "key": "vision-b", "crop": None, "scope": "track-1", "lineage": "",
                  "data": {"vision": {"summary": "person carrying a box"}}}
        Runner._handoff_next(job, parent_b, output("vision_b", [packet]))
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, "queued")
        carry = {item["source"]: item["packets"] for item in waiting.payload["carry_by_root"][target["id"]]}
        self.assertEqual(carry, {"vision_a": [], "vision_b": [packet]})

    def test_record_preserves_joined_branch_details(self):
        from app.workflows.adapter import Adapter
        from app.workflows.engine import Packet

        branches = {"vision:out": {"vision": {"summary": "box detected"}},
                    "lookup:missing": {"lookup": {"status": "missing"}}}
        adapter = Adapter.__new__(Adapter)
        packet = Packet("data", "frame", data={"vision": {"summary": "box detected"},
                                                   "branches": branches,
                                                   "private": "not persisted"})

        self.assertEqual(adapter._record_data(packet), {"vision": packet.data["vision"], "branches": branches})

    def test_spool_transfer_preserves_waiting_join_state(self):
        from unittest.mock import Mock
        from app.workflows.workers import Runner

        value = graph([("camera", "frame", {}), ("event", "record", {"kind": "seen", "title": "seen"})],
                      [("camera", "out", "event")])
        key = "b" * 32
        batch = {"key": key, "lane": "local", "frame": "frame-key", "width": 32, "height": 32,
                 "at": datetime(2026, 11, 26, 9).timestamp(), "fps": 1, "stream": None, "binding": None,
                 "version": self.version.pk, "geometry": {}, "graph": value, "models": {}, "groups": [],
                 "roots": [], "status": "waiting"}
        runner = Runner()
        runner.spool = Mock()
        runner.spool.claim.return_value = (key, batch, None, 0)

        self.assertTrue(runner._transfer("local"))
        waiting = WorkflowJob.objects.get(pk=key)
        self.assertEqual(waiting.status, "waiting")
        self.assertGreater(waiting.available_at, datetime.now())


class WorkflowRolloutTests(DatabaseTestCase):
    def setUp(self):
        stream = StreamModel.objects.create(user_id=1, sort=0, code="camera-rollout", app="live",
            name="camera-rollout", pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, nickname="东门", remark="", forward_state=1,
            camera_device_id="camera-rollout")
        workflow = Workflow.objects.create(name="rollout workflow", draft={})
        self.v1 = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={
            "schema": 1, "nodes": [{"id": "camera", "type": "frame", "config": {}},
                                     {"id": "detector", "type": "detect", "config": {"model": 1, "labels": ["person"]}},
                                     {"id": "region", "type": "presence", "config": {"region": "yard"}},
                                     {"id": "event", "type": "record", "config": {"kind": "area", "title": "area"}}],
            "edges": [{"source": "camera", "output": "out", "target": "detector"},
                      {"source": "detector", "output": "out", "target": "region"},
                      {"source": "region", "output": "out", "target": "event"}]}, publisher_id=1)
        self.v2 = WorkflowVersion.objects.create(workflow=workflow, number=2, graph={
            "schema": 1, "nodes": [{"id": "camera", "type": "frame", "config": {}},
                                     {"id": "detector", "type": "detect", "config": {"model": 1, "labels": ["person"]}},
                                     {"id": "region", "type": "presence", "config": {"region": "loading_bay"}},
                                     {"id": "event", "type": "record", "config": {"kind": "area", "title": "area"}}],
            "edges": [{"source": "camera", "output": "out", "target": "detector"},
                      {"source": "detector", "output": "out", "target": "region"},
                      {"source": "region", "output": "out", "target": "event"}]}, publisher_id=1)
        self.binding = WorkflowBinding.objects.create(stream=stream, version=self.v1, name="yard",
            geometry={"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, fps=2)

    def test_rollout_upgrades_bindings_and_reports_slots_still_missing(self):
        from app.workflows.service import rollout

        streams, count, skipped = rollout(self.v1.workflow_id, self.v2.pk)
        self.binding.refresh_from_db()
        self.assertEqual((streams, count), ([self.binding.stream_id], 1))
        self.assertEqual(self.binding.version_id, self.v2.pk)
        self.assertEqual(self.binding.geometry, {})
        self.assertEqual(skipped, [dict(id=self.binding.pk, name="yard", stream_id=self.binding.stream_id,
                                        stream_name="东门", missing_slots=["loading_bay"])])

    def test_rollout_updates_all_bindings_after_geometry_is_prepared(self):
        from app.workflows.service import rollout

        self.binding.geometry["loading_bay"] = [[0, 0], [1, 0], [1, 1], [0, 1]]
        self.binding.save(update_fields=("geometry",))
        streams, count, skipped = rollout(self.v1.workflow_id, self.v2.pk)
        self.assertEqual(skipped, [])
        self.binding.refresh_from_db()
        self.assertEqual((streams, count), ([self.binding.stream_id], 1))
        self.assertEqual(self.binding.version_id, self.v2.pk)
        self.assertIn("loading_bay", self.binding.geometry)

    def test_one_camera_can_bind_multiple_workflows(self):
        from app.workflows.service import load_bindings

        other = Workflow.objects.create(name="second workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=other, number=1, publisher_id=1, graph=graph(
            [("camera", "frame", {}), ("event", "record", {"kind": "other", "title": "other"})],
            [("camera", "out", "event")]))
        WorkflowBinding.objects.create(stream=self.binding.stream, version=version, name="second binding",
                                       geometry={}, fps=1)

        rows = load_bindings(self.binding.stream_id)
        self.assertEqual(sorted(row["name"] for row in rows), ["second binding", "yard"])
        self.assertEqual({row["workflow_name"] for row in rows}, {"rollout workflow", "second workflow"})

    def test_load_bindings_skips_a_missing_weight_and_hard_fails_if_none_remain(self):
        from app.workflows.graph import GraphError
        from app.workflows.service import load_bindings

        self.v1.models_snapshot = {"detectors": {"1": {
            "id": 1, "name": "missing-model", "model_file": "weights/missing/model.onnx"}}}
        self.v1.save(update_fields=("models_snapshot",))
        with self.assertRaises(GraphError):
            load_bindings(self.binding.stream_id)

        other = Workflow.objects.create(name="healthy workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=other, number=1, publisher_id=1, graph=graph(
            [("camera", "frame", {}), ("event", "record", {"kind": "ok", "title": "ok"})],
            [("camera", "out", "event")]))
        WorkflowBinding.objects.create(stream=self.binding.stream, version=version, name="healthy",
                                       geometry={}, fps=1)
        rows = load_bindings(self.binding.stream_id)
        self.assertEqual([row["name"] for row in rows], ["healthy"])

    def test_suspend_workflow_stops_every_binding_without_deleting_it(self):
        from app.workflows.service import suspend_workflow

        other = WorkflowBinding.objects.create(stream=self.binding.stream, version=self.v1, name="second",
                                               geometry={"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, fps=2)
        StreamModel.objects.filter(pk=self.binding.stream_id).update(analysis_enabled=1)
        streams, count = suspend_workflow(self.v1.workflow_id)
        self.assertEqual((streams, count), ([self.binding.stream_id], 2))
        self.binding.refresh_from_db()
        other.refresh_from_db()
        self.assertFalse(self.binding.enabled)
        self.assertFalse(other.enabled)
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.analysis_enabled, 0)

    def test_upgrading_one_binding_leaves_other_bindings_on_their_version(self):
        from app.workflows.service import upgrade_binding

        other = WorkflowBinding.objects.create(stream=self.binding.stream, version=self.v1, name="second",
                                               geometry={"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, fps=2)
        self.binding.geometry["loading_bay"] = [[0, 0], [1, 0], [1, 1], [0, 1]]
        self.binding.save(update_fields=("geometry",))

        upgraded = upgrade_binding(self.binding.pk, self.v2.pk)

        self.assertEqual(upgraded.version_id, self.v2.pk)
        self.binding.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.binding.version_id, self.v2.pk)
        self.assertEqual(other.version_id, self.v1.pk)
        self.assertEqual(set(self.binding.geometry), {"loading_bay"})
        self.assertEqual(set(other.geometry), {"yard"})

    def test_upgrading_binding_keeps_undrawn_slots_optional(self):
        from app.workflows.service import upgrade_binding

        upgraded = upgrade_binding(self.binding.pk, self.v2.pk)
        self.binding.refresh_from_db()
        self.assertEqual(self.binding.version_id, self.v2.pk)
        self.assertEqual(self.binding.geometry, {})
        self.assertEqual(upgraded.missing_slots, ["loading_bay"])

    def post_api(self, payload):
        client = Client(enforce_csrf_checks=True)
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        token = str(client.get("/workflow/editor").context["csrf_token"])
        return client.post("/workflow/api", payload, content_type="application/json",
                           headers={"Origin": "http://testserver", "X-CSRFToken": token})

    def second_camera(self, code="camera-west", nickname="西门"):
        return StreamModel.objects.create(user_id=1, sort=0, code=code, app="live", name=code,
            pull_stream_url=f"rtsp://127.0.0.1/{code}", pull_stream_type=1, pull_stream_transfer_mode=0,
            pull_stream_port=554, nickname=nickname, remark="", forward_state=1, camera_device_id=code)

    def test_batch_binding_creates_each_camera_and_skips_duplicate_names(self):
        west = self.second_camera()
        payload = {"action": "bind_many", "workflow": self.v1.workflow_id, "version": self.v1.pk,
                   "streams": [self.binding.stream_id, west.pk], "suffix": "-布控", "fps": 3, "enabled": True}
        with patch("app.analysis.manager.AnalysisManager") as manager:
            manager.return_value.reload_zones.side_effect = RuntimeError("分析未运行")
            response = self.post_api(payload)
        self.assertEqual(response.status_code, 200, response.content.decode())
        data = response.json()["data"]
        self.assertEqual(len(data["created"]), 1)
        self.assertEqual(data["created"][0]["stream_id"], west.pk)
        self.assertEqual(data["created"][0]["name"], "西门-布控")
        self.assertEqual(data["created"][0]["missing_slots"], ["yard"])
        self.assertEqual(len(data["skipped"]), 1)
        self.assertEqual(data["skipped"][0]["stream_id"], self.binding.stream_id)
        self.assertIn("已经启用了该流程", data["skipped"][0]["reason"])

        with patch("app.analysis.manager.AnalysisManager") as manager:
            manager.return_value.reload_zones.side_effect = RuntimeError("分析未运行")
            duplicate = self.post_api(payload)
        self.assertEqual(duplicate.status_code, 200, duplicate.content.decode())
        repeated = duplicate.json()["data"]
        self.assertEqual(repeated["created"], [])
        self.assertEqual(len(repeated["skipped"]), 2)

    def test_batch_binding_validates_fps_version_and_stream_limit(self):
        base = {"action": "bind_many", "workflow": self.v1.workflow_id, "version": self.v1.pk,
                "streams": [self.binding.stream_id]}
        bad_fps = self.post_api({**base, "fps": 20})
        self.assertEqual(bad_fps.status_code, 400)
        self.assertIn("采样频率", bad_fps.json()["error"])
        other = Workflow.objects.create(name="other workflow", draft={})
        other_version = WorkflowVersion.objects.create(workflow=other, number=1, publisher_id=1, graph=graph(
            [("camera", "frame", {}), ("event", "record", {"kind": "other", "title": "other"})],
            [("camera", "out", "event")]))
        mismatched = self.post_api({**base, "version": other_version.pk})
        self.assertEqual(mismatched.status_code, 400)
        self.assertIn("绑定版本", mismatched.json()["error"])
        too_many = self.post_api({**base, "streams": [self.binding.stream_id] * 65})
        self.assertEqual(too_many.status_code, 400)
        self.assertIn("摄像头", too_many.json()["error"])

    def test_rollout_rejects_malformed_geometry(self):
        from app.workflows.service import rollout

        self.binding.geometry["loading_bay"] = [[0, 0], [0, 0], [1, 1]]
        self.binding.save(update_fields=("geometry",))
        with self.assertRaises(GraphError):
            rollout(self.v1.workflow_id, self.v2.pk)
        self.binding.refresh_from_db()
        self.assertEqual(self.binding.version_id, self.v1.pk)

    def test_binding_can_be_saved_without_any_zone(self):
        from app.workflows.service import put_binding

        binding = put_binding(self.v1.workflow_id, None, self.binding.stream_id, self.v1.pk,
                              "no zone", {}, 2, False)
        self.assertEqual(binding.geometry, {})

    def test_same_workflow_cannot_be_enabled_twice_on_one_camera(self):
        from app.workflows.service import put_binding

        with self.assertRaises(GraphError) as caught:
            put_binding(self.v1.workflow_id, None, self.binding.stream_id, self.v2.pk,
                        "another version", {}, 2, True)
        self.assertIn("已经启用了该流程", str(caught.exception))
        self.assertEqual(WorkflowBinding.objects.filter(
            stream_id=self.binding.stream_id, enabled=True, version__workflow=self.v1.workflow).count(), 1)

    def test_editing_an_existing_binding_does_not_trip_the_duplicate_guard(self):
        from app.workflows.service import put_binding

        changed = put_binding(self.v1.workflow_id, self.binding.pk, self.binding.stream_id, self.v2.pk,
                              "yard", {}, 2, True)
        self.assertEqual(changed.pk, self.binding.pk)
        self.assertEqual(changed.version_id, self.v2.pk)

    def test_binding_stores_parameter_overrides_for_this_camera_only(self):
        from app.workflows.service import put_binding

        west = self.second_camera("camera-tuned", "西门")
        binding = put_binding(self.v1.workflow_id, None, west.pk, self.v1.pk, "tuned",
                              {"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, 2, True, {"min_score": 0.7})
        # 旧的扁平写法按字段名展开到所有使用该字段的节点，存储时归一化为按节点。
        self.assertEqual(binding.overrides, {"detector": {"min_score": 0.7}})
        self.binding.refresh_from_db()
        self.assertEqual(self.binding.overrides, {})

    def test_binding_overrides_are_per_node(self):
        """同一流程内两个节点可以有不同阈值，互不影响。"""
        from app.workflows.service import put_binding

        west = self.second_camera("camera-per-node", "西门")
        binding = put_binding(self.v1.workflow_id, None, west.pk, self.v1.pk, "per-node",
                              {"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, 2, True,
                              {"detector": {"min_score": 0.6}})
        self.assertEqual(binding.overrides, {"detector": {"min_score": 0.6}})

    def test_binding_rejects_an_override_the_graph_does_not_use(self):
        from app.workflows.service import put_binding

        with self.assertRaises(GraphError):
            put_binding(self.v1.workflow_id, None, self.binding.stream_id, self.v1.pk, "bad",
                        {}, 2, True, {"angle": 90})

    def test_binding_saves_notification_channels_on_the_camera(self):
        from app.workflows.service import put_binding

        channel = NotificationChannel.objects.create(
            name="值班群", channel_type="webhook", endpoint="https://example.com/hook", event_types="[]")
        other = NotificationChannel.objects.create(
            name="停用渠道", channel_type="webhook", endpoint="https://example.com/off",
            event_types="[]", state=0)
        binding = put_binding(self.v1.workflow_id, self.binding.pk, self.binding.stream_id, self.v1.pk,
                              "yard", {"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, 2, True, {},
                              [channel.pk, channel.pk])
        self.assertEqual(binding.stream.notification_channel_ids, [channel.pk])
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.notification_channel_ids, [channel.pk])
        with self.assertRaises(GraphError):
            put_binding(self.v1.workflow_id, self.binding.pk, self.binding.stream_id, self.v1.pk,
                        "yard", {"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, 2, True, {},
                        [other.pk])

    def test_binding_without_channel_argument_keeps_existing_camera_channels(self):
        from app.workflows.service import put_binding

        channel = NotificationChannel.objects.create(
            name="保留", channel_type="webhook", endpoint="https://example.com/keep", event_types="[]")
        StreamModel.objects.filter(pk=self.binding.stream_id).update(
            notification_channel_ids=[channel.pk])
        put_binding(self.v1.workflow_id, self.binding.pk, self.binding.stream_id, self.v1.pk,
                    "yard", {"yard": [[0, 0], [1, 0], [1, 1], [0, 1]]}, 2, True, {})
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.notification_channel_ids, [channel.pk])

    def test_zones_can_be_copied_between_bindings(self):
        from app.workflows.service import copy_binding_geometry

        other = WorkflowBinding.objects.create(stream=self.binding.stream, version=self.v1, name="east",
                                               geometry={}, fps=2)
        copied = copy_binding_geometry(self.binding.pk, [other.pk])
        other.refresh_from_db()
        self.assertEqual(copied, [dict(id=other.pk, missing_slots=[], geometry=other.geometry)])
        self.assertEqual(other.geometry["yard"], [[0, 0], [1, 0], [1, 1], [0, 1]])

    def test_deleting_binding_keeps_historical_events(self):
        from django.utils import timezone

        from app.workflows.models import WorkflowEvent
        from app.workflows.service import delete_binding

        event = WorkflowEvent.objects.create(id="evt-delete-1", stream=self.binding.stream, version=self.v1,
                                             binding=self.binding, kind="area", title="历史事件",
                                             occurred_at=timezone.now())

        stream_id = delete_binding(self.binding.pk)

        self.assertEqual(stream_id, self.binding.stream_id)
        self.assertFalse(WorkflowBinding.objects.filter(pk=self.binding.pk).exists())
        event.refresh_from_db()
        self.assertIsNone(event.binding_id)

    def test_deleting_last_binding_clears_camera_desired_state(self):
        from app.workflows.service import delete_binding

        StreamModel.objects.filter(pk=self.binding.stream_id).update(analysis_enabled=1)
        delete_binding(self.binding.pk)
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.analysis_enabled, 0)

    def test_deleting_binding_retries_a_transient_sqlite_lock(self):
        from django.db import OperationalError

        from app.workflows.service import delete_binding

        locked = OperationalError("database is locked")
        with patch("app.workflows.service.sync_stream_analysis_enabled",
                   side_effect=[locked, None]) as sync, patch("app.workflows.service.time.sleep") as sleep:
            stream_id = delete_binding(self.binding.pk)
        self.assertEqual(stream_id, self.binding.stream_id)
        self.assertFalse(WorkflowBinding.objects.filter(pk=self.binding.pk).exists())
        self.assertEqual(sync.call_count, 2)
        sleep.assert_called_once()

    def test_legacy_zone_keeps_camera_desired_after_binding_is_deleted(self):
        from app.models import ZoneModel
        from app.workflows.service import delete_binding

        ZoneModel.objects.create(stream=self.binding.stream, name="legacy", coordinates="[]", state=1)
        StreamModel.objects.filter(pk=self.binding.stream_id).update(analysis_enabled=1)
        delete_binding(self.binding.pk)
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.analysis_enabled, 1)

    def test_legacy_state_sync_keeps_camera_alive_for_workflow_bindings(self):
        from app.views.ControlView import _sync_stream_analysis_enabled

        StreamModel.objects.filter(pk=self.binding.stream_id).update(analysis_enabled=0)
        _sync_stream_analysis_enabled(self.binding.stream_id)
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.analysis_enabled, 1)
        WorkflowBinding.objects.filter(pk=self.binding.pk).update(enabled=False)
        _sync_stream_analysis_enabled(self.binding.stream_id)
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.analysis_enabled, 0)

    def test_archiving_workflow_clears_camera_desired_state(self):
        client = Client()
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        StreamModel.objects.filter(pk=self.binding.stream_id).update(analysis_enabled=1)
        with mock.patch("app.workflows.views._request_camera_reload", return_value=0):
            response = client.post("/workflow/api", {"action": "archive", "id": self.v1.workflow_id},
                                   content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.binding.stream.refresh_from_db()
        self.assertEqual(self.binding.stream.analysis_enabled, 0)

    def test_bulk_delete_bindings_removes_selected_rows_only(self):
        client = Client()
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        other = WorkflowBinding.objects.create(stream=self.binding.stream, version=self.v1, name="east",
                                               geometry={}, fps=2)
        keep = WorkflowBinding.objects.create(stream=self.binding.stream, version=self.v1, name="keep",
                                              geometry={}, fps=2)

        response = client.post("/workflow/api", {"action": "delete_bindings",
                                                 "ids": [self.binding.pk, other.pk]},
                               content_type="application/json")

        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual(response.json()["data"]["deleted"], 2)
        self.assertFalse(WorkflowBinding.objects.filter(pk__in=[self.binding.pk, other.pk]).exists())
        self.assertTrue(WorkflowBinding.objects.filter(pk=keep.pk).exists())

    def test_bulk_delete_bindings_requires_a_selection(self):
        client = Client()
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()

        response = client.post("/workflow/api", {"action": "delete_bindings", "ids": []},
                               content_type="application/json")

        self.assertEqual(response.status_code, 400)

    def test_reload_stream_requests_analysis_reload(self):
        client = Client()
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        with patch("app.analysis.manager.AnalysisManager") as manager:
            manager.return_value.reload_zones.return_value = True
            response = client.post("/workflow/api", {"action": "reload_stream",
                                                     "stream": self.binding.stream_id},
                                   content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertTrue(response.json()["data"]["reload_requested"])
        manager.return_value.reload_zones.assert_called_once_with(self.binding.stream_id)

    def test_binding_api_reports_stale_version_for_the_camera(self):
        client = Client()
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        Workflow.objects.filter(pk=self.v1.workflow_id).update(active_version=self.v2)

        response = client.get("/workflow/api", {"action": "binding", "stream": self.binding.stream_id})

        self.assertEqual(response.status_code, 200, response.content.decode())
        row = response.json()["data"][0]
        self.assertTrue(row["behind"])
        self.assertEqual((row["version_number"], row["latest_number"]), (1, 2))
        self.assertEqual(row["workflow_name"], "rollout workflow")

        boot = client.get("/workflow/api", {"action": "bootstrap"})
        workflow = next(item for item in boot.json()["data"]["workflows"] if item["id"] == self.v1.workflow_id)
        self.assertEqual(workflow["binding_versions"], [{"number": 1, "count": 1}])

    def test_overview_lists_missing_slots_and_the_api_copies_zones_between_cameras(self):
        client = Client()
        session = client.session
        session["user"] = {"id": 1, "is_staff": True}
        session.save()
        east = StreamModel.objects.create(user_id=1, sort=0, code="camera-east", app="live", name="camera-east",
            pull_stream_url="rtsp://127.0.0.1/east", pull_stream_type=1, pull_stream_transfer_mode=0,
            pull_stream_port=554, nickname="西门", remark="", forward_state=1, camera_device_id="camera-east")
        other = WorkflowBinding.objects.create(stream=east, version=self.v1, name="east gate", geometry={}, fps=2)

        data = client.get("/workflow/api", {"action": "overview"}).json()["data"]
        rows = data["bindings"]
        row = next(item for item in rows if item["id"] == other.pk)
        self.assertEqual(row["missing_slots"], ["yard"])
        cameras = {item["stream_id"]: item for item in data["cameras"]}
        self.assertEqual(data["camera_total"], StreamModel.objects.count())
        self.assertEqual(cameras[self.binding.stream_id]["enabled"], 1)
        self.assertEqual(cameras[self.binding.stream_id]["missing"], 0)
        self.assertEqual(cameras[east.pk]["enabled"], 1)
        self.assertEqual(cameras[east.pk]["missing"], 1)
        self.assertEqual(cameras[east.pk]["workflows"], ["rollout workflow"])

        response = client.post("/workflow/api", {"action": "copy_geometry", "source": self.binding.pk,
                                                 "targets": [other.pk]}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content.decode())
        other.refresh_from_db()
        self.assertEqual(other.geometry["yard"], [[0, 0], [1, 0], [1, 1], [0, 1]])


class WorkflowTrainingDataTests(DatabaseTestCase):
    def setUp(self):
        workflow = Workflow.objects.create(name="dataset workflow", draft={})
        self.version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)
        stream = StreamModel.objects.create(user_id=1, sort=0, code="camera-data", app="live", name="camera-data",
            pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1, pull_stream_transfer_mode=0,
            pull_stream_port=554, nickname="样本相机", remark="", forward_state=1, camera_device_id="camera-data")
        self.dataset = WorkflowDataset.objects.create(name="people", labels=["person", "box"])
        self.asset = WorkflowAsset.objects.create(stream=stream, path="assets/sample.jpg", width=100, height=100,
            size=8, captured_at=datetime(2026, 11, 26, 9))

    def create_sample(self, ident, annotations):
        asset = WorkflowAsset.objects.create(stream=self.asset.stream, path=f"assets/{ident}.jpg", width=100,
            height=100, size=8, captured_at=datetime(2026, 11, 26, 9))
        return WorkflowSample.objects.create(id=ident * 32, dataset=self.dataset, version=self.version,
            asset=asset, annotations=annotations, status="accepted")

    def test_annotations_must_use_dataset_labels_and_valid_boxes(self):
        from app.workflows.views import _update_sample

        sample = self.create_sample("a", [])
        with self.assertRaises(GraphError):
            _update_sample({"id": sample.pk, "revision": 1, "status": "accepted",
                            "annotations": [{"label": "forklift", "box": [0, 0, 1, 1]}]}, 1)
        self.assertEqual(WorkflowSample.objects.get(pk=sample.pk).revision, 1)

    def test_dataset_snapshot_freezes_sample_revisions_and_yolo_names(self):
        from io import BytesIO
        from zipfile import ZipFile
        from app.workflows.views import _snapshot_dataset, export_file

        samples = [self.create_sample(chr(97 + index), [{"label": "person", "box": [0.1, 0.2, 0.8, 0.9]}])
                   for index in range(2)]
        result = _snapshot_dataset({"dataset": self.dataset.pk})
        version = WorkflowDatasetVersion.objects.get(pk=result["id"])
        self.assertEqual(set(version.items.values_list("sample_revision", flat=True)), {1})
        self.assertEqual(len(version.items.all()), 2)
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            image_paths = {}
            for item in version.items.all():
                image_path = Path(directory) / f"{item.asset_id}.jpg"
                image_path.write_bytes(b"jpeg")
                image_paths[str(item.asset_id)] = image_path
            request = RequestFactory().get("/workflow/dataset/%s" % version.pk)
            request.session = {"user": {"id": 7, "is_superuser": True, "is_staff": True}}
            with patch("app.workflows.views.g_session_key_user", "user"):
                with patch("app.workflows.views.image_path", side_effect=lambda asset_id: image_paths[str(asset_id)]):
                    response = export_file(request, version.pk)
            with ZipFile(BytesIO(b"".join(response.streaming_content))) as archive:
                yaml = archive.read("data.yaml").decode()
                self.assertIn('  0: "person"', yaml)
                self.assertEqual(len(version.items.all()), 2)

    def test_sample_query_reports_page_size_stats_and_dataset_versions(self):
        from app.workflows.models import WorkflowDatasetItem
        from app.workflows.views import _samples

        accepted = self.create_sample("a", [{"label": "person", "box": [0.1, 0.2, 0.8, 0.9]}])
        pending = self.create_sample("b", [])
        pending.status = "pending"
        pending.save(update_fields=("status",))
        version = WorkflowDatasetVersion.objects.create(dataset=self.dataset, number=1, labels=self.dataset.labels)
        WorkflowDatasetItem.objects.create(version=version, asset=accepted.asset, annotations=accepted.annotations,
                                           split="train", sample_id=accepted.pk, sample_revision=accepted.revision)
        result = _samples({"dataset": str(self.dataset.pk), "page": "1"})
        self.assertEqual(result["page_size"], 48)
        self.assertEqual(result["stats"]["accepted"], 1)
        self.assertEqual(result["stats"]["pending"], 1)
        self.assertEqual(result["stats"]["total"], 2)
        self.assertEqual(result["stats"]["with_objects"], 1)
        self.assertEqual(result["stats"]["negative"], 1)
        self.assertEqual(result["stats"]["datasets"], 1)
        self.assertTrue(result["dataset_path"].endswith(f"{self.dataset.pk}-people"))
        self.assertEqual(result["versions"][0]["number"], 1)
        self.assertEqual(result["versions"][0]["items"], 1)
        self.assertTrue(result["versions"][0]["download"].endswith(f"/{version.pk}"))

    def test_detection_boxes_become_yolo_labels_without_manual_drawing(self):
        from app.workflows.datasets import annotations_from_objects, yolo_lines

        rows = annotations_from_objects([
            {"label": "person", "box": [10, 20, 50, 80], "score": 0.91},
            {"label": "person", "box": [10, 20, 50, 80], "score": 0.88},
            {"label": "", "box": [1, 1, 2, 2]},
            {"label": "car", "box": [50, 50, 50, 60]},
        ], 100, 100)
        self.assertEqual(rows, [{"label": "person", "box": [0.1, 0.2, 0.5, 0.8], "score": 0.91}])
        self.assertEqual(yolo_lines(rows, ["person"]), ["0 0.300000 0.500000 0.400000 0.600000"])

    def test_sample_files_are_written_to_dataset_directory(self):
        from io import BytesIO
        from zipfile import ZipFile

        from app.workflows.datasets import archive_dataset, materialize_sample

        sample = self.create_sample("m", [{"label": "person", "box": [0.1, 0.2, 0.5, 0.8], "score": 0.9}])
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": directory}):
            stored = materialize_sample(sample, b"jpeg-bytes")
            root = Path(directory) / "datasets" / f"{self.dataset.pk}-people"
            self.assertTrue((root / stored["image"]).is_file())
            self.assertEqual((root / stored["labels"]).read_text().strip(),
                             "0 0.300000 0.500000 0.400000 0.600000")
            metadata = json.loads((root / stored["metadata"]).read_text())
            self.assertEqual(metadata["camera"]["nickname"], "样本相机")
            self.assertEqual(metadata["annotations"][0]["label"], "person")
            self.assertIn('  0: "person"', (root / "data.yaml").read_text())
            with ZipFile(BytesIO(archive_dataset(self.dataset).read())) as archive:
                self.assertEqual(set(archive.namelist()), {
                    "data.yaml", stored["image"], stored["labels"], stored["metadata"],
                })

    def test_alarm_management_serves_workflow_owned_evidence(self):
        from django.test import Client
        from django.utils import timezone
        from app.models import AlarmModel

        with TemporaryDirectory() as directory:
            image = Path(directory) / "images" / "aa" / "evidence.jpg"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"workflow-jpeg")
            asset = WorkflowAsset.objects.create(stream=self.asset.stream, path="images/aa/evidence.jpg",
                                                 width=100, height=100, size=14,
                                                 captured_at=datetime(2026, 11, 26, 9))
            alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_type="entered_zone",
                                              evidence_status="ready",
                                              metadata=json.dumps({"workflow_asset_id": str(asset.pk)}))
            client = Client()
            session = client.session
            session["user"] = {"id": 1, "is_staff": True}
            session.save()
            with patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": directory}):
                response = client.get("/alarm/openEvidence?id=%d" % alarm.pk)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"workflow-jpeg")


class WorkflowAnnotationTests(TestCase):
    def test_boxes_regions_and_lines_are_drawn_without_touching_the_source(self):
        from app.workflows.annotation import annotate_image

        image = np.full((100, 200, 3), 255, dtype=np.uint8)
        result = annotate_image(
            image,
            [{"box": [20, 20, 80, 60], "label": "person", "score": 0.9}],
            [[[0.1, 0.1], [0.6, 0.1], [0.6, 0.7], [0.1, 0.7]]],
            [[[0.2, 0.3], [0.8, 0.3]]],
        )
        self.assertEqual(result.shape, image.shape)
        self.assertTrue((image == 255).all())
        self.assertFalse(np.array_equal(result, image))
        self.assertTrue((result[20, 20] != 255).any())

    def test_annotated_vlm_image_accepts_cjk_labels_and_crops(self):
        from types import SimpleNamespace

        import cv2

        from app.workflows.adapter import Adapter

        image = np.full((100, 200, 3), 255, dtype=np.uint8)
        adapter = SimpleNamespace(
            image=image,
            raw_image=b"raw",
            evaluator=SimpleNamespace(_shapes=lambda name: [[[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]]),
        )
        packet = SimpleNamespace(data={
            "objects": [{"box": [20, 20, 80, 60], "label": "人", "score": 0.9}],
            "presence": {"region": "zone"},
            "fact": {"line": "tripwire"},
        }, crop=(10, 10, 110, 90))
        payload = Adapter._annotated_image(adapter, packet, crop=True)
        decoded = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape[:2], (80, 100))
        self.assertFalse((decoded == 255).all())


class WorkflowTrialUploadTests(DatabaseTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.workflow = Workflow.objects.create(name="trial upload", draft={})
        graph_value = graph([("camera", "frame", {}), ("record", "record", {"kind": "seen", "title": "seen"})],
                            [("camera", "out", "record")])
        self.version = WorkflowVersion.objects.create(workflow=self.workflow, number=1, graph=graph_value,
                                                      publisher_id=1)
        Workflow.objects.filter(pk=self.workflow.pk).update(active_version=self.version)

    def test_upload_is_limited_to_authorized_staff(self):
        from app.workflows.views import trial_upload

        user_request = self.factory.post("/workflow/trial", {"workflow": self.workflow.pk,
            "video": SimpleUploadedFile("clip.mp4", b"not-video", content_type="video/mp4")})
        user_request.session = {"user": {"id": 7, "is_superuser": False, "is_staff": False}}
        with patch("app.workflows.views.g_session_key_user", "user"):
            self.assertEqual(trial_upload(user_request).status_code, 403)

    def test_upload_stores_video_outside_json_request_limit(self):
        from app.workflows.views import trial_upload
        from app.workflows.models import WorkflowTrial

        video = SimpleUploadedFile("clip.mp4", b"test video payload", content_type="video/mp4")
        request = self.factory.post("/workflow/trial", {"workflow": str(self.workflow.pk), "fps": "1",
            "geometry": "{}", "video": video})
        request.session = {"user": {"id": 7, "is_superuser": False, "is_staff": True}}
        request._dont_enforce_csrf_checks = True
        with patch("app.workflows.views.g_session_key_user", "user"):
            with patch("app.workflows.views.trial_path") as path_for:
                from tempfile import TemporaryDirectory
                from pathlib import Path

                with TemporaryDirectory() as directory:
                    path_for.return_value = Path(directory) / "trial.mp4"
                    result = trial_upload(request)
                    self.assertTrue(path_for.return_value.is_file())
        self.assertEqual(result.status_code, 200, result.content.decode())
        self.assertEqual(WorkflowTrial.objects.count(), 1)


class WorkflowReliabilityTests(DatabaseTestCase):
    def setUp(self):
        self.stream = StreamModel.objects.create(user_id=1, sort=0, code="camera-reliability", app="live",
            name="camera-reliability", pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, nickname="西门", remark="", forward_state=1,
            camera_device_id="camera-reliability")
        workflow = Workflow.objects.create(name="reliability workflow", draft={})
        self.version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)
        self.binding = WorkflowBinding.objects.create(stream=self.stream, version=self.version, name="reliability",
                                                       geometry={}, fps=1)

    def test_fact_count_wins_over_static_objects_and_does_not_double_count(self):
        from types import SimpleNamespace
        from app.workflows.adapter import Adapter
        from app.workflows.engine import Packet
        from app.workflows.models import WorkflowCountBucket

        adapter = Adapter.__new__(Adapter)
        adapter.payload = {"at": datetime(2026, 11, 27, 9).timestamp()}
        adapter.job = SimpleNamespace(id="job-reliability", payload=adapter.payload)
        adapter.stream, adapter.binding, adapter.version = self.stream, self.binding, self.version
        config = {"metric": "vehicles", "labels": ["car"], "direction": "forward", "period": "day",
                  "once": False, "forward": 0, "reverse": 0}
        parked = [{"label": "car", "track_id": f"parked-{index}"} for index in range(5)]
        for track in ("t-1", "t-2"):
            packet = Packet("tracks", f"frame-{track}", data={
                "fact": {"label": "car", "track_id": track, "direction": "forward"}, "objects": parked})
            result = adapter.count("vehicle_counter", config, packet)
            self.assertEqual(result["out"][0].data["count"]["total"], 1)
        bucket = WorkflowCountBucket.objects.get(counter="vehicle_counter")
        self.assertEqual(bucket.total, 2)

    def test_count_threshold_fires_once_when_existing_bucket_crosses(self):
        from types import SimpleNamespace
        from app.workflows.adapter import Adapter
        from app.workflows.engine import Packet
        from app.workflows.models import WorkflowCountBucket

        adapter = Adapter.__new__(Adapter)
        adapter.payload = {"at": datetime(2026, 11, 27, 9).timestamp()}
        adapter.job = SimpleNamespace(id="job-threshold", payload=adapter.payload)
        adapter.stream, adapter.binding, adapter.version = self.stream, self.binding, self.version
        config = {"metric": "vehicles", "labels": ["car"], "direction": "forward", "period": "day",
                  "once": False, "forward": 2, "reverse": 0}

        def packet(track):
            return Packet("tracks", f"frame-{track}", data={
                "fact": {"label": "car", "track_id": track, "direction": "forward"}, "objects": []})

        first = adapter.count("vehicle_counter", config, packet("t-1"))
        self.assertNotIn("threshold", first)
        second = adapter.count("vehicle_counter", config, packet("t-2"))
        self.assertIn("threshold", second)
        third = adapter.count("vehicle_counter", config, packet("t-3"))
        self.assertNotIn("threshold", third)
        self.assertEqual(WorkflowCountBucket.objects.get(counter="vehicle_counter").total, 3)

    def test_transient_vlm_failure_is_retryable_but_business_failure_is_not(self):
        from app.models import LLMModel
        from app.workflows.adapter import Adapter, RetryableExternal
        from app.workflows.engine import Packet
        from app.workflows.service import vlm_signature

        model = LLMModel.objects.create(user_id=1, sort=0, code="llm-reliability", name="复核模型",
                                        model_name="vision-test", api_url="http://127.0.0.1:9999",
                                        api_key="test", timeout=10)
        adapter = Adapter.__new__(Adapter)
        adapter.payload = {"vlms": {str(model.pk): vlm_signature(model)}}
        adapter.image_for = lambda *_: b"jpeg"
        packet = Packet("image", "frame")
        config = {"model": model.pk, "prompt": "判断是否吸烟", "mode": "judge", "image": "input",
                  "fields_out": [], "scenes": [{"key": "smoking", "prompt": "是否吸烟？"}]}

        with patch("app.workflows.adapter.analyze_vision", side_effect=TimeoutError("provider timeout")):
            with self.assertRaises(RetryableExternal):
                Adapter.vlm(adapter, "vision", config, packet)

        with patch("app.workflows.adapter.analyze_vision", side_effect=ValueError("bad business payload")):
            result = Adapter.vlm(adapter, "vision", config, packet)
        self.assertEqual(result["error"][0].data["error"]["reason"], "ValueError")

    def test_infer_many_deduplicates_identical_profiles_and_reports_failures(self):
        from unittest.mock import Mock
        from app.workflows.adapter import Adapter

        spec = {"model_file": "yolo11n.pt", "labels": ["person"], "input_width": 640, "input_height": 640}
        adapter = Adapter.__new__(Adapter)
        adapter.infer = Mock(return_value={"status": "ok", "detections": []})
        self.assertEqual(len(adapter.infer_many([spec, dict(spec)], None)), 1)
        self.assertEqual(adapter.infer.call_count, 1)
        adapter.infer = Mock(side_effect=RuntimeError("boom"))
        result = adapter.infer_many([spec], None)
        self.assertEqual(list(result.values()), [{"status": "inference_error"}])

    def test_expired_worker_lease_counts_as_an_attempt(self):
        from django.utils import timezone

        from app.workflows.workers import _claim_model

        job = WorkflowJob.objects.create(
            id="l" * 32, stream=self.stream, version=self.version, binding=self.binding,
            occurred_at=datetime(2026, 11, 27, 9), payload={}, trace=[],
            status="running", attempts=2, claim="dead-worker", lane="local",
            available_at=timezone.now() - timedelta(seconds=1))
        claimed = _claim_model("local")
        self.assertEqual(claimed.pk, job.pk)
        self.assertEqual(claimed.attempts, 3)
        self.assertEqual(claimed.status, "running")
        self.assertNotEqual(claimed.claim, "dead-worker")

    def test_exhausted_worker_lease_fails_instead_of_retrying_forever(self):
        from django.utils import timezone

        from app.workflows.workers import _claim_model

        job = WorkflowJob.objects.create(
            id="m" * 32, stream=self.stream, version=self.version, binding=self.binding,
            occurred_at=datetime(2026, 11, 27, 9), payload={}, trace=[],
            status="running", attempts=11, claim="dead-worker", lane="local",
            available_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(_claim_model("local"))
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.attempts, 12)
        self.assertEqual(job.error, "worker_lease_expired")


class WorkflowPublishGuardTests(TestCase):
    def test_publish_rejects_empty_detection_labels_and_incomplete_vlm(self):
        from app.workflows.service import publish_problems

        problems = publish_problems({"nodes": [
            {"type": "detect", "config": {"labels": []}},
            {"type": "vlm", "config": {"mode": "judge", "scenes": []}},
            {"type": "vlm", "config": {"mode": "understand", "fields_out": [], "prompt": ""}},
        ]})
        self.assertEqual(len(problems), 3)
        self.assertTrue(any("未选择检测类别" in item for item in problems))
        self.assertTrue(any("没有场景定义" in item for item in problems))
        self.assertTrue(any("没有提示词或提取字段" in item for item in problems))
        self.assertEqual(publish_problems({"nodes": [
            {"type": "vlm", "config": {"mode": "understand", "fields_out": [],
                                       "prompt": "描述画面中发生的事情，不超过 50 字"}},
        ]}), [])
        self.assertEqual(publish_problems({"nodes": [
            {"type": "detect", "config": {"labels": ["person"]}},
            {"type": "vlm", "config": {"mode": "both", "scenes": [{"key": "smoke"}], "fields_out": ["box"]}},
        ]}), [])


class WorkflowConditionTests(TestCase):
    def test_confidence_threshold_splits_auto_alarm_from_review(self):
        from app.workflows.engine import compare

        config = {"path": "vision.scenes.smoking.score", "op": "ge", "value": 0.85}
        self.assertEqual(compare({"vision": {"scenes": {"smoking": {"score": 0.92}}}}, config), "yes")
        self.assertEqual(compare({"vision": {"scenes": {"smoking": {"score": 0.61}}}}, config), "no")
        self.assertEqual(compare({"vision": {"scenes": {"smoking": {}}}}, config), "unknown")


class WorkflowJoinModeTests(DatabaseTestCase):
    def setUp(self):
        workflow = Workflow.objects.create(name="join workflow", draft={})
        self.version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)

    def test_any_join_dispatches_after_the_first_parent_arrives(self):
        from types import SimpleNamespace
        from app.workflows.graph import compile_graph
        from app.workflows.workers import Runner

        value = graph([("camera", "frame", {}),
                       ("vision_a", "vlm", {"model": 1, "prompt": "a"}),
                       ("vision_b", "vlm", {"model": 1, "prompt": "b"}),
                       ("merge", "merge", {"mode": "any"}),
                       ("record", "record", {"kind": "joined", "title": "joined"})],
                      [("camera", "out", "vision_a"), ("camera", "out", "vision_b"),
                       ("vision_a", "out", "merge"), ("vision_b", "out", "merge"),
                       ("merge", "out", "record")])
        compiled = compile_graph(value)
        groups = {node: item for item in compiled.groups for node in item["nodes"]}
        parent, target = groups["vision_a"], groups["merge"]
        self.assertEqual(target["join_mode"], "any")
        job = SimpleNamespace(payload={"frame": "frame-key", "graph": value, "fast_entries": []},
                              binding_id=None, version_id=self.version.pk, asset_id=None, stream_id=None,
                              occurred_at=datetime(2026, 11, 27, 9))
        Runner._handoff_next(job, parent, [dict(source="vision_a", port="out", packets=[])])
        from app.workflows.engine import stable_id
        next_job = WorkflowJob.objects.get(pk=stable_id("frame-key", None, self.version.pk, target["id"]))
        self.assertEqual(next_job.status, "queued")


class WorkflowRetentionTests(DatabaseTestCase):
    def test_expired_jobs_events_and_orphan_assets_are_removed(self):
        from datetime import timedelta
        from app.workflows.models import (WorkflowAsset, WorkflowBinding, WorkflowCount, WorkflowCoverage,
                                          WorkflowEvent, WorkflowReport)
        from app.workflows.retention import purge_expired

        workflow = Workflow.objects.create(name="retention workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)
        stream = StreamModel.objects.create(user_id=1, sort=0, code="camera-retention", app="live",
            name="camera-retention", pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, nickname="保留测试", remark="", forward_state=1,
            camera_device_id="camera-retention")
        binding = WorkflowBinding.objects.create(stream=stream, version=version, name="retention", geometry={}, fps=1)
        asset = WorkflowAsset.objects.create(stream=None, path="assets/retention-test.jpg", width=10, height=10,
                                             size=10, captured_at=datetime(2026, 9, 1))
        old = datetime.now() - timedelta(days=40)
        job = WorkflowJob.objects.create(id="j" * 32, version=version, asset=asset, occurred_at=old,
                                         payload={}, status="done", available_at=old)
        WorkflowJob.objects.filter(pk=job.pk).update(created_at=old)
        WorkflowAsset.objects.filter(pk=asset.pk).update(created_at=old)
        event = WorkflowEvent.objects.create(id="e" * 32, version=version, kind="old", title="old",
                                             status="observed", occurred_at=old, data={})
        WorkflowEvent.objects.filter(pk=event.pk).update(occurred_at=old)
        ancient = datetime.now() - timedelta(days=400)
        count = WorkflowCount.objects.create(id="c" * 32, version=version, binding=binding, counter="legacy",
                                             metric="vehicles", occurred_at=ancient, window=ancient, total=1)
        coverage = WorkflowCoverage.objects.create(binding=binding, version=version, started_at=ancient,
                                                   ended_at=ancient, observed=1)
        report = WorkflowReport.objects.create(key="r" * 32, schedule=None, stream=None, period="daily",
                                               start=ancient, end=ancient, data={})
        WorkflowReport.objects.filter(pk=report.pk).update(created_at=ancient)

        removed = purge_expired()

        self.assertFalse(WorkflowJob.objects.filter(pk=job.pk).exists())
        self.assertFalse(WorkflowEvent.objects.filter(pk=event.pk).exists())
        self.assertFalse(WorkflowAsset.objects.filter(pk=asset.pk).exists())
        self.assertFalse(WorkflowCount.objects.filter(pk=count.pk).exists())
        self.assertFalse(WorkflowCoverage.objects.filter(pk=coverage.pk).exists())
        self.assertFalse(WorkflowReport.objects.filter(pk=report.pk).exists())
        self.assertGreaterEqual(removed["jobs"], 1)


class WorkflowRetentionHttpTests(DatabaseTestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        session = self.client.session
        session["user"] = {"id": 1, "is_staff": True, "is_superuser": True}
        session.save()

    def token(self):
        page = self.client.get("/workflow/editor")
        self.assertEqual(page.status_code, 200)
        return str(page.context["csrf_token"])

    def post(self, payload, token, origin="http://testserver"):
        return self.client.post("/workflow/api", payload, content_type="application/json",
                                headers={"Origin": origin, "X-CSRFToken": token})

    def test_storage_status_tells_operators_what_is_consuming_disk(self):
        from datetime import timedelta
        from app.workflows.models import WorkflowAsset, WorkflowEvent

        workflow = Workflow.objects.create(name="storage workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)
        WorkflowEvent.objects.create(id="s" * 32, version=version, kind="entered_zone", title="旧事件",
                                     status="observed", occurred_at=datetime.now() - timedelta(days=3), data={})
        WorkflowAsset.objects.create(stream=None, path="images/aa/" + "a" * 32 + ".jpg", width=8, height=8,
                                     size=2048, captured_at=datetime.now())

        with TemporaryDirectory() as directory, patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": directory}):
            image = Path(directory) / "images" / "aa"
            image.mkdir(parents=True)
            (image / ("a" * 32 + ".jpg")).write_bytes(b"0" * 10)
            response = self.client.get("/workflow/api?action=retention")

        self.assertEqual(response.status_code, 200, response.content.decode())
        body = response.json()
        self.assertTrue(body["ok"], body)
        data = body["data"]
        self.assertEqual(data["events"], 1)
        self.assertEqual(data["assets"], 1)
        self.assertEqual(data["event_days"], 30)
        self.assertEqual(data["job_hours"], 24)
        self.assertEqual(data["image_bytes"], 10)
        self.assertEqual(data["image_files"], 1)
        self.assertIn("directory", data)

    def test_manual_purge_keeps_fresh_data_and_requires_admin(self):
        from datetime import timedelta
        from app.workflows.models import WorkflowEvent

        workflow = Workflow.objects.create(name="purge workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, graph={}, publisher_id=1)
        old = WorkflowEvent.objects.create(id="o" * 32, version=version, kind="entered_zone", title="过期",
                                           status="observed", occurred_at=datetime.now() - timedelta(days=60), data={})
        fresh = WorkflowEvent.objects.create(id="f" * 32, version=version, kind="entered_zone", title="新",
                                             status="observed", occurred_at=datetime.now(), data={})
        token = self.token()

        with TemporaryDirectory() as directory, patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": directory}):
            response = self.post({"action": "purge_now"}, token)

        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertTrue(response.json()["ok"])
        self.assertFalse(WorkflowEvent.objects.filter(pk=old.pk).exists())
        self.assertTrue(WorkflowEvent.objects.filter(pk=fresh.pk).exists())

        session = self.client.session
        session["user"] = {"id": 2, "is_staff": True, "is_superuser": False}
        session.save()
        denied = self.post({"action": "purge_now"}, token)
        self.assertEqual(denied.status_code, 403, denied.content.decode())

    def test_retention_windows_come_from_saved_configuration(self):
        from app.workflows import retention

        with patch.object(retention, "_config", side_effect=lambda name, default: {
            "workflowEventRetainDays": 7, "workflowJobRetainHours": 6,
        }.get(name, default)):
            status = retention.retention_status()

        self.assertEqual(status["event_days"], 7)
        self.assertEqual(status["job_hours"], 6)


class WorkflowSpoolTests(TestCase):
    def test_spool_quota_includes_evidence_bytes(self):
        from types import SimpleNamespace
        from app.workflows.spool import Spool

        class Encoded:
            nbytes = 900

            @staticmethod
            def tobytes():
                return b"x" * 900

        with TemporaryDirectory() as directory, \
                patch.dict(Spool.LIMITS, {"local": (10, 500)}, clear=False), \
                patch("cv2.imencode", return_value=(True, Encoded())):
            spool = Spool(Path(directory) / "inbound.sqlite3")
            batch = {"key": "with-jpeg", "lane": "local", "stream": 1}
            self.assertFalse(spool.put(batch, np.zeros((4, 4, 3), dtype=np.uint8)))
            with patch.dict(Spool.LIMITS, {"local": (10, 1000 + len(json.dumps(
                    batch, ensure_ascii=False, allow_nan=False).encode()) + 900)}, clear=False):
                self.assertTrue(spool.put(batch, np.zeros((4, 4, 3), dtype=np.uint8)))

    def test_large_evidence_is_recompressed_instead_of_rejected(self):
        import cv2
        from app.workflows.spool import Spool

        with TemporaryDirectory() as directory:
            spool = Spool(Path(directory) / "inbound.sqlite3")
            pixels = np.random.default_rng(7).integers(0, 256, (2160, 3840, 3), dtype=np.uint8)
            batch = {"key": "large", "lane": "local", "stream": 1, "width": 3840, "height": 2160, "at": 0}
            self.assertTrue(spool.put(batch, pixels))
            item = spool.ready("local")
            self.assertIsNotNone(item)
            decoded = cv2.imdecode(np.frombuffer(item[2], np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(decoded.shape[:2], (2160, 3840))
            self.assertLessEqual(len(item[2]), 6 << 20)

    def test_poison_payload_and_retry_limit_move_to_dead_letter(self):
        import sqlite3
        from app.workflows.spool import Spool

        with TemporaryDirectory() as directory:
            spool = Spool(Path(directory) / "inbound.sqlite3")
            self.assertTrue(spool.put({"key": "poison", "lane": "local", "stream": 1}, None))
            with sqlite3.connect(spool.path) as database:
                database.execute("UPDATE inbound SET payload='{' WHERE key='poison'")
            self.assertIsNone(spool.claim("local"))
            self.assertEqual(spool.dead_letter_count("local"), 1)
            self.assertTrue(spool.put({"key": "retried", "lane": "local", "stream": 1}, None))
            with sqlite3.connect(spool.path) as database:
                database.execute("UPDATE inbound SET attempts=5 WHERE key='retried'")
            self.assertIsNone(spool.claim("local"))
            self.assertEqual(spool.dead_letter_count("local"), 2)

    def test_lease_reclaims_count_as_attempts_and_eventually_dead_letter(self):
        import sqlite3
        from app.workflows.spool import Spool

        with TemporaryDirectory() as directory:
            spool = Spool(Path(directory) / "inbound.sqlite3")
            self.assertTrue(spool.put({"key": "lease", "lane": "local", "stream": 1}, None))
            for expected in range(1, Spool.MAX_ATTEMPTS + 1):
                item = spool.claim("local")
                self.assertIsNotNone(item)
                self.assertEqual(item[3], expected)
                with sqlite3.connect(spool.path) as database:
                    database.execute("UPDATE inbound SET available=0 WHERE key='lease'")
            self.assertIsNone(spool.claim("local"))
            self.assertEqual(spool.dead_letter_count("local"), 1)


class WorkflowTenantIsolationTests(DatabaseTestCase):
    """Ordinary accounts only see cameras assigned to them; NULL owners stay staff-only."""

    def setUp(self):
        from app.workflows.models import WorkflowEvent

        def camera(code, user_id):
            return StreamModel.objects.create(user_id=user_id, sort=0, code=code, app="live", name=code,
                pull_stream_url=f"rtsp://127.0.0.1/{code}", pull_stream_type=1, pull_stream_transfer_mode=0,
                pull_stream_port=554, nickname=code, remark="", forward_state=1, camera_device_id=code)

        self.mine = camera("camera-mine", 2)
        self.other = camera("camera-other", 1)
        self.orphan = camera("camera-orphan", 0)
        self.workflow = Workflow.objects.create(name="tenant workflow", draft={})
        self.version = WorkflowVersion.objects.create(
            workflow=self.workflow, number=1, publisher_id=1,
            graph=graph([("camera", "frame", {}), ("event", "record", {"kind": "ok", "title": "ok"})],
                        [("camera", "out", "event")]))
        self.bindings = {stream.pk: WorkflowBinding.objects.create(
            stream=stream, version=self.version, name=f"binding-{stream.pk}", geometry={}, fps=1)
            for stream in (self.mine, self.other, self.orphan)}
        self.assets, self.events = {}, {}
        base = datetime.now().replace(microsecond=0) - timedelta(minutes=10)
        for index, stream in enumerate((self.mine, self.other, self.orphan), start=1):
            asset = WorkflowAsset.objects.create(stream=stream, path=f"assets/tenant-{index}.jpg", width=10,
                                                height=10, size=8, captured_at=base)
            self.assets[stream.pk] = asset
            self.events[stream.pk] = WorkflowEvent.objects.create(
                id=str(index) * 32, stream=stream, version=self.version, binding=self.bindings[stream.pk],
                asset=asset, kind="entered_zone", title=f"event-{index}", severity="warning", status="pending",
                occurred_at=base + timedelta(minutes=index))
        self.dataset = WorkflowDataset.objects.create(name="tenant-dataset", labels=["person"])
        for index, stream in enumerate((self.mine, self.other), start=1):
            WorkflowSample.objects.create(id=str(index) * 32, dataset=self.dataset, version=self.version,
                                          asset=self.assets[stream.pk], status="pending")
        self.dataset_version = WorkflowDatasetVersion.objects.create(dataset=self.dataset, number=1,
                                                                     labels=["person"])
        from app.workflows.models import WorkflowDatasetItem
        for stream in (self.mine, self.other):
            WorkflowDatasetItem.objects.create(version=self.dataset_version, asset=self.assets[stream.pk],
                                               annotations=[], split="train")
        self.mine_schedule = WorkflowReportSchedule.objects.create(name="mine report", stream=self.mine,
                                                                   period="daily", hour=8)
        WorkflowReportSchedule.objects.create(name="other report", stream=self.other, period="daily", hour=8)
        WorkflowReportSchedule.objects.create(name="all cameras", stream=None, period="daily", hour=8)

    def client_for(self, user):
        client = Client()
        session = client.session
        session["user"] = user
        session.save()
        return client

    def test_events_overview_and_bootstrap_only_show_owned_cameras(self):
        client = self.client_for({"id": 2, "is_staff": False})

        events = client.get("/workflow/api", {"action": "events"}).json()["data"]
        self.assertEqual(events["total"], 1)
        self.assertEqual(events["rows"][0]["stream_id"], self.mine.pk)

        overview = client.get("/workflow/api", {"action": "overview"}).json()["data"]
        self.assertEqual([row["stream_id"] for row in overview["bindings"]], [self.mine.pk])
        self.assertEqual(overview["camera_total"], 1)
        self.assertEqual([row["stream_id"] for row in overview["cameras"]], [self.mine.pk])

        boot = client.get("/workflow/api", {"action": "bootstrap"}).json()["data"]
        self.assertEqual([row["id"] for row in boot["resources"]["cameras"]], [self.mine.pk])
        self.assertEqual([row["id"] for row in boot["workflows"]], [self.workflow.pk])
        self.assertFalse(boot["can_edit"])

        listing = client.get("/workflow/api", {"action": "workflows"}).json()["data"]
        self.assertEqual(listing["stats"]["workflows"], 1)
        self.assertEqual(listing["stats"]["bindings"], 1)

    def test_foreign_camera_and_asset_requests_are_rejected(self):
        client = self.client_for({"id": 2, "is_staff": False})

        self.assertEqual(client.get("/workflow/api", {
            "action": "binding", "stream": self.other.pk}).status_code, 400)
        self.assertEqual(client.get("/workflow/api", {
            "action": "status", "stream": self.other.pk}).status_code, 400)
        self.assertEqual(client.get("/workflow/api", {"action": "agent", "q": "今天有没有违规事件",
                                                      "stream": self.other.pk}).status_code, 400)
        self.assertEqual(client.get(f"/workflow/image/{self.assets[self.other.pk].pk}").status_code, 404)
        self.assertEqual(client.get(f"/workflow/image/{self.assets[self.other.pk].pk}",
                                    {"annotate": "1"}).status_code, 404)

    def test_event_rows_expose_annotated_image_url(self):
        client = self.client_for({"id": 2, "is_staff": False})

        row = client.get("/workflow/api", {"action": "events"}).json()["data"]["rows"][0]
        self.assertEqual(row["image"], f"/workflow/image/{row['asset_id']}")
        self.assertEqual(row["image_annotated"], f"/workflow/image/{row['asset_id']}?annotate=1")

    def test_annotated_evidence_draws_detection_boxes_and_region(self):
        import cv2
        from app.workflows.resources import image_path

        with TemporaryDirectory() as directory, patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": directory}):
            asset = self.assets[self.mine.pk]
            path = image_path(asset.pk)
            path.parent.mkdir(parents=True, exist_ok=True)
            ok, encoded = cv2.imencode(".jpg", np.full((64, 96, 3), 180, dtype=np.uint8))
            self.assertTrue(ok)
            original = encoded.tobytes()
            path.write_bytes(original)
            event = self.events[self.mine.pk]
            event.data = {"objects": [{"label": "person", "score": 0.93, "box": [10, 12, 40, 52]}],
                          "fact": {"region": "zone"}}
            event.save(update_fields=["data"])
            binding = self.bindings[self.mine.pk]
            binding.geometry = {"zone": [[0.1, 0.1], [0.8, 0.1], [0.8, 0.8], [0.1, 0.8]]}
            binding.save(update_fields=["geometry"])
            client = self.client_for({"id": 2, "is_staff": False})

            response = client.get(f"/workflow/image/{asset.pk}", {"annotate": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/jpeg")
            payload = response.content
            self.assertNotEqual(payload, original)
            self.assertIsNotNone(cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR))

            binding.geometry = {}
            binding.save(update_fields=["geometry"])
            event.data = {"fact": {"region": "zone"}}
            event.save(update_fields=["data"])
            response = client.get(f"/workflow/image/{asset.pk}", {"annotate": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), original)

            # 只有检测框、没有区域时也应输出识别图。
            event.data = {"objects": [{"label": "person", "score": 0.93, "box": [10, 12, 40, 52]}]}
            event.save(update_fields=["data"])
            response = client.get(f"/workflow/image/{asset.pk}", {"annotate": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertNotEqual(response.content, original)

            binding.geometry = {"zone": [[0.1, 0.1], [0.9, 0.9]]}
            binding.save(update_fields=["geometry"])
            response = client.get(f"/workflow/image/{asset.pk}", {"annotate": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/jpeg")
            self.assertNotEqual(response.content, original)

    def test_annotated_evidence_falls_back_without_event(self):
        import cv2
        from app.workflows.resources import image_path

        with TemporaryDirectory() as directory, patch.dict("os.environ", {"CHAOXI_WORKFLOW_DIR": directory}):
            asset = WorkflowAsset.objects.create(stream=self.mine, path="images/fallback.jpg", width=8,
                                                 height=8, size=4, captured_at=datetime(2026, 11, 27, 10))
            path = image_path(asset.pk)
            path.parent.mkdir(parents=True, exist_ok=True)
            ok, encoded = cv2.imencode(".jpg", np.full((8, 8, 3), 120, dtype=np.uint8))
            self.assertTrue(ok)
            original = encoded.tobytes()
            path.write_bytes(original)
            client = self.client_for({"id": 2, "is_staff": False})

            response = client.get(f"/workflow/image/{asset.pk}", {"annotate": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/jpeg")
            self.assertEqual(b"".join(response.streaming_content), original)

    def test_writes_cannot_reach_another_accounts_camera(self):
        client = self.client_for({"id": 2, "is_staff": True})

        bind = client.post("/workflow/api", {
            "action": "bind", "workflow": self.workflow.pk, "stream": self.other.pk,
            "version": self.version.pk, "name": "intrusion", "geometry": {}, "fps": 1,
        }, content_type="application/json")
        self.assertEqual(bind.status_code, 403)

        delete = client.post("/workflow/api", {
            "action": "delete_binding", "id": self.bindings[self.other.pk].pk,
        }, content_type="application/json")
        self.assertEqual(delete.status_code, 403)
        self.assertTrue(WorkflowBinding.objects.filter(pk=self.bindings[self.other.pk].pk).exists())

        review = client.post("/workflow/api", {
            "action": "review_event", "id": self.events[self.other.pk].pk, "status": "confirmed",
        }, content_type="application/json")
        self.assertEqual(review.status_code, 403)

        own = client.post("/workflow/api", {
            "action": "review_event", "id": self.events[self.mine.pk].pk, "status": "confirmed",
        }, content_type="application/json")
        self.assertEqual(own.status_code, 200, own.content.decode())

    def test_agent_samples_and_reports_stay_inside_the_account(self):
        client = self.client_for({"id": 2, "is_staff": False})

        answer = client.get("/workflow/api", {"action": "agent", "q": "今天有没有违规事件"}).json()["data"]
        self.assertEqual(answer["sources"]["events"], 1)
        self.assertEqual([row["camera"] for row in answer["records"]], ["camera-mine"])
        self.assertIn("1", answer["answer"])

        samples = client.get("/workflow/api", {"action": "samples"}).json()["data"]
        self.assertEqual(samples["total"], 1)
        self.assertTrue(samples["rows"][0]["image"].endswith(str(self.assets[self.mine.pk].pk)))

        reports = client.get("/workflow/api", {"action": "reports"}).json()["data"]
        self.assertEqual([row["name"] for row in reports["schedules"]], ["mine report"])

        self.assertEqual(client.get(f"/workflow/dataset/{self.dataset_version.pk}").status_code, 404)

    def test_admin_still_sees_every_camera(self):
        client = self.client_for({"id": 1, "is_staff": True, "is_superuser": True})
        events = client.get("/workflow/api", {"action": "events"}).json()["data"]
        self.assertEqual(events["total"], 3)
        overview = client.get("/workflow/api", {"action": "overview"}).json()["data"]
        self.assertEqual(overview["camera_total"], 3)
        boot = client.get("/workflow/api", {"action": "bootstrap"}).json()["data"]
        self.assertEqual(len(boot["resources"]["cameras"]), 3)
        self.assertTrue(boot["can_edit"])
        self.assertEqual(client.get(f"/workflow/dataset/{self.dataset_version.pk}").status_code, 200)


class WorkflowEvidenceAnnotationTests(DatabaseTestCase):
    """Push channels only render ``evidence_url``; it must already carry boxes."""

    def setUp(self):
        from django.utils import timezone

        self.now = timezone.now()
        self.stream = StreamModel.objects.create(
            user_id=1, sort=0, code="camera-evidence", app="live", name="camera-evidence",
            pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1, pull_stream_transfer_mode=0,
            pull_stream_port=554, nickname="证据测试", remark="", forward_state=1,
            camera_device_id="camera-evidence")

    def _asset(self):
        import cv2
        from uuid import uuid4

        from app.workflows.models import WorkflowAsset
        from app.workflows.resources import atomic_file, image_path, root

        asset_id = uuid4()
        ok, buffer = cv2.imencode(".jpg", np.full((120, 200, 3), 255, np.uint8))
        self.assertTrue(ok)
        path = image_path(asset_id)
        atomic_file(path, lambda handle: handle.write(buffer.tobytes()))
        return WorkflowAsset.objects.create(
            id=asset_id, stream=self.stream, path=str(path.relative_to(root())),
            width=200, height=120, size=len(buffer.tobytes()), captured_at=self.now)

    def test_evidence_image_has_detection_boxes_drawn(self):
        import cv2

        from app.workflows.annotation import annotated_event_bytes
        from app.workflows.models import WorkflowEvent, WorkflowVersion

        asset = self._asset()
        workflow = Workflow.objects.create(name="evidence workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, publisher_id=1, graph=graph(
            [("camera", "frame", {}), ("event", "record", {"kind": "x", "title": "x"})],
            [("camera", "out", "event")]))
        binding = WorkflowBinding.objects.create(stream=self.stream, version=version, name="evidence",
                                                 geometry={}, fps=2)
        event = WorkflowEvent.objects.create(
            id="evt-evidence-1", stream=self.stream, version=version, binding=binding, asset=asset,
            kind="x", title="x", occurred_at=self.now,
            data={"objects": [{"box": [20, 20, 120, 100], "label": "person", "score": 0.91}]})

        payload = annotated_event_bytes(asset, event)

        self.assertTrue(payload)
        pixels = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(pixels.shape[:2], (120, 200))
        self.assertLess(int(pixels[20:22, 20:120].min()), 200)
        self.assertGreater(int(pixels[0:5, 0:5].min()), 230)

    def test_events_without_boxes_or_region_keep_the_original_photo(self):
        from app.workflows.annotation import annotated_event_bytes
        from app.workflows.models import WorkflowEvent, WorkflowVersion

        asset = self._asset()
        workflow = Workflow.objects.create(name="plain workflow", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, publisher_id=1, graph=graph(
            [("camera", "frame", {}), ("event", "record", {"kind": "x", "title": "x"})],
            [("camera", "out", "event")]))
        event = WorkflowEvent.objects.create(
            id="evt-evidence-plain", stream=self.stream, version=version, asset=asset,
            kind="x", title="x", occurred_at=self.now, data={})

        self.assertIsNone(annotated_event_bytes(asset, event))

    def test_public_alarm_evidence_serves_the_annotated_copy_and_caches_it(self):
        import cv2

        from app.models import AlarmModel
        from app.views.AnalysisView import _annotated_alarm_evidence
        from app.workflows.annotation import evidence_cache_path
        from app.workflows.models import WorkflowEvent, WorkflowVersion

        asset = self._asset()
        workflow = Workflow.objects.create(name="alarm evidence", draft={})
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, publisher_id=1, graph=graph(
            [("camera", "frame", {}), ("event", "record", {"kind": "x", "title": "x"})],
            [("camera", "out", "event")]))
        alarm = AlarmModel.objects.create(
            stream=self.stream, timestamp=self.now, event_type="entered_zone", evidence_status="ready")
        WorkflowEvent.objects.create(
            id="evt-evidence-alarm", stream=self.stream, version=version, alarm=alarm, asset=asset,
            kind="x", title="x", occurred_at=self.now,
            data={"objects": [{"box": [30, 30, 150, 110], "label": "person", "score": 0.8}]})

        payload = _annotated_alarm_evidence(alarm)

        self.assertTrue(payload)
        pixels = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertLess(int(pixels[30:32, 30:150].min()), 200)
        self.assertTrue(evidence_cache_path(asset.pk).is_file())
