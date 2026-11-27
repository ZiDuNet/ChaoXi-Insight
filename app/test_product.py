import base64
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from django.test import RequestFactory, TestCase as DatabaseTestCase
from django.utils import timezone

from app.models import (
    AlgorithmModel, AlarmModel, BizAlgorithmModel, CameraGroup, ModelRevision,
    NotificationChannel, NotificationDelivery, RecordingModel, StreamModel, ZoneModel,
)


def create_stream(**overrides):
    values = {
        "user_id": 1,
        "sort": 0,
        "code": "camera-test",
        "app": "live",
        "name": "camera-test",
        "pull_stream_url": "rtsp://127.0.0.1/live",
        "pull_stream_type": 1,
        "pull_stream_transfer_mode": 0,
        "pull_stream_port": 554,
        "nickname": "测试摄像头",
        "remark": "",
        "forward_state": 1,
        "camera_device_id": "camera-test",
    }
    values.update(overrides)
    return StreamModel.objects.create(**values)


class NotificationRoutingTests(DatabaseTestCase):
    def setUp(self):
        self.group = CameraGroup.objects.create(name="东门")
        self.stream = create_stream(camera_group=self.group)
        self.global_channel = NotificationChannel.objects.create(
            name="全局", channel_type="webhook", endpoint="https://example.com/global",
            event_types="[]",
        )
        self.group_channel = NotificationChannel.objects.create(
            name="东门告警", channel_type="webhook", endpoint="https://example.com/group",
            camera_group=self.group, event_types=json.dumps(["entered_zone"]),
        )
        self.other_event_channel = NotificationChannel.objects.create(
            name="东门滞留", channel_type="webhook", endpoint="https://example.com/other",
            camera_group=self.group, event_types=json.dumps(["loiter"]),
        )
        self.disabled_channel = NotificationChannel.objects.create(
            name="停用", channel_type="webhook", endpoint="https://example.com/disabled",
            state=0, event_types="[]",
        )

    def test_channel_matching_respects_group_event_type_and_state(self):
        from app.services.notification_service import matching_channels

        alarm = AlarmModel.objects.create(
            stream=self.stream, timestamp=timezone.now(), event_type="entered_zone",
        )
        matched = {channel.pk for channel in matching_channels(alarm)}
        self.assertEqual(matched, {self.global_channel.pk, self.group_channel.pk})

    def test_camera_selected_channels_override_global_and_group_routing(self):
        from app.services.notification_service import matching_channels

        camera_channel = NotificationChannel.objects.create(
            name="值班群", channel_type="webhook", endpoint="https://example.com/camera",
            event_types=json.dumps(["entered_zone"]),
        )
        StreamModel.objects.filter(pk=self.stream.pk).update(
            notification_channel_ids=[camera_channel.pk, self.disabled_channel.pk])
        alarm = AlarmModel.objects.create(
            stream=StreamModel.objects.get(pk=self.stream.pk), timestamp=timezone.now(),
            event_type="entered_zone",
        )
        matched = {channel.pk for channel in matching_channels(alarm)}
        self.assertEqual(matched, {camera_channel.pk})

    def test_empty_camera_selection_falls_back_to_global_and_group(self):
        from app.services.notification_service import matching_channels

        StreamModel.objects.filter(pk=self.stream.pk).update(notification_channel_ids=[])
        alarm = AlarmModel.objects.create(
            stream=StreamModel.objects.get(pk=self.stream.pk), timestamp=timezone.now(),
            event_type="entered_zone",
        )
        matched = {channel.pk for channel in matching_channels(alarm)}
        self.assertEqual(matched, {self.global_channel.pk, self.group_channel.pk})

    def test_duplicate_window_creates_suppressed_delivery(self):
        from app.services.notification_service import enqueue_alarm_notifications

        first = AlarmModel.objects.create(
            stream=self.stream, timestamp=timezone.now(), event_type="entered_zone",
        )
        second = AlarmModel.objects.create(
            stream=self.stream, timestamp=timezone.now() + timedelta(seconds=1),
            event_type="entered_zone",
        )
        enqueue_alarm_notifications(first)
        enqueue_alarm_notifications(second)
        first_delivery = NotificationDelivery.objects.get(alarm=first, channel=self.global_channel)
        second_delivery = NotificationDelivery.objects.get(alarm=second, channel=self.global_channel)
        self.assertEqual(first_delivery.status, "pending")
        self.assertEqual(second_delivery.status, "suppressed")

    def test_after_review_alarm_is_enqueued_after_confirmation(self):
        from app.views.AnalysisView import alarm_openReview

        alarm = AlarmModel.objects.create(
            stream=self.stream, timestamp=timezone.now(), event_type="entered_zone",
            notification_mode="after_review", verification_status="unverified",
        )
        request = RequestFactory().post(
            "/alarm/openReview", data={"id": alarm.pk, "status": "confirmed"},
            content_type="application/json",
        )
        request.session = {"user": {"id": 1}}
        response = json.loads(alarm_openReview(request).content)
        self.assertEqual(response["code"], 1000)
        self.assertTrue(NotificationDelivery.objects.filter(alarm=alarm).exists())


class NotificationFormatTests(DatabaseTestCase):
    def setUp(self):
        self.alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_type="entered_zone")

    def test_channel_payload_formats(self):
        from app.services.notification_service import build_alarm_payload, prepare_channel_request

        payload = build_alarm_payload(self.alarm)
        webhook = NotificationChannel(name="hook", endpoint="https://example.com/hook")
        endpoint, body, headers = prepare_channel_request(webhook, payload)
        self.assertEqual(endpoint, webhook.endpoint)
        self.assertEqual(body, payload)
        self.assertIn("X-Idempotency-Key", headers)

        wecom = NotificationChannel(name="wecom", endpoint="https://example.com/wecom",
                                    channel_type="wecom")
        _, body, _ = prepare_channel_request(wecom, payload)
        self.assertEqual(body["msgtype"], "markdown")
        self.assertIn("content", body["markdown"])

        dingtalk = NotificationChannel(name="ding", endpoint="https://example.com/ding",
                                       channel_type="dingtalk")
        _, body, _ = prepare_channel_request(dingtalk, payload)
        self.assertEqual(body["msgtype"], "markdown")
        self.assertIn("text", body["markdown"])

        feishu = NotificationChannel(name="feishu", endpoint="https://example.com/feishu",
                                     channel_type="feishu")
        _, body, _ = prepare_channel_request(feishu, payload)
        self.assertEqual(body["msg_type"], "text")
        self.assertIn("text", body["content"])

    def test_dingtalk_markdown_layout(self):
        from app.services.notification_service import prepare_channel_request

        payload = {
            "alarm_id": 7, "stream_name": "办公室", "biz_algorithm_name": "人员检测",
            "zone_name": "作业区", "event_type": "entered_zone", "description": "区域入侵",
            "occurred_at": "2026-11-25T07:27:33+08:00",
            "evidence_url": "https://example.com/e.jpg",
            "alarm_url": "https://example.com/alarm/7",
            "clip_url": "https://example.com/clip/7",
        }
        dingtalk = NotificationChannel(name="ding", endpoint="https://example.com/ding",
                                       channel_type="dingtalk")
        _, body, _ = prepare_channel_request(dingtalk, payload)
        text = body["markdown"]["text"]
        self.assertEqual(body["markdown"]["title"], "AI 视频告警 · 办公室")
        self.assertIn("### 🚨 AI 视频告警", text)
        self.assertIn("**摄像头：** 办公室", text)
        self.assertIn("**业务算法：** 人员检测", text)
        self.assertIn("**布控区域：** 作业区", text)
        self.assertIn("**发生时间：** 2026-11-25 07:27:33", text)
        self.assertIn("![现场图](https://example.com/e.jpg)", text)
        self.assertIn("[前后录像](https://example.com/clip/7)", text)

    def test_dingtalk_and_feishu_signatures(self):
        from app.services.notification_service import prepare_channel_request

        secret = "top-secret"
        payload = {"alarm_id": 9}
        with patch("app.services.notification_service.time.time", return_value=1700000000.123):
            dingtalk = NotificationChannel(
                id=7, name="ding", endpoint="https://example.com/ding?key=abc",
                channel_type="dingtalk", secret=secret,
            )
            endpoint, _, _ = prepare_channel_request(dingtalk, payload)
            query = parse_qs(urlsplit(endpoint).query)
            timestamp = query["timestamp"][0]
            expected = base64.b64encode(hmac.new(
                secret.encode(), ("%s\n%s" % (timestamp, secret)).encode(), hashlib.sha256,
            ).digest()).decode()
            self.assertEqual(query["sign"][0], expected)

            feishu = NotificationChannel(
                id=8, name="feishu", endpoint="https://example.com/feishu",
                channel_type="feishu", secret=secret,
            )
            _, body, _ = prepare_channel_request(feishu, payload)
            timestamp = body["timestamp"]
            expected = base64.b64encode(hmac.new(
                ("%s\n%s" % (timestamp, secret)).encode(), b"", hashlib.sha256,
            ).digest()).decode()
            self.assertEqual(body["sign"], expected)

    def test_dingtalk_markdown_embeds_ready_evidence_image(self):
        from app.services.notification_service import build_alarm_payload, prepare_channel_request

        alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_type="entered_zone",
                                          evidence_status="ready")
        dingtalk = NotificationChannel(name="ding", endpoint="https://example.com/ding",
                                       channel_type="dingtalk")
        with patch.dict(os.environ, CHAOXI_PUBLIC_BASE_URL="https://nvr.example.com"):
            payload = build_alarm_payload(alarm)
            self.assertTrue(payload["evidence_url"].startswith(
                "https://nvr.example.com/alarm/openPublicEvidence?id=%s&token=" % alarm.pk))
            _, body, _ = prepare_channel_request(dingtalk, payload)
        self.assertIn("![现场图](https://nvr.example.com/alarm/openPublicEvidence?",
                      body["markdown"]["text"])

    def test_evidence_link_is_omitted_until_the_image_is_ready(self):
        from app.services.notification_service import build_alarm_payload, prepare_channel_request

        alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_type="entered_zone",
                                          evidence_status="missing")
        dingtalk = NotificationChannel(name="ding2", endpoint="https://example.com/ding",
                                       channel_type="dingtalk")
        with patch.dict(os.environ, CHAOXI_PUBLIC_BASE_URL="https://nvr.example.com"):
            payload = build_alarm_payload(alarm)
            self.assertEqual(payload["evidence_url"], "")
            _, body, _ = prepare_channel_request(dingtalk, payload)
        self.assertNotIn("![现场图]", body["markdown"]["text"])

    def test_public_evidence_link_is_reachable_without_a_session(self):
        """DingTalk's image proxy has no session; the signed URL must pass."""
        from django.test import Client

        with patch.dict(os.environ, CHAOXI_RUNTIME_DIR=tempfile.mkdtemp()):
            alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_type="entered_zone",
                                              evidence_status="ready",
                                              metadata=json.dumps({"evidence_path": "evidence/x.jpg"}))
            from app.services.notification_service import public_evidence_url
            url = public_evidence_url(alarm)
        self.assertTrue(url)
        path = url.split("10001", 1)[-1] if "10001" in url else url
        response = Client().get(path)
        # 中间件必须放行；文件不存在时是 404，而不是 401/302。
        self.assertNotIn(response.status_code, (401, 302))



