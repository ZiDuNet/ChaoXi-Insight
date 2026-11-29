import queue
import time
import unittest
from unittest.mock import Mock, patch

from django.test import RequestFactory

from app.analysis.execution_plan import CameraExecutionPlan
from app.analysis.inference_pool import FrameInferenceExecutor, SharedInferenceDispatcher
from app.analysis.remote_detector import RemoteDetector
from app.analysis.tracker import IoUTracker
from app.utils.RequestUtils import request_scheme
from app.utils.ZLMediaKitApi import ZLMediaKitApi


class RequestSchemeTests(unittest.TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_http_domain_is_not_forced_to_https(self):
        request = self.factory.get(
            "/preview", HTTP_HOST="demo.example.com",
            HTTP_ORIGIN="http://demo.example.com",
        )
        self.assertEqual(request_scheme(request), "http")

    def test_forwarded_proto_wins_for_domain(self):
        request = self.factory.get(
            "/preview", HTTP_HOST="demo.example.com",
            HTTP_X_FORWARDED_PROTO="https", HTTP_ORIGIN="http://demo.example.com",
        )
        self.assertEqual(request_scheme(request), "https")

    def test_websocket_host_uses_ws_for_http_and_empty_for_https(self):
        config = Mock(
            externalHost="192.168.1.10", internalHost="127.0.0.1",
            mediaHttpPort=10002, safe="test", publicBaseUrl="",
            mediaPublicBaseUrl="",
        )
        api = ZLMediaKitApi(Mock(), config)
        self.assertEqual(
            api.get_wsHost(request_host="192.168.1.10", request_scheme="http"),
            "ws://192.168.1.10:10002",
        )
        self.assertEqual(
            api.get_wsHost(request_host="192.168.1.10", request_scheme="https"),
            "",
        )

    def test_http_domain_uses_same_origin_media_proxy(self):
        config = Mock(
            externalHost="192.168.1.10", internalHost="127.0.0.1",
            mediaHttpPort=10002, safe="test",
            publicBaseUrl="http://demo.example.com",
            mediaPublicBaseUrl="",
        )
        api = ZLMediaKitApi(Mock(), config)
        self.assertEqual(
            api.get_wsHost(request_host="demo.example.com", request_scheme="http"),
            "",
        )
        url = api.get_httpMp4Url(
            "live", "camera-1", request_host="demo.example.com",
            request_scheme="http",
        )
        self.assertTrue(
            url.startswith("http://demo.example.com/media/zlmedia/live/camera-1.live.mp4?")
        )

    def test_public_zlm_base_uses_direct_http_and_ws_urls(self):
        config = Mock(
            externalHost="192.168.1.10", internalHost="127.0.0.1",
            mediaHttpPort=10002, safe="test",
            publicBaseUrl="http://demo.example.com",
            mediaPublicBaseUrl="http://zlm.example.com/zlm",
        )
        api = ZLMediaKitApi(Mock(), config)
        self.assertEqual(
            api.get_wsHost(request_host="demo.example.com", request_scheme="http"),
            "ws://zlm.example.com/zlm",
        )
        self.assertEqual(
            api.get_wsMp4Url("live", "camera-1", request_host="demo.example.com",
                             request_scheme="http"),
            "ws://zlm.example.com/zlm/live/camera-1.live.mp4",
        )
        self.assertEqual(
            api.get_httpMp4Url("live", "camera-1", request_host="demo.example.com",
                               request_scheme="http"),
            "http://zlm.example.com/zlm/live/camera-1.live.mp4",
        )

    def test_https_page_with_http_zlm_base_falls_back_to_proxy(self):
        config = Mock(
            externalHost="192.168.1.10", internalHost="127.0.0.1",
            mediaHttpPort=10002, safe="test",
            publicBaseUrl="https://demo.example.com",
            mediaPublicBaseUrl="http://zlm.example.com",
        )
        api = ZLMediaKitApi(Mock(), config)
        self.assertEqual(
            api.get_wsHost(request_host="demo.example.com", request_scheme="https"),
            "",
        )
        url = api.get_httpMp4Url("live", "camera-1", request_host="demo.example.com",
                                 request_scheme="https")
        self.assertTrue(
            url.startswith("https://demo.example.com/media/zlmedia/live/camera-1.live.mp4?")
        )


class SharedInferenceDispatcherTests(unittest.TestCase):
    def test_router_routes_by_stream_id(self):
        dispatcher = SharedInferenceDispatcher(num_workers=1, start_workers=False)
        queue = dispatcher._ctx.Queue(maxsize=8)
        dispatcher.register_stream(7, queue)
        dispatcher.start()
        try:
            dispatcher.resp_queue.put({
                "stream_id": 7, "req_id": "r1", "ok": True, "detections": [],
            })
            msg = queue.get(timeout=3)
            self.assertEqual(msg["req_id"], "r1")
            self.assertEqual(msg["stream_id"], 7)
        finally:
            dispatcher.stop()

    def test_router_drops_unknown_stream_without_blocking(self):
        dispatcher = SharedInferenceDispatcher(num_workers=1, start_workers=False)
        responses = dispatcher._ctx.Queue(maxsize=8)
        dispatcher.register_stream(1, responses)
        dispatcher.start()
        try:
            dispatcher.resp_queue.put({"stream_id": 1, "req_id": "r1", "ok": True, "detections": []})
            self.assertEqual(responses.get(timeout=3)["req_id"], "r1")
            dispatcher.unregister_stream(1)
            dispatcher.resp_queue.put({"stream_id": 1, "req_id": "r2", "ok": True, "detections": []})
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and dispatcher.status()["dropped"] < 1:
                time.sleep(0.05)
            self.assertGreaterEqual(dispatcher.status()["dropped"], 1)
        finally:
            dispatcher.stop()


def _zone(zone_id, period, *models, post="AREA"):
    return {
        "id": zone_id,
        "detect_interval_sec": period,
        "coords": [(0, 0), (1, 0), (1, 1), (0, 1)],
        "absence_threshold": 1,
        "biz_algorithms": [{"id": model_id, "flow_type": 1, "small_model_id": model_id,
                            "target_labels": ["person"], "post_process": post} for model_id in models],
    }


class CameraExecutionPlanTests(unittest.TestCase):
    def test_independent_rates_and_shared_model(self):
        zones = [_zone(10, 0.5, 1), _zone(20, 2, 1, 2)]
        plan = CameraExecutionPlan(zones, [1, 2, 3], 10)
        due, models = plan.select(0.0, has_motion=False)
        self.assertEqual([entry.zone for entry in due], zones)
        self.assertEqual(models, {1, 2})
        self.assertEqual(plan.select(0.25, has_motion=False), ([], set()))
        due, models = plan.select(0.5, has_motion=False)
        self.assertEqual([entry.zone for entry in due], zones[:1])
        self.assertEqual(models, {1})
        self.assertEqual(plan.select(0.55, has_motion=True), ([], {3}))
        self.assertEqual(plan.select(2.0, has_motion=False)[1], {1, 2})
        self.assertEqual(plan.missed_slots, {10: 2, 20: 0})

    def test_motion_only_rules_skip_still_scene_but_dwell_and_absence_do_not(self):
        line = _zone(30, 1, 7, post="LINE_CROSS")
        dwell = _zone(31, 1, 8, post="DWELL")
        absence = _zone(32, 1, 9, post="ABSENCE")
        plan = CameraExecutionPlan([line, dwell, absence], [7, 8, 9], 10)
        due, models = plan.select(0.0, has_motion=False)
        self.assertEqual([entry.zone["id"] for entry in due], [31, 32])
        self.assertEqual(models, {8, 9})
        due, models = plan.select(1.0, has_motion=True)
        self.assertEqual([entry.zone["id"] for entry in due], [30, 31, 32])
        self.assertEqual(models, {7, 8, 9})

    def test_mixed_rule_zone_keeps_scheduled_sampling(self):
        zone = _zone(40, 1, 11, post="AREA")
        zone["biz_algorithms"].append(dict(zone["biz_algorithms"][0], id=12, post_process="LINE_CROSS"))
        plan = CameraExecutionPlan([zone], [11], 10)
        due, models = plan.select(0.0, has_motion=False)
        self.assertEqual([entry.zone["id"] for entry in due], [40])
        self.assertEqual(models, {11})


class FrameSourceTests(unittest.TestCase):
    def test_disconnect_uses_one_retry_clock_and_reports_source_grabs(self):
        from app.analysis.frames import FrameSource

        first, second = Mock(), Mock()
        image = object()
        for capture in (first, second):
            capture.get.return_value = 5
            capture.retrieve.return_value = (True, image)
        first.grab.side_effect = (True, False)
        source = FrameSource("rtsp://localhost/test", target_fps=5, reconnect_interval=3)
        with patch("app.analysis.frames.cv2.VideoCapture", side_effect=[first, second]) as open_capture, patch(
                "app.analysis.frames.time.monotonic", side_effect=[10, 11, 14]):
            self.assertEqual(source.read(), (True, image))
            self.assertEqual(source.read(), (False, None))
            self.assertEqual(source.read(), (False, None))
            self.assertEqual(source.read(), (True, image))
        self.assertEqual(open_capture.call_count, 2)
        first.release.assert_called_once()
        health = source.health_snapshot()
        self.assertEqual(health["source_grabbed_count"], 2)
        self.assertEqual(health["total_reconnects"], 1)
        source.close()


class FrameInferenceExecutorTests(unittest.TestCase):
    def test_identical_configs_reuse_forward_without_sharing_mutable_results(self):
        executor = FrameInferenceExecutor()
        model = Mock()
        model.infer_frame.return_value = [{"box": [0, 0, 10, 10], "label": "person", "score": 0.9}]
        specs = [{"id": 1, "model_file": "shared.onnx"}, {"id": 2, "model_file": "shared.onnx"}]
        with patch.object(executor, "_load", return_value=model) as load:
            results = executor.execute(object(), specs, time.monotonic() + 5)
        load.assert_called_once()
        model.infer_frame.assert_called_once()
        results[1]["detections"][0]["box"][0] = 99
        self.assertEqual(results[2]["detections"][0]["box"][0], 0)

    def test_threshold_mismatch_does_not_reuse_forward(self):
        executor = FrameInferenceExecutor()
        specs = [{"id": 1, "conf_threshold": 0.4}, {"id": 2, "conf_threshold": 0.8}]
        models = [Mock(), Mock()]
        for model in models:
            model.infer_frame.return_value = []
        with patch.object(executor, "_load", side_effect=models) as load:
            results = executor.execute(object(), specs, time.monotonic() + 5)
        self.assertEqual(load.call_count, 2)
        self.assertEqual(results[2], {"status": "ok", "detections": []})

    def test_expired_requests_do_not_load_models(self):
        executor = FrameInferenceExecutor()
        with patch.object(executor, "_load") as load:
            results = executor.execute(object(), [{"id": 1}], time.monotonic() - 1)
        self.assertEqual(results, {1: {"status": "expired"}})
        load.assert_not_called()

    def test_load_failure_isolated_and_retries_are_bounded(self):
        executor = FrameInferenceExecutor({"3": 1})
        model = Mock()
        model.infer_frame.return_value = []
        specs = [{"id": 1, "model_file": "unavailable"}, {"id": 2, "model_file": "ready"}, {"id": 3}]
        with patch.object(executor, "_load", side_effect=[RuntimeError("load"), model]) as load, self.assertLogs(
                "analysis.inference_pool", level="ERROR"):
            deadline = time.monotonic() + 5
            first = executor.execute(object(), specs, deadline)
            second = executor.execute(object(), specs, deadline)
        self.assertEqual(load.call_count, 2)
        self.assertEqual(first, second)
        self.assertEqual(first[1]["status"], "model_unavailable")
        self.assertEqual(first[2], {"status": "ok", "detections": []})
        self.assertEqual(first[3]["status"], "disabled")


class FrameTransportTests(unittest.TestCase):
    def test_worker_decodes_frame_once_for_multiple_models(self):
        import cv2
        import numpy as np
        from app.analysis.inference_pool import _inference_worker_loop

        requests = queue.Queue()
        responses = queue.Queue()
        model = Mock()
        model.infer_frame.return_value = []
        _, jpeg = cv2.imencode(".jpg", np.zeros((16, 16, 3), dtype=np.uint8))
        requests.put({"req_id": "r1", "stream_id": 7, "deadline": time.monotonic() + 5,
                      "jpeg": jpeg.tobytes(), "algorithms": [{"id": 1}, {"id": 2}]})
        requests.put(None)
        with patch.object(cv2, "imdecode", wraps=cv2.imdecode) as decode, patch.object(
                FrameInferenceExecutor, "_load", return_value=model):
            _inference_worker_loop(requests, responses, 0)
        decode.assert_called_once()
        model.infer_frame.assert_called_once()
        self.assertEqual({responses.get_nowait()["model_id"] for _ in range(2)}, {1, 2})

    def test_one_payload_and_partial_result_on_deadline(self):
        import threading
        import cv2
        import numpy as np

        requests = queue.Queue()
        responses = queue.Queue()
        detectors = [RemoteDetector({"id": model_id}, requests, responses, timeout=0.3, stream_id=7)
                     for model_id in (1, 2)]
        submitted = []

        def worker():
            request = requests.get(timeout=2)
            submitted.append(request)
            responses.put({"req_id": request["req_id"], "ok": True, "model_id": 1,
                           "outcome": {"status": "ok", "detections": []}})

        thread = threading.Thread(target=worker)
        thread.start()
        with patch.object(cv2, "imencode", wraps=cv2.imencode) as encode:
            results = detectors[0].detect_frame(np.zeros((16, 16, 3), dtype=np.uint8), detectors, time.monotonic())
        detectors[0].close()
        thread.join(timeout=2)
        encode.assert_called_once()
        self.assertEqual(len(submitted), 1)
        self.assertEqual([algo["id"] for algo in submitted[0]["algorithms"]], [1, 2])
        self.assertEqual(results[1], {"status": "ok", "detections": []})
        self.assertEqual(results[2], {"status": "timeout"})

    def test_full_queue_is_overload_not_empty_detection(self):
        import numpy as np

        requests = queue.Queue(1)
        requests.put_nowait({})
        detector = RemoteDetector({"id": 1}, requests, queue.Queue(), timeout=1)
        result = detector.detect_frame(np.zeros((16, 16, 3), dtype=np.uint8), [detector], time.monotonic())
        detector.close()
        self.assertEqual(result[1], {"status": "overloaded"})


class ObservationTests(unittest.TestCase):
    def test_distinct_rules_on_same_track_can_both_alarm(self):
        from app.analysis.pipeline import CameraPipeline

        zone = _zone(10, 1, 1)
        zone["biz_algorithms"].append(dict(zone["biz_algorithms"][0], id=2, flow_type=3))
        pipeline = CameraPipeline(1, "camera", "", zone_polygons=[zone], on_event=Mock())
        pipeline._last_h, pipeline._last_w = 100, 100
        pipeline._save_alarm_snapshot = Mock(return_value="snapshot.jpg")
        outcomes = {1: {"status": "ok", "detections": [
            {"box": [10, 10, 30, 30], "label": "person", "score": 0.9},
        ]}}
        with patch.object(pipeline, "_infer_models", return_value=outcomes), patch.object(
                pipeline, "_llm_verify_track", return_value=True) as verify:
            pipeline._process_frame(object())
        verify.assert_called_once()
        alarms = [call.args[0] for call in pipeline._on_event.call_args_list if call.args[0].get("biz_algorithm_id")]
        self.assertEqual([alarm["biz_algorithm_id"] for alarm in alarms], [1, 2])

    def test_reload_applies_new_zone_plan_on_analysis_thread(self):
        from app.analysis.pipeline import CameraPipeline

        pipeline = CameraPipeline(1, "camera", "", zone_polygons=[_zone(10, 1, 1)])
        pipeline.set_zone_polygons([_zone(20, 0.5, 2)], analyze_fps=2)
        self.assertEqual(pipeline.zone_polygons[0]["id"], 10)
        pipeline._apply_pending_config()
        self.assertEqual(pipeline._execution_plan.select(0, False)[1], {2})
        self.assertEqual(pipeline.analyze_fps, 2)

    def test_track_identity_is_model_scoped_and_skips_do_not_age_tracks(self):
        tracker = IoUTracker(max_missed=1)
        inputs = [{"algorithm_id": model_id, "box": [0, 0, 10, 10], "label": "person", "score": 0.9}
                  for model_id in (1, 2)]
        active, _, _, _ = tracker.update(inputs, 1, {1, 2})
        self.assertEqual({track["algorithm_id"] for track in active}, {1, 2})
        _, ended, _, _ = tracker.update([], 2, {2})
        self.assertEqual(ended, [active[1]["track_id"]])
        self.assertEqual(tracker.all_active()[0].algorithm_id, 1)

    def test_missing_model_does_not_trigger_absence_or_suppress_healthy_rule(self):
        from app.analysis.pipeline import CameraPipeline

        zones = [_zone(10, 1, 1, post="ABSENCE"), _zone(20, 1, 1, 2)]
        pipeline = CameraPipeline(1, "camera", "", zone_polygons=zones, analyze_fps=1,
                                  on_event=Mock())
        pipeline._last_h, pipeline._last_w = 100, 100
        pipeline._save_alarm_snapshot = Mock(return_value="snapshot.jpg")
        pipeline._zone_last_present_ts[(10, 1)] = time.time() - 30
        outcomes = {1: {"status": "timeout"}, 2: {"status": "ok", "detections": [
            {"box": [10, 10, 30, 30], "label": "person", "score": 0.9},
        ]}}
        with patch.object(pipeline, "_infer_models", return_value=outcomes):
            pipeline._process_frame(object(), time.monotonic())
        self.assertNotIn((10, 1), pipeline._zone_last_present_ts)
        alarms = [call.args[0] for call in pipeline._on_event.call_args_list if call.args[0].get("biz_algorithm_id")]
        self.assertEqual([alarm["biz_algorithm_id"] for alarm in alarms], [2])
        self.assertTrue(pipeline.status()["inference_degraded"])