class NotificationDeliveryTests(DatabaseTestCase):
    def setUp(self):
        self.channel = NotificationChannel.objects.create(
            name="delivery", channel_type="webhook", endpoint="https://example.com/delivery",
        )
        self.alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_type="entered_zone")
        self.delivery = NotificationDelivery.objects.create(
            alarm=self.alarm, channel=self.channel, status="pending",
        )

    def test_failed_delivery_retries_then_succeeds(self):
        from app.services.notification_service import deliver_notification_once

        session = MagicMock()
        response = session.post.return_value.__enter__.return_value
        response.status_code = 503
        response.json.return_value = {}
        self.assertTrue(deliver_notification_once(session))
        self.delivery.refresh_from_db()
        self.assertEqual((self.delivery.status, self.delivery.attempts), ("retrying", 1))
        self.assertEqual(self.delivery.last_error, "HTTP 503")

        self.delivery.status = "pending"
        self.delivery.next_attempt_at = timezone.now()
        self.delivery.save(update_fields=["status", "next_attempt_at"])
        response.status_code = 204
        response.json.return_value = {}
        self.assertTrue(deliver_notification_once(session))
        self.delivery.refresh_from_db()
        self.assertEqual((self.delivery.status, self.delivery.attempts), ("delivered", 2))
        self.assertFalse(deliver_notification_once(session))


class CameraGroupApiTests(DatabaseTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def authenticated(self, method, path, data=None):
        request = getattr(self.factory, method)(path, data=data, content_type="application/json")
        request.session = {"user": {"id": 1}}
        return request

    def test_group_create_filter_and_delete(self):
        from app.views.StreamView import api_openCameraGroups, api_openIndex

        response = api_openCameraGroups(self.authenticated(
            "post", "/stream/openCameraGroups", {"action": "save", "name": "仓库", "description": "库区"},
        ))
        payload = json.loads(response.content)
        self.assertEqual(payload["code"], 1000)
        group = CameraGroup.objects.get(name="仓库")
        stream = create_stream(code="grouped", name="grouped", camera_group=group)

        with patch("app.views.StreamView.g_zlm.getMediaList", return_value=[]):
            index = api_openIndex(self.authenticated(
                "get", "/stream/openIndex?camera_group_id=%s" % group.pk,
            ))
        data = json.loads(index.content)
        self.assertEqual(data["code"], 1000)
        rows = [item for group_data in data["data"] for item in group_data]
        self.assertEqual([item["id"] for item in rows], [stream.pk])
        self.assertEqual(data["pageData"]["count"], 1)
        self.assertEqual(data["pageData"]["summaryText"], "共 1 组 · 1 路")
        self.assertEqual(data["extra"]["streamCount"], 1)

        delete = api_openCameraGroups(self.authenticated(
            "post", "/stream/openCameraGroups", {"action": "delete", "id": group.pk},
        ))
        self.assertEqual(json.loads(delete.content)["code"], 1000)
        stream.refresh_from_db()
        self.assertIsNone(stream.camera_group_id)

    def test_group_batch_forward_action(self):
        from app.views.StreamView import api_openCameraGroupAction

        group = CameraGroup.objects.create(name="批量组")
        stream = create_stream(code="batch", name="batch", camera_group=group, forward_state=0)
        with patch("app.utils.GlobalUtils.GlobalUtils.addStreamProxy", return_value=(True, "ok")) as add_proxy, patch(
                "app.views.NvrView._sync_stream_recording") as sync_recording:
            response = api_openCameraGroupAction(self.authenticated(
                "post", "/stream/openCameraGroupAction",
                {"group_id": group.pk, "action": "start_forward"},
            ))
        payload = json.loads(response.content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["success"], 1)
        add_proxy.assert_called_once()
        sync_recording.assert_called_once()
        stream.refresh_from_db()
        self.assertEqual(stream.forward_state, 1)

    def test_edit_preserves_group_when_field_is_omitted(self):
        from app.views.StreamView import api_openEdit

        first = CameraGroup.objects.create(name="原分组")
        second = CameraGroup.objects.create(name="新分组")
        stream = create_stream(code="edit-group", name="edit-group", camera_group=first)
        data = {
            "code": stream.code,
            "nickname": "编辑后名称",
            "pull_stream_url": stream.pull_stream_url,
            "pull_stream_ip": "",
            "pull_stream_port": 554,
            "camera_name": "",
            "camera_manufacturer": "",
            "camera_device_id": stream.camera_device_id,
            "remark": "",
            "is_audio": 0,
            "record_enable": 0,
        }
        with patch("app.views.NvrView._sync_stream_recording"):
            response = api_openEdit(self.authenticated("post", "/stream/openEdit", data))
        self.assertEqual(json.loads(response.content)["code"], 1000)
        stream.refresh_from_db()
        self.assertEqual(stream.camera_group_id, first.pk)

        with patch("app.views.NvrView._sync_stream_recording"):
            response = api_openEdit(self.authenticated(
                "post", "/stream/openEdit", dict(data, camera_group_id=second.pk),
            ))
        self.assertEqual(json.loads(response.content)["code"], 1000)
        stream.refresh_from_db()
        self.assertEqual(stream.camera_group_id, second.pk)

    def test_notification_id_parser_accepts_large_database_ids(self):
        from app.views.NotificationView import _parse_id

        self.assertEqual(_parse_id("999999999999999999"), 999999999999999999)
        self.assertEqual(_parse_id("not-an-id"), 0)


class LivePreviewTests(DatabaseTestCase):
    def test_annotate_frame_bakes_boxes_into_the_same_picture(self):
        import numpy as np
        from app.services.live_preview_service import annotate_frame

        frame = np.zeros((120, 200, 3), dtype=np.uint8)
        detections = [{
            "label": "person", "score": 0.91,
            "box": [0.25, 0.25, 0.75, 0.75],
        }]
        annotated = annotate_frame(frame, detections)
        self.assertIs(annotated, frame)
        self.assertGreater(int(frame.sum()), 0)
        # The drawn border must land on the box edge, not somewhere else.
        edge = frame[30, 50:150]
        self.assertGreater(int(edge.sum()), 0)
        self.assertEqual(int(frame[120 - 1, 0:40].sum()), 0)

    def test_preview_publishes_annotated_jpeg_frames(self):
        import numpy as np
        from app.services.live_preview_service import LivePreviewManager

        class FakeSource:
            closed = False

            def read(self):
                if self.closed:
                    return False, None
                return True, np.zeros((90, 160, 3), dtype=np.uint8)

            def close(self):
                self.closed = True

        manager = LivePreviewManager(
            max_sessions=1, max_per_user=1, max_duration=10,
            source_factory=lambda *args: FakeSource(),
            detect_fn=lambda frame, spec: [{
                "label": "car", "score": 0.7, "box": [20, 10, 120, 70],
            }],
        )
        with patch.object(manager, "_ensure_cleaner"):
            stream = create_stream(code="preview-feed", name="preview-feed")
            spec = {"id": 1, "name": "preview-model", "task_type": "detect", "device": "cpu"}
            session = manager.start(1, stream, spec, fps=10, duration=5)
            try:
                feed = manager.jpeg_feed(1, session["session_id"])
                chunk = next(feed)
                self.assertIn(b"Content-Type: image/jpeg", chunk)
                self.assertTrue(chunk.startswith(b"--chaoxipreview\r\n") is False)
                self.assertTrue(chunk.startswith(b"--frame\r\n"))
                self.assertIn(b"\xff\xd8", chunk)
                # Another account must never read this camera's frames.
                self.assertEqual(list(manager.jpeg_feed(2, session["session_id"])), [])
            finally:
                manager.stop(1, session["session_id"])

    def test_detection_coordinates_are_resolution_independent(self):
        from app.services.live_preview_service import normalize_detections

        detections = normalize_detections([
            {"label": "person", "score": 0.8, "box": [20, 10, 100, 50]},
        ], 200, 100)
        self.assertEqual(detections[0]["box"], [0.1, 0.1, 0.5, 0.5])

    def test_slow_inference_does_not_block_preview_frames(self):
        import time
        import numpy as np
        from app.services.live_preview_service import LivePreviewManager

        class FakeSource:
            def read(self):
                return True, np.zeros((90, 160, 3), dtype=np.uint8)

            def close(self):
                pass

        def slow_detect(frame, spec):
            time.sleep(0.8)
            return []

        manager = LivePreviewManager(
            max_sessions=1, max_per_user=1, max_duration=10,
            source_factory=lambda *args: FakeSource(),
            detect_fn=slow_detect,
        )
        with patch.object(manager, "_ensure_cleaner"):
            stream = create_stream(code="preview-slow", name="preview-slow")
            spec = {"id": 1, "name": "preview-model", "task_type": "detect", "device": "cpu"}
            session = manager.start(1, stream, spec, fps=1, duration=5)
            try:
                # 检测还在跑（0.8s）时，画面必须已经开始输出。
                time.sleep(0.4)
                data = manager.poll(1, session["session_id"])
                self.assertGreaterEqual(data["seq"], 1)
                self.assertEqual(data["detection_count"], 0)
            finally:
                manager.stop(1, session["session_id"])

    def test_preview_accepts_25fps_and_long_sessions(self):
        import numpy as np
        from app.services.live_preview_service import LivePreviewManager

        class FakeSource:
            def read(self):
                return True, np.zeros((90, 160, 3), dtype=np.uint8)

            def close(self):
                pass

        manager = LivePreviewManager(
            max_sessions=1, max_per_user=1,
            source_factory=lambda *args: FakeSource(),
            detect_fn=lambda frame, spec: [],
        )
        with patch.object(manager, "_ensure_cleaner"):
            stream = create_stream(code="preview-long", name="preview-long")
            spec = {"id": 1, "name": "preview-model", "task_type": "detect", "device": "cpu"}
            session = manager.start(1, stream, spec, fps=25, duration=1800)
            try:
                data = manager.poll(1, session["session_id"])
                self.assertEqual(data["fps"], 25)
                self.assertEqual(data["detect_fps"], 25)
                self.assertGreater(data["expires_in"], 1700)
            finally:
                manager.stop(1, session["session_id"])

    def test_session_is_bounded_per_user_and_reports_results(self):
        import numpy as np
        from app.services.live_preview_service import LivePreviewManager

        class FakeSource:
            def __init__(self):
                self.closed = False

            def read(self):
                if self.closed:
                    return False, None
                return True, np.zeros((100, 200, 3), dtype=np.uint8)

            def close(self):
                self.closed = True

        source = FakeSource()
        manager = LivePreviewManager(
            max_sessions=2, max_per_user=1, max_duration=10,
            source_factory=lambda *args: source,
            detect_fn=lambda frame, spec: [{"label": "person", "score": 0.9, "box": [20, 10, 100, 50]}],
        )
        with patch.object(manager, "_ensure_cleaner"):
            stream = create_stream(code="preview", name="preview")
            spec = {"id": 1, "name": "preview-model", "task_type": "detect", "device": "cpu"}
            session = manager.start(1, stream, spec, fps=5, duration=5)
            with self.assertRaises(ValueError):
                manager.start(1, stream, spec, fps=5, duration=5)
            deadline = time.monotonic() + 3
            result = None
            while time.monotonic() < deadline:
                result = manager.poll(1, session["session_id"])
                if result and result["status"] == "running":
                    break
                time.sleep(0.03)
            self.assertIsNotNone(result)
            self.assertEqual(result["status"], "running")
            self.assertEqual(result["detection_count"], 1)
            self.assertEqual(result["detections"][0]["box"], [0.1, 0.1, 0.5, 0.5])
            self.assertTrue(manager.stop(1, session["session_id"]))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not source.closed:
                time.sleep(0.03)
            self.assertTrue(source.closed)

    def test_abandoned_preview_is_stopped_without_stop_request(self):
        """Closing the tab kills the poll heartbeat and must release resources."""
        import numpy as np
        from app.services.live_preview_service import LivePreviewManager

        class FakeSource:
            def read(self):
                return True, np.zeros((90, 160, 3), dtype=np.uint8)

            def close(self):
                pass

        clock = [1000.0]
        manager = LivePreviewManager(
            max_sessions=1, max_per_user=1, max_duration=300,
            source_factory=lambda *args: FakeSource(),
            detect_fn=lambda frame, spec: [],
            clock=lambda: clock[0], sleep=lambda seconds: None,
            idle_timeout=30,
        )
        with patch.object(manager, "_ensure_cleaner"):
            stream = create_stream(code="preview-abandoned", name="preview-abandoned")
            spec = {"id": 1, "name": "preview-model", "task_type": "detect", "device": "cpu"}
            session = manager.start(1, stream, spec, fps=5, duration=120)
            try:
                clock[0] += 31
                manager.prune()
                data = manager.poll(1, session["session_id"])
                self.assertEqual(data["status"], "stopped")
                self.assertIn("浏览器已断开", data["message"])
                clock[0] += 11
                manager.prune()
                self.assertIsNone(manager.poll(1, session["session_id"]))
            finally:
                manager.stop(1, session["session_id"])

    def test_preview_options_include_stream_and_detection_algorithm(self):
        from app.views.PreviewView import api_openPreviewOptions

        stream = create_stream(code="preview-options", name="preview-options")
        AlgorithmModel.objects.create(
            name="已丢失的预览模型", model_file="missing-preview-model.onnx",
            inference_engine="onnxruntime", device="cpu", task_type="detect", state=1,
        )
        with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as model_file:
            model_file.write(b"test")
            model_path = model_file.name
        try:
            AlgorithmModel.objects.create(
                name="预览检测模型", model_file=model_path, inference_engine="onnxruntime",
                device="cpu", task_type="detect", state=1,
            )
            request = RequestFactory().get("/stream/openPreviewOptions")
            request.session = {"user": {"id": 1}}
            response = json.loads(api_openPreviewOptions(request).content)
            self.assertEqual(response["code"], 1000)
            self.assertTrue(any(item["id"] == stream.pk for item in response["data"]["streams"]))
            self.assertTrue(any(item["name"] == "预览检测模型" for item in response["data"]["models"]))
            self.assertFalse(any(item["name"] == "已丢失的预览模型" for item in response["data"]["models"]))
        finally:
            os.unlink(model_path)


class AlarmStatsRobustnessTests(DatabaseTestCase):
    """统计看板不能在遇到损坏的 timestamp 时整页失败。"""

    def test_open_stats_skips_malformed_timestamps(self):
        from django.db import connection

        from app.views.AlarmView import api_openStats

        if connection.vendor != "sqlite":
            # PostgreSQL 的 timestamptz 会在写入时就拒绝这种值，
            # 这个防护只对 SQLite 有意义。
            self.skipTest("只针对 SQLite 的软类型校验")

        stream = create_stream(code="stats-camera", nickname="stats-camera")
        AlarmModel.objects.create(
            stream=stream, event_type="entered_zone", description="ok",
            timestamp=timezone.now(), metadata="{}", event_id="a" * 32,
        )
        # 绕过 ORM 的 datetime 转换，模拟损坏库/.recover 后字段错位的行。
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO av_alarm (event_type, description, timestamp, metadata,"
                " create_time, stream_id, event_id, verification_status, evidence_status,"
                " review_status, reviewed_by, notification_mode, search_text)"
                " VALUES ('entered_zone', 'bad', '）2026-11-24 02:13:50.878', '{}',"
                " '2026-11-24 02:13:50.878', %s, %s, 'not_required', 'legacy',"
                " 'pending', '', 'auto', '')",
                [stream.pk, "b" * 32],
            )

        request = RequestFactory().get("/alarm/openStats", {"days": 7})
        request.session = {"user": {"id": 1}}
        payload = json.loads(api_openStats(request).content)

        self.assertEqual(payload["code"], 1000, payload.get("msg"))
        self.assertEqual(payload["data"]["total"], 1)
        self.assertEqual(sum(row["count"] for row in payload["data"]["trend"]), 1)


class AlarmStatsDimensionTests(DatabaseTestCase):
    """看板的时段/热力/区域/算法/状态维度必须来自同一时间窗口。"""

    def test_open_stats_exposes_new_dimensions(self):
        import uuid

        from app.views.AlarmView import api_openStats

        stream = create_stream(code="stats-dims", nickname="维度摄像头")
        base = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)

        def add(event_type, zone, biz, status, hour, review="pending", days_ago=0):
            AlarmModel.objects.create(
                stream=stream, event_type=event_type, description="x",
                timestamp=base - timedelta(days=days_ago) + timedelta(hours=hour - 9),
                metadata=json.dumps({"zone_name": zone, "biz_algorithm_name": biz}),
                event_id=uuid.uuid4().hex,
                verification_status=status, review_status=review,
            )

        add("entered_zone", "大厅", "人员监控", "verified", 9, review="confirmed")
        add("entered_zone", "大厅", "人员监控", "verified", 14)
        add("line_cross", "门口", "越线算法", "rejected", 14, review="dismissed")
        add("absence", "值班台", "离岗算法", "not_required", 20)

        request = RequestFactory().get("/alarm/openStats", {"days": 7})
        request.session = {"user": {"id": 1}}
        payload = json.loads(api_openStats(request).content)

        self.assertEqual(payload["code"], 1000, payload.get("msg"))
        data = payload["data"]

        # AI 判否的报警不计入“报警总数”，但仍出现在质量指标里。
        self.assertEqual(data["total"], 3)
        self.assertEqual(sum(row["count"] for row in data["trend"]), 3)
        self.assertEqual(len(data["by_hour"]), 24)
        self.assertEqual(sum(row["count"] for row in data["by_hour"]), 3)
        self.assertEqual(len(data["heatmap"]), 7 * 24)
        self.assertEqual(sum(row[2] for row in data["heatmap"]), 3)

        zones = {row["name"]: row["count"] for row in data["top_zones"]}
        self.assertEqual(zones["大厅"], 2)
        # 被判否的事件不进有效报警分布，避免污染“哪里报得多”的判断。
        self.assertNotIn("门口", zones)
        biz = {row["name"]: row["count"] for row in data["top_biz"]}
        self.assertEqual(biz["人员监控"], 2)

        verification = {row["status"]: row["count"] for row in data["by_verification"]}
        self.assertEqual(verification["rejected"], 1)
        self.assertEqual(verification["verified"], 2)
        self.assertEqual(data["false_rate"], 33.3)
        # 1 条已确认 / 3 条有效报警（被判否的那条不计入复核分母）
        self.assertEqual(data["review_rate"], 33.3)


class AlarmRecordingLinkTests(DatabaseTestCase):
    """“前后录像”按钮：按报警时间返回覆盖该时刻的录像分段。"""

    def test_open_recordings_returns_segment_covering_alarm(self):
        import uuid

        from app.views.AnalysisView import alarm_openRecordings

        stream = create_stream(code="rec-camera", nickname="录像摄像头")
        now = timezone.now()
        alarm = AlarmModel.objects.create(
            stream=stream, event_type="entered_zone", description="x",
            timestamp=now, metadata="{}", event_id=uuid.uuid4().hex,
        )

        handle = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        handle.write(b"not-a-real-video")
        handle.close()
        try:
            segment = RecordingModel.objects.create(
                stream=stream, file_path=handle.name,
                start_time=now - timedelta(seconds=60),
                end_time=now + timedelta(seconds=60),
                duration=120,
            )
            request = RequestFactory().get("/alarm/openRecordings", {"id": alarm.pk})
            request.session = {"user": {"id": 1}}
            payload = json.loads(alarm_openRecordings(request).content)

            self.assertEqual(payload["code"], 1000)
            self.assertEqual(len(payload["data"]), 1)
            self.assertEqual(payload["data"][0]["id"], segment.pk)
            self.assertGreaterEqual(payload["data"][0]["offset"], 59)
        finally:
            os.unlink(handle.name)


class AlarmEventClipTests(DatabaseTestCase):
    """报警前后录像：从分段录像无损切片，并可免登录播放。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from app.analysis.ffmpeg_capabilities import resolve_ffmpeg
        cls.ffmpeg = resolve_ffmpeg("ffmpeg")
        if not os.path.isfile(cls.ffmpeg or ""):
            raise unittest.SkipTest("ffmpeg 不可用")

    def _make_segment(self, path, seconds=6):
        import subprocess

        subprocess.run(
            [self.ffmpeg, "-nostdin", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10",
             "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-g", "10", path],
            check=True, timeout=120,
        )

    def test_build_event_clip_and_prepare_endpoint(self):
        import uuid
        import subprocess

        from app.views.AnalysisView import alarm_openClipPrepare

        workdir = tempfile.mkdtemp(prefix="clip-test-")
        self.addCleanup(lambda: __import__("shutil").rmtree(workdir, ignore_errors=True))
        from app.utils.GlobalUtils import g_config
        storage_patch = patch.object(g_config, "storageRecordDir", workdir)
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        first = os.path.join(workdir, "seg1.mp4")
        second = os.path.join(workdir, "seg2.mp4")
        self._make_segment(first)
        self._make_segment(second)

        stream = create_stream(code="clip-camera", nickname="切片摄像头")
        stream.record_enable = 2
        stream.save(update_fields=["record_enable"])
        now = timezone.now()
        alarm = AlarmModel.objects.create(
            stream=stream, event_type="entered_zone", description="x",
            timestamp=now - timedelta(seconds=40), metadata="{}",
            event_id=uuid.uuid4().hex,
        )
        RecordingModel.objects.create(
            stream=stream, file_path=first, start_time=now - timedelta(seconds=50),
            end_time=now - timedelta(seconds=44), duration=6,
        )
        RecordingModel.objects.create(
            stream=stream, file_path=second, start_time=now - timedelta(seconds=44),
            end_time=now - timedelta(seconds=38), duration=6,
        )

        request = RequestFactory().post(
            "/alarm/openClipPrepare", data={"id": alarm.pk},
            content_type="application/json",
        )
        request.session = {"user": {"id": 1}}
        payload = json.loads(alarm_openClipPrepare(request).content)
        self.assertEqual(payload["code"], 1000, payload.get("msg"))
        self.assertIn("/alarm/openClip?id=%d" % alarm.pk, payload["data"]["url"])

        from app.recording.clip import clip_path, clip_ready
        self.assertTrue(clip_ready(alarm))
        probe = subprocess.run(
            [os.path.join(os.path.dirname(self.ffmpeg), "ffprobe"), "-v", "error",
             "-show_entries", "format=duration", "-of", "csv=p=0", clip_path(alarm)],
            capture_output=True, text=True, timeout=60,
        )
        duration = float((probe.stdout or "0").strip() or 0)
        # 窗口 15s 前置 + 30s 后置，但只有 12s 素材，切出来应接近 12s。
        self.assertGreater(duration, 7)
        self.assertLess(duration, 20)

    def test_public_clip_requires_valid_token(self):
        from app.views.AnalysisView import _alarm_clip_token

        alarm = AlarmModel.objects.create(
            timestamp=timezone.now(), event_type="entered_zone", metadata="{}",
        )
        request = RequestFactory().get(
            "/alarm/openPublicClip", {"id": alarm.pk, "token": "0" * 64})
        with self.assertRaises(Exception):
            from app.views.AnalysisView import alarm_openPublicClip
            alarm_openPublicClip(request)
        self.assertEqual(len(_alarm_clip_token(alarm.pk)), 64)


class NoticeCenterTests(DatabaseTestCase):
    """右上角通知中心：推流/拉流/解码/推理异常聚合。"""

    def _collect(self, items, pool=None):
        from app.services import notice_center

        with patch.object(notice_center, "_SEEN", {}), \
                patch("app.services.runtime_status.all_status", return_value=items), \
                patch("app.analysis.manager.AnalysisManager.inference_status",
                      return_value=pool or {}), \
                patch("app.utils.MediaServerManager.get_media_server_manager") as media:
            media.return_value.api_alive.return_value = True
            return notice_center.collect()

    def test_pull_and_push_failures_are_separated(self):
        data = self._collect([
            {"stream_id": 1, "name": "大门", "state": "offline", "online": False,
             "pull_stream_type": 1},
            {"stream_id": 2, "name": "塔吊", "state": "offline", "online": False,
             "pull_stream_type": 31},
        ])
        kinds = {item["id"]: item["kind"] for item in data["items"]}
        self.assertEqual(kinds["stream:1:pull"], "pull")
        self.assertEqual(kinds["stream:2:push"], "push")
        self.assertEqual(data["counts"]["critical"], 2)

    def test_stalled_stream_is_decode_notice_and_recovered_disappears(self):
        item = {"stream_id": 3, "name": "基坑", "state": "stalled", "online": True,
                "pull_stream_type": 1, "stalled_sec": 42, "reason": "x"}
        data = self._collect([item])
        notice = data["items"][0]
        self.assertEqual(notice["kind"], "decode")
        self.assertEqual(notice["level"], "critical")
        self.assertIn("42", notice["detail"])
        recovered = self._collect([dict(item, state="ok", stalled_sec=0)])
        self.assertEqual(recovered["items"], [])

    def test_healthy_and_unconfigured_streams_are_silent(self):
        data = self._collect([
            {"stream_id": 4, "name": "正常", "state": "ok", "online": True},
            {"stream_id": 5, "name": "没布控", "state": "unconfigured", "online": True},
        ])
        self.assertEqual(data["items"], [])

    def test_inference_backlog_and_offline_workers(self):
        running = [{"stream_id": 6, "name": "a", "state": "ok", "online": True,
                    "analysis_running": True}]
        data = self._collect(running, pool={"workers_alive": 0, "workers": 3,
                                            "request_backlog": 90})
        ids = {item["id"] for item in data["items"]}
        self.assertIn("service:inference", ids)
        self.assertIn("service:inference_backlog", ids)

    def test_api_returns_items(self):
        from app.views.SystemView import api_openNotices

        request = RequestFactory().get("/system/openNotices")
        request.session = {"user": {"id": 1}}
        with patch("app.services.notice_center.collect",
                   return_value={"items": [], "counts": {"total": 0}}):
            payload = json.loads(api_openNotices(request).content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["counts"]["total"], 0)


class MetricsEndpointTests(DatabaseTestCase):
    def test_metrics_requires_safe_header_and_emits_prometheus_text(self):
        from app.views.AnalysisView import analysis_openMetrics

        request = RequestFactory().get("/analysis/openMetrics")
        request.session = {}
        denied = analysis_openMetrics(request)
        self.assertEqual(denied.status_code, 403)

        stream = create_stream(code="metrics-camera", nickname="metrics-camera")
        status = {
            "stream_id": stream.pk, "healthy": False, "analysis_fps": 0.0,
            "heartbeat_age_sec": 3.0, "shed_count": 2,
            "frame_transport_stats": {"ring_alloc": 9, "ephemeral": 1},
            "alarm_async": {"accepted": 4, "committed": 3, "dropped": 1, "failed": 0, "queued": 0},
        }
        inference = {
            "workers": 2, "workers_alive": 1, "batch_size": 4,
            "inference_degraded": True, "worker_memory_total_mb": 512.0, "vram_free_mb": 1024.0,
            "scheduler": {"pending_models": 7, "busy_workers": 1,
                          "outcomes": {"ok": 11}, "executions": {"batch_forwards": 3, "batch_frames": 9}},
        }
        with patch("app.analysis.manager.AnalysisManager.pipeline_statuses", return_value=[status]), patch(
                "app.analysis.manager.AnalysisManager.runtime_config",
                return_value={"shared": True, "alarm_spool": {"pending": 2, "retrying": 1}}), patch(
                "app.analysis.manager.AnalysisManager.inference_status", return_value=inference):
            request.headers = {"Safe": "test-safe"}
            with patch("app.utils.GlobalUtils.g_config.safe", "test-safe"):
                response = analysis_openMetrics(request)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('chaoxi_inference_pending_tasks 7.0', body)
        self.assertIn('chaoxi_stream_healthy{stream="%s"} 0' % stream.pk, body)
        self.assertIn('chaoxi_alarm_handoff_total{state="dropped",stream="%s"} 1.0' % stream.pk, body)
        self.assertIn('chaoxi_batch_frames_total 9.0', body)
        self.assertIn("# TYPE chaoxi_stream_healthy gauge", body)


class DynamicBatchExportTests(DatabaseTestCase):
    def test_export_rejects_non_pytorch_and_preserves_algorithm_on_failure(self):
        from pathlib import Path

        from app.services.dynamic_export import export_dynamic_onnx

        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "model.onnx")
            Path(source).write_bytes(b"not a torch checkpoint")
            with self.assertRaises(ValueError):
                export_dynamic_onnx(source, directory, imgsz=320)

    def test_export_endpoint_switches_engine_and_keeps_history(self):
        from app.views.SmallModelView import smallmodel_openExportDynamic
        from app.models import ModelRevision

        algorithm = AlgorithmModel.objects.create(
            name="dynamic-export", model_file="detector.pt", model_file_size=3,
            inference_engine=AlgorithmModel.ENGINE_YOLO_PYTORCH, algorithm_type="yolo11",
            task_type="detect", device="cpu", input_width=320, input_height=320, state=1,
        )
        request = RequestFactory().post("/smallmodel/openExportDynamic", {"id": algorithm.pk})
        request.session = {"user": {"id": 1}}
        result = {"model_file": "detector_dyn.onnx", "model_file_size": 99, "path": "/tmp/x", "dynamic_batch": True}
        with patch("app.analysis.worker_pool.resolve_model_path", return_value="/tmp/detector.pt"), patch(
                "app.services.dynamic_export.export_dynamic_onnx", return_value=result), patch(
                "app.services.model_revisions.artifact_checksums", return_value={"model": "digest"}):
            response = json.loads(smallmodel_openExportDynamic(request).content)
        self.assertEqual(response["code"], 1000)
        algorithm.refresh_from_db()
        self.assertEqual(algorithm.model_file, "detector_dyn.onnx")
        self.assertEqual(algorithm.model_file_size, 99)
        self.assertEqual(algorithm.inference_engine, AlgorithmModel.ENGINE_ONNXRUNTIME)
        self.assertIsNotNone(algorithm.active_revision)
        self.assertEqual(ModelRevision.objects.filter(algorithm=algorithm).count(), 2)

    def test_export_endpoint_leaves_database_untouched_when_writing_fails(self):
        from app.views.SmallModelView import smallmodel_openExportDynamic

        algorithm = AlgorithmModel.objects.create(
            name="dynamic-export-fail", model_file="detector.pt", model_file_size=3,
            inference_engine=AlgorithmModel.ENGINE_YOLO_PYTORCH, algorithm_type="yolo11",
            task_type="detect", device="cpu", input_width=320, input_height=320, state=1,
        )
        request = RequestFactory().post("/smallmodel/openExportDynamic", {"id": algorithm.pk})
        request.session = {"user": {"id": 1}}
        result = {"model_file": "detector_dyn.onnx", "model_file_size": 99, "path": "/tmp/x", "dynamic_batch": True}
        with patch("app.analysis.worker_pool.resolve_model_path", return_value="/tmp/detector.pt"), patch(
                "app.services.dynamic_export.export_dynamic_onnx", return_value=result), patch(
                "app.services.model_revisions.artifact_checksums", side_effect=ValueError("digest failed")):
            response = json.loads(smallmodel_openExportDynamic(request).content)
        self.assertEqual(response["code"], 0)
        algorithm.refresh_from_db()
        self.assertEqual(algorithm.model_file, "detector.pt")
        self.assertEqual(algorithm.inference_engine, AlgorithmModel.ENGINE_YOLO_PYTORCH)


class AlarmRetentionTests(DatabaseTestCase):
    def setUp(self):
        self.stream = create_stream(code="retention", name="retention")

    def _create_alarm(self, days_ago=0, description="test", metadata=None):
        return AlarmModel.objects.create(
            stream=self.stream,
            timestamp=timezone.now() - timedelta(days=days_ago),
            event_type="entered_zone",
            description=description,
            metadata=json.dumps(metadata or {}),
        )

    def test_retention_removes_expired_alarms_and_evidence(self):
        import tempfile
        from pathlib import Path
        from app.services import alarm_retention

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "evidence").mkdir()
            evidence = root / "evidence" / "old.jpg"
            evidence.write_bytes(b"jpg")
            old = self._create_alarm(days_ago=40, metadata={"evidence_path": "evidence/old.jpg"})
            fresh = self._create_alarm(days_ago=1, description="fresh")
            with patch.dict(os.environ, CHAOXI_RUNTIME_DIR=str(root)), patch(
                    "app.services.alarm_retention._config",
                    side_effect=lambda name, default=0: {"alarmRetainDays": 30, "alarmRetainMax": 0}.get(name, default)):
                deleted = alarm_retention.purge_expired()
            self.assertEqual(deleted, 1)
            self.assertFalse(AlarmModel.objects.filter(pk=old.pk).exists())
            self.assertTrue(AlarmModel.objects.filter(pk=fresh.pk).exists())
            self.assertFalse(evidence.exists())

    def test_retention_caps_record_count_newest_first(self):
        from app.services import alarm_retention

        first = self._create_alarm(days_ago=3, description="oldest")
        second = self._create_alarm(days_ago=2, description="middle")
        newest = self._create_alarm(days_ago=1, description="newest")
        with patch(
                "app.services.alarm_retention._config",
                side_effect=lambda name, default=0: {"alarmRetainDays": 0, "alarmRetainMax": 2}.get(name, default)):
            deleted = alarm_retention.purge_expired()
        self.assertEqual(deleted, 1)
        self.assertFalse(AlarmModel.objects.filter(pk=first.pk).exists())
        self.assertTrue(AlarmModel.objects.filter(pk__in=[second.pk, newest.pk]).exists())
        self.assertEqual(alarm_retention.retention_status()["count"], 2)

    def test_zero_limits_disables_cleanup(self):
        from app.services import alarm_retention

        self._create_alarm(days_ago=999)
        with patch("app.services.alarm_retention._config", return_value=0):
            self.assertEqual(alarm_retention.purge_expired(), 0)
        self.assertEqual(AlarmModel.objects.count(), 1)

    def test_orphan_evidence_is_removed_after_grace_period(self):
        import tempfile
        from pathlib import Path
        from app.services import alarm_retention

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence_dir = root / "evidence" / "camera"
            evidence_dir.mkdir(parents=True)
            referenced = evidence_dir / "referenced.jpg"
            orphan = evidence_dir / "orphan.jpg"
            fresh = evidence_dir / "fresh-orphan.jpg"
            for path in (referenced, orphan, fresh):
                path.write_bytes(b"jpg")
            old = time.time() - 3 * 3600
            os.utime(referenced, (old, old))
            os.utime(orphan, (old, old))
            self._create_alarm(metadata={"evidence_path": "evidence/camera/referenced.jpg"})
            with patch.dict(os.environ, CHAOXI_RUNTIME_DIR=str(root)), patch(
                    "app.services.alarm_retention._config",
                    side_effect=lambda name, default=0: {
                        "alarmRetainDays": 0, "alarmRetainMax": 0, "alarmEvidenceOrphanHours": 1,
                    }.get(name, default)):
                deleted = alarm_retention.purge_expired()
            self.assertEqual(deleted, 1)
            self.assertTrue(referenced.exists())
            self.assertFalse(orphan.exists())
            self.assertTrue(fresh.exists())


class AlarmQueryExportTests(DatabaseTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.stream = create_stream(code="export", name="export", nickname="东门摄像头")
        self.old = AlarmModel.objects.create(
            stream=self.stream, timestamp=timezone.now() - timedelta(days=2),
            event_type="entered_zone", description="无关事件", metadata="{}",
        )
        self.target = AlarmModel.objects.create(
            stream=self.stream, timestamp=timezone.now() - timedelta(minutes=5),
            event_type="loiter", description="有人滞留", metadata=json.dumps({"zone_name": "仓库"}),
        )

    def authenticated(self, method, path, data=None):
        request = getattr(self.factory, method)(path, data=data)
        request.session = {"user": {"id": 1}}
        return request

    def test_list_filters_by_hours_and_keyword(self):
        from app.views.AnalysisView import alarm_openIndex

        response = json.loads(alarm_openIndex(self.authenticated(
            "get", "/alarm/openIndex?hours=24&q=滞留")).content)
        self.assertEqual(response["code"], 1000)
        self.assertEqual([item["id"] for item in response["data"]], [self.target.pk])

        response = json.loads(alarm_openIndex(self.authenticated(
            "get", "/alarm/openIndex?q=仓库")).content)
        self.assertEqual([item["id"] for item in response["data"]], [self.target.pk])

    def test_list_accepts_explicit_from_to_under_naive_settings(self):
        from app.views.AnalysisView import alarm_openIndex

        params = "from=2000-01-01T00:00:00&to=2999-12-31T23:59:59"
        response = json.loads(alarm_openIndex(self.authenticated(
            "get", "/alarm/openIndex?" + params)).content)
        self.assertEqual(response["code"], 1000)
        self.assertEqual(response["pageData"]["count"], 2)

    def test_focus_opens_the_page_containing_a_historical_alarm(self):
        from app.views.AnalysisView import alarm_openIndex

        for index in range(30):
            AlarmModel.objects.create(
                stream=self.stream, timestamp=timezone.now() - timedelta(minutes=index + 1),
                event_type="entered_zone", description=f"新报警 {index}", metadata="{}",
            )
        response = json.loads(alarm_openIndex(self.authenticated(
            "get", f"/alarm/openIndex?focus={self.old.pk}&ps=12")).content)
        self.assertEqual(response["code"], 1000)
        self.assertTrue(response["pageData"]["focus"]["found"])
        self.assertEqual(response["pageData"]["page"], response["pageData"]["focus"]["page"])
        self.assertIn(self.old.pk, [item["id"] for item in response["data"]])

    def test_focus_outside_the_current_filter_is_reported(self):
        from app.views.AnalysisView import alarm_openIndex

        response = json.loads(alarm_openIndex(self.authenticated(
            "get", f"/alarm/openIndex?focus={self.old.pk}&hours=1")).content)
        self.assertEqual(response["code"], 1000)
        self.assertFalse(response["pageData"]["focus"]["found"])

    def test_export_requires_auth_and_emits_bom_csv(self):
        from app.views.AnalysisView import alarm_openExport

        unauthenticated = self.factory.get("/alarm/openExport")
        unauthenticated.session = {}
        self.assertEqual(alarm_openExport(unauthenticated).status_code, 403)

        response = alarm_openExport(self.authenticated("get", "/alarm/openExport?q=滞留"))
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content).decode("utf-8-sig")
        self.assertIn("id,time,camera,event,reason", body)
        self.assertIn("东门摄像头", body)
        self.assertIn("有人滞留", body)
        self.assertNotIn("无关事件", body)


class BatchAnalysisTests(DatabaseTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.streams = [
            create_stream(code="batch-%d" % i, name="batch-%d" % i, nickname="批量%d" % i)
            for i in range(2)
        ]
        for stream in self.streams:
            ZoneModel.objects.create(stream=stream, name="区域", coordinates="[]", state=1)
        self.idle = create_stream(code="no-zone", name="no-zone")

    def post(self, action, stream_id=None):
        from app.views.ControlView import control_openBatchAnalysis

        payload = {"action": action}
        if stream_id:
            payload["stream_id"] = stream_id
        request = self.factory.post("/control/openBatchAnalysis", data=payload)
        request.session = {"user": {"id": 1}}
        return json.loads(control_openBatchAnalysis(request).content)

    def test_start_only_targets_streams_with_enabled_zones(self):
        manager = MagicMock()
        manager.is_running.return_value = False
        manager.start.return_value = (True, "started")
        with patch("app.analysis.manager.AnalysisManager", return_value=manager):
            payload = self.post("start")
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["started"], 2)
        started_ids = sorted(call.args[0].pk for call in manager.start.call_args_list)
        self.assertEqual(started_ids, sorted(stream.pk for stream in self.streams))
        self.assertNotIn(self.idle.pk, started_ids)

    def test_start_skips_running_and_reports_partial_failure(self):
        manager = MagicMock()
        manager.is_running.side_effect = lambda sid: sid == self.streams[0].pk
        manager.start.return_value = (False, "rtsp 超时")
        with patch("app.analysis.manager.AnalysisManager", return_value=manager):
            payload = self.post("start")
        self.assertEqual(payload["code"], 0)
        self.assertEqual(payload["data"]["skipped"], 1)
        self.assertEqual(payload["data"]["failed"], 1)
        self.assertIn("rtsp 超时", payload["msg"])
        manager.start.assert_called_once()

    def test_stop_rejects_invalid_action_and_stops_running_streams(self):
        self.assertEqual(self.post("restart")["code"], 0)
        manager = MagicMock()
        manager.list_running.return_value = [self.streams[0].pk, self.streams[1].pk]
        manager.is_running.return_value = True
        manager.stop.return_value = (True, "stopped")
        with patch("app.analysis.manager.AnalysisManager", return_value=manager):
            payload = self.post("stop")
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["stopped"], 2)
        self.assertEqual(manager.stop.call_count, 2)

    def test_start_without_enabled_zones_fails_clearly(self):
        ZoneModel.objects.update(state=0)
        manager = MagicMock()
        with patch("app.analysis.manager.AnalysisManager", return_value=manager):
            payload = self.post("start")
        self.assertEqual(payload["code"], 0)
        self.assertIn("没有已启用的布控", payload["msg"])
        manager.start.assert_not_called()

    def test_start_marks_desired_running_only_after_success(self):
        manager = MagicMock()
        manager.is_running.return_value = False
        manager.start.side_effect = [(True, "started"), (False, "rtsp 超时")]
        with patch("app.analysis.manager.AnalysisManager", return_value=manager):
            self.post("start")
        first, second = sorted(self.streams, key=lambda item: item.pk)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.analysis_enabled, 1)
        self.assertEqual(second.analysis_enabled, 0)


class BatchDeleteTests(DatabaseTestCase):
    def test_control_batch_delete_removes_zones_and_reports_missing(self):
        from app.views.ControlView import control_openBatchDel

        factory = RequestFactory()
        stream = create_stream(code="batch-del", name="batch-del")
        first = ZoneModel.objects.create(stream=stream, name="区域A", coordinates="[]", state=1)
        second = ZoneModel.objects.create(stream=stream, name="区域B", coordinates="[]", state=1)
        manager = MagicMock()
        manager.is_running.return_value = False
        request = factory.post("/control/openBatchDel",
                               data=json.dumps({"ids": [first.pk, second.pk, 999999]}),
                               content_type="application/json")
        request.session = {"user": {"id": 1}}
        with patch("app.analysis.manager.AnalysisManager", return_value=manager), \
                patch("app.views.ControlView.schedule_zone_reload"):
            payload = json.loads(control_openBatchDel(request).content)
        self.assertEqual(payload["code"], 1000, payload.get("msg"))
        self.assertEqual(payload["data"]["deleted"], 2)
        self.assertEqual(payload["data"]["not_found"], 1)
        self.assertFalse(ZoneModel.objects.filter(pk__in=[first.pk, second.pk]).exists())
        stream.refresh_from_db()
        self.assertEqual(stream.analysis_enabled, 0)

    def test_batch_delete_rejects_empty_id_list(self):
        from app.views.ControlView import control_openBatchDel

        request = RequestFactory().post("/control/openBatchDel", data=json.dumps({"ids": []}),
                                        content_type="application/json")
        request.session = {"user": {"id": 1}}
        payload = json.loads(control_openBatchDel(request).content)
        self.assertEqual(payload["code"], 0)
        self.assertIn("请选择", payload["msg"])

    def test_algorithm_batch_delete_skips_referenced_rows(self):
        from app.views.AlgorithmView import algorithm_openBatchDel

        factory = RequestFactory()
        stream = create_stream(code="batch-biz", name="batch-biz")
        zone = ZoneModel.objects.create(stream=stream, name="绑定区域", coordinates="[]", state=1)
        free = BizAlgorithmModel.objects.create(name="可删除算法", flow_type=1, post_process="AREA", state=1)
        bound = BizAlgorithmModel.objects.create(name="被引用算法", flow_type=1, post_process="AREA", state=1)
        zone.algorithms.add(bound)
        request = factory.post("/algorithm/openBatchDel",
                               data=json.dumps({"ids": [free.pk, bound.pk]}),
                               content_type="application/json")
        request.session = {"user": {"id": 1}}
        payload = json.loads(algorithm_openBatchDel(request).content)
        self.assertEqual(payload["code"], 1000, payload.get("msg"))
        self.assertEqual(payload["data"]["deleted"], 1)
        self.assertEqual([item["id"] for item in payload["data"]["blocked"]], [bound.pk])
        self.assertFalse(BizAlgorithmModel.objects.filter(pk=free.pk).exists())
        self.assertTrue(BizAlgorithmModel.objects.filter(pk=bound.pk).exists())
        self.assertIn("被布控引用", payload["msg"])

    def test_pages_render_batch_delete_controls(self):
        from app.views.AlgorithmView import algorithm_index
        from app.views.ControlView import control_index

        request = RequestFactory().get("/control/index")
        request.session = {"user": {"id": 1}}
        html = control_index(request).content.decode()
        self.assertIn('id="btnBatchDelZone"', html)
        self.assertIn('id="zoneCheckAll"', html)

        request = RequestFactory().get("/algorithm/index")
        request.session = {"user": {"id": 1}}
        html = algorithm_index(request).content.decode()
        self.assertIn('id="btnBatchDelBiz"', html)
        self.assertIn('id="bizCheckAll"', html)


class StreamDesiredStateTests(DatabaseTestCase):
    def test_edit_of_disabled_zone_keeps_camera_desired_when_another_zone_runs(self):
        from app.views.ControlView import _sync_stream_analysis_enabled

        stream = create_stream(code="multi-zone", name="multi-zone")
        running = ZoneModel.objects.create(stream=stream, name="运行", coordinates="[]", state=1)
        idle = ZoneModel.objects.create(stream=stream, name="停用", coordinates="[]", state=0)
        _sync_stream_analysis_enabled(stream.pk)
        stream.refresh_from_db()
        self.assertEqual(stream.analysis_enabled, 1)
        idle.state = 0
        idle.save()
        _sync_stream_analysis_enabled(stream.pk)
        stream.refresh_from_db()
        self.assertEqual(stream.analysis_enabled, 1)
        running.state = 0
        running.save()
        _sync_stream_analysis_enabled(stream.pk)
        stream.refresh_from_db()
        self.assertEqual(stream.analysis_enabled, 0)

    def test_internal_restart_keeps_desired_state_and_operator_stop_clears_it(self):
        from app.analysis.manager import AnalysisManager

        stream = create_stream(code="restart", name="restart")
        StreamModel.objects.filter(pk=stream.pk).update(analysis_enabled=1)
        manager = AnalysisManager.__new__(AnalysisManager)
        import threading
        manager._lock = threading.RLock()
        manager._pipelines = {}
        manager._dispatcher = None
        self.assertEqual(manager.stop(stream.pk, keep_desired=True), (False, "not running"))
        stream.refresh_from_db()
        self.assertEqual(stream.analysis_enabled, 1)
        manager.stop(stream.pk)
        stream.refresh_from_db()
        self.assertEqual(stream.analysis_enabled, 0)


class DashboardHealthTests(DatabaseTestCase):
    def test_health_aggregates_analysis_and_alarm_counts(self):
        from app.views.IndexView import api_openHealth

        stream = create_stream(code="health", name="health")
        AlarmModel.objects.create(stream=stream, timestamp=timezone.now(), event_type="entered_zone")
        AlarmModel.objects.create(stream=stream, timestamp=timezone.now() - timedelta(days=3),
                                  event_type="loiter")
        RecordingModel.objects.create(stream=stream, file_path="a.mp4", start_time=timezone.now(),
                                      end_time=timezone.now(), file_size=1024)
        analysis = {
            "running_streams": [{"stream_id": stream.pk, "healthy": True}],
            "running_count": 1, "total_streams": 3, "analysis_fps_avg": 4.5,
            "inference_degraded": False, "inference_workers_alive": 2,
            "inference_config": {"workers": 2}, "inference_shed": 0,
            "inference_scheduler": {"pending_models": 3}, "inference_memory_mb": 128,
            "watchdog": {"running": True, "recovered": 2, "restarted": 1,
                         "proxy_restored": 3, "errors": 0},
        }
        request = RequestFactory().get("/index/openHealth")
        request.session = {"user": {"id": 1}}
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), patch(
                "app.services.alarm_delivery.delivery_counts", return_value={"delivered": 5, "failed": 1}), patch(
                "app.services.alarm_retention.retention_status",
                return_value={"count": 2, "retain_days": 30, "retain_max": 100000, "oldest": None}):
            payload = json.loads(api_openHealth(request).content)
        self.assertEqual(payload["code"], 1000)
        data = payload["data"]
        self.assertEqual(data["analysis"]["running"], 1)
        self.assertEqual(data["analysis"]["healthy"], 1)
        self.assertEqual(data["alarms"]["today"], 1)
        self.assertEqual(data["alarms"]["last_24h"], 1)
        self.assertEqual(data["alarms"]["failed"], 1)
        self.assertEqual(data["inference"]["backlog"], 3)
        self.assertEqual(data["recovery"]["started"], 2)
        self.assertEqual(data["recovery"]["restarted"], 1)
        self.assertEqual(data["recovery"]["proxy_restored"], 3)
        self.assertTrue(data["recovery"]["watchdog_running"])
        self.assertEqual(data["recording"]["segments"], 1)
        self.assertEqual(data["alarm_retention"]["count"], 2)

    def test_health_flags_configured_camera_without_analysis(self):
        from app.views.IndexView import api_openHealth

        stream = create_stream(code="health-stopped", name="health-stopped")
        analysis = {
            "running_streams": [], "running_count": 0, "total_streams": 1,
            "inference_degraded": False, "inference_workers_alive": 0,
            "inference_config": {"workers": 1}, "inference_shed": 0,
            "inference_scheduler": {}, "watchdog": {},
        }
        runtime_items = [{
            "stream_id": stream.pk, "name": "仓库东门", "state": "stopped",
            "state_label": "未运行", "reason": "分析进程未上报该摄像头",
            "online": True, "analysis_running": False, "zone_count": 2,
            "stalled_sec": 0,
        }]
        request = RequestFactory().get("/index/openHealth")
        request.session = {"user": {"id": 1}}
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), patch(
                "app.services.runtime_status.all_status", return_value=runtime_items), patch(
                "app.services.alarm_delivery.delivery_counts", return_value={}), patch(
                "app.services.alarm_retention.retention_status", return_value={}):
            payload = json.loads(api_openHealth(request).content)
        self.assertEqual(payload["code"], 1000)
        data = payload["data"]
        self.assertEqual(data["runtime"]["configured"], 1)
        self.assertEqual(len(data["runtime_issues"]), 1)
        issue = data["runtime_issues"][0]
        self.assertEqual(issue["state"], "stopped")
        self.assertEqual(issue["name"], "仓库东门")
        self.assertEqual(issue["zone_count"], 2)

    def test_health_derives_engine_from_scheduler_without_detector_instances(self):
        from app.views.IndexView import api_openHealth

        create_stream(code="health-engine", name="health-engine")
        analysis = {
            "running_streams": [], "running_count": 0, "total_streams": 1,
            "inference_degraded": False, "inference_workers_alive": 0,
            "inference_config": {"workers": 1}, "inference_shed": 0,
            "engine_instances": [],
            "inference_scheduler": {
                "models": [{"backend": "onnxruntime"}, {"backend": "onnxruntime"}],
            },
            "watchdog": {},
        }
        request = RequestFactory().get("/index/openHealth")
        request.session = {"user": {"id": 1}}
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), patch(
                "app.services.runtime_status.all_status", return_value=[]), patch(
                "app.services.alarm_delivery.delivery_counts", return_value={}), patch(
                "app.services.alarm_retention.retention_status", return_value={}):
            payload = json.loads(api_openHealth(request).content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["inference"]["engines"], ["ONNXRUNTIME"])


class AccessParamTests(DatabaseTestCase):
    """添加设备的接入参数（传输/取流/ONVIF/GB28181）"""

    def setUp(self):
        self.factory = RequestFactory()

    def post(self, path, data):
        request = self.factory.post(path, data=data, content_type="application/json")
        request.session = {"user": {"id": 1}}
        return request

    def test_add_persists_access_params(self):
        from app.views.StreamView import api_openAdd

        payload = json.loads(api_openAdd(self.post("/stream/openAdd", {
            "code": "acc-1",
            "nickname": "接入参数",
            "pull_stream_type": 1,
            "pull_stream_url": "rtsp://127.0.0.1/live",
            "pull_stream_port": 554,
            "pull_transport": "udp",
            "fetch_mode": "ffmpeg",
            "onvif_port": 8000,
            "onvif_auth_mode": "digest",
            "line_name": "线路A",
        })).content)
        self.assertEqual(payload["code"], 1000)
        stream = StreamModel.objects.get(code="acc-1")
        self.assertEqual(stream.pull_transport, "udp")
        self.assertEqual(stream.fetch_mode, "ffmpeg")
        self.assertEqual(stream.onvif_port, 8000)
        self.assertEqual(stream.onvif_auth_mode, "digest")
        self.assertEqual(stream.line_name, "线路A")

    def test_add_gb28181_device_preset(self):
        from app.views.StreamView import api_openAdd

        payload = json.loads(api_openAdd(self.post("/stream/openAdd", {
            "code": "34020000001320000001",
            "nickname": "国标测试设备",
            "pull_stream_type": 21,
            "pull_stream_url": "",
            "pull_stream_port": 0,
            "camera_device_id": "34020000001320000001",
            "gb_transport_mode": 2,
            "gb_channel_scan_interval": 600,
            "gb_receive_ip": "10.0.0.5",
        })).content)
        self.assertEqual(payload["code"], 1000)
        stream = StreamModel.objects.get(code="34020000001320000001")
        self.assertEqual(stream.pull_stream_type, 21)
        self.assertEqual(stream.camera_device_id, "34020000001320000001")
        self.assertEqual(stream.pull_stream_transfer_mode, 2)
        self.assertEqual(stream.gb_channel_scan_interval, 600)
        self.assertEqual(stream.gb_receive_ip, "10.0.0.5")

    def test_onvif_probe_returns_rtsp_with_credentials(self):
        from app.views.StreamView import api_openOnvifProbe

        request = self.factory.get(
            "/stream/openOnvifProbe?ip=192.168.1.64&port=80&rtsp_port=554&username=admin&password=secret")
        request.session = {"user": {"id": 1}}
        with patch("app.services.onvif_discovery.get_rtsp_url_from_onvif",
                   return_value="rtsp://192.168.1.64:554/stream1"):
            payload = json.loads(api_openOnvifProbe(request).content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["rtsp_url"],
                         "rtsp://admin:secret@192.168.1.64:554/stream1")
        self.assertEqual(payload["data"]["rtsp_port"], 554)

    def test_stream_proxy_uses_ffmpeg_source_when_selected(self):
        from app.utils import GlobalUtils

        stream = create_stream(code="ffmpeg-mode", name="ffmpeg-mode", fetch_mode="ffmpeg")
        with patch.object(GlobalUtils.g_zlm, "addFFmpegSource", return_value=("key", "success")) as ffmpeg_add, \
                patch.object(GlobalUtils.g_zlm, "addStreamProxy") as proxy_add:
            ok, _ = GlobalUtils.GlobalUtils.addStreamProxy(stream)
        self.assertTrue(ok)
        ffmpeg_add.assert_called_once()
        proxy_add.assert_not_called()


class WallPageTests(DatabaseTestCase):
    """监控墙：页面与数据接口"""

    def setUp(self):
        self.factory = RequestFactory()

    def test_wall_page_renders(self):
        session = self.client.session
        session["user"] = {"id": 1, "username": "admin"}
        session.save()
        response = self.client.get("/stream/wall")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="wallGrid"')

    def test_open_wall_returns_cameras_and_groups(self):
        from app.views.StreamView import api_openWall

        group = CameraGroup.objects.create(name="东门")
        create_stream(code="wall-1", name="wall-1", nickname="东门球机", camera_group=group)
        request = self.factory.get("/stream/openWall")
        request.session = {"user": {"id": 1}}
        payload = json.loads(api_openWall(request).content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"]["groups"][0]["name"], "东门")
        self.assertEqual(payload["data"]["cameras"][0]["nickname"], "东门球机")


class BizAlgorithmDomainTests(DatabaseTestCase):
    """业务算法业务域：保存、回显、筛选。"""

    def setUp(self):
        self.factory = RequestFactory()
        self.model = AlgorithmModel.objects.create(
            name="领域测试模型", labels='["person","car"]', model_file="domain-test.pt")

    def _post(self, path, data):
        request = self.factory.post(
            path, data=json.dumps(data), content_type="application/json")
        request.session = {"user": {"id": 1}}
        return request

    def test_infer_domain_from_name(self):
        from app.utils.biz_domain import infer_domain

        self.assertEqual(infer_domain("周界翻越检测"), "perimeter")
        self.assertEqual(infer_domain("人员离岗"), "personnel")
        self.assertEqual(infer_domain("车辆违停"), "vehicle")
        self.assertEqual(infer_domain("安全帽佩戴"), "safety")
        self.assertEqual(infer_domain("", "LINE_COUNT"), "perimeter")
        self.assertEqual(infer_domain("未分类算法"), "general")

    def test_add_saves_domain_and_open_index_returns_label(self):
        from app.views.AlgorithmView import algorithm_openAdd, algorithm_openIndex

        payload = {
            "name": "车辆区域测试",
            "domain": "vehicle",
            "flow_type": 1,
            "small_model_id": self.model.id,
            "target_labels": ["car"],
            "post_process": "AREA",
            "state": 1,
        }
        res = json.loads(algorithm_openAdd(self._post("/algorithm/openAdd", payload)).content)
        self.assertEqual(res["code"], 1000, res.get("msg"))
        biz = BizAlgorithmModel.objects.get(name="车辆区域测试")
        self.assertEqual(biz.domain, "vehicle")

        request = self.factory.get("/algorithm/openIndex")
        request.session = {"user": {"id": 1}}
        data = json.loads(algorithm_openIndex(request).content)["data"]
        row = [x for x in data if x["id"] == biz.id][0]
        self.assertEqual(row["domain"], "vehicle")
        self.assertEqual(row["domain_name"], "车辆通行")

        request = self.factory.get("/algorithm/openIndex?domain=personnel")
        request.session = {"user": {"id": 1}}
        data = json.loads(algorithm_openIndex(request).content)["data"]
        self.assertNotIn(biz.id, [x["id"] for x in data])

    def test_invalid_domain_falls_back_to_general(self):
        from app.views.AlgorithmView import algorithm_openAdd

        payload = {
            "name": "非法业务域测试",
            "domain": "not-a-domain",
            "flow_type": 1,
            "small_model_id": self.model.id,
            "target_labels": ["person"],
            "post_process": "AREA",
            "state": 1,
        }
        res = json.loads(algorithm_openAdd(self._post("/algorithm/openAdd", payload)).content)
        self.assertEqual(res["code"], 1000, res.get("msg"))
        self.assertEqual(BizAlgorithmModel.objects.get(name="非法业务域测试").domain, "general")
