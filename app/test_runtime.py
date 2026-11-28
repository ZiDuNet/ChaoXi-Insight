import queue
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

import numpy as np
from django.test import TestCase as DatabaseTestCase, RequestFactory

from app.analysis.alarm_spool import AlarmSpool, AsyncAlarmSink
from app.analysis.inference_pool import (
    FrameInferenceExecutor,
    InferenceProcessPool,
    SharedInferenceDispatcher,
    _inference_worker_loop,
)
from app.analysis.model_scheduler import FairModelQueue
from app.analysis.remote_detector import RemoteDetector
from app.bootstrap import bootstrap_media


class BootstrapDecisionTests(TestCase):
    def test_online_unbound_stream_is_unconfigured_not_stopped(self):
        from app.services.runtime_status import _classify

        self.assertEqual(_classify(None, True, 0),
                         ("unconfigured", "已接入，但还没有布控规则"))
        self.assertEqual(_classify(None, True, 1),
                         ("stopped", "分析进程未上报该摄像头"))

    def test_plain_dev_runserver_keeps_compatibility_owner(self):
        from app.runtime_bootstrap import resolve_bootstrap

        decision = resolve_bootstrap(
            [".venv/bin/python", "manage.py", "runserver", "127.0.0.1:10001", "--noreload"],
            {"RUN_MAIN": "true"}, main_worker=True)
        self.assertEqual(decision.mode, "dev-all")
        self.assertTrue(decision.start_web_services)
        self.assertTrue(decision.local_analysis_owner)
        self.assertTrue(decision.start_alarm_services)


    def test_socket_is_authoritative_over_owner_flag(self):
        from app.runtime_bootstrap import resolve_bootstrap

        decision = resolve_bootstrap(
            ["manage.py", "runserver", "127.0.0.1:10001", "--noreload"],
            {"CHAOXI_RUNTIME_OWNER": "1", "CHAOXI_ANALYSIS_SOCKET": "/tmp/a.sock"},
            main_worker=True)
        self.assertEqual(decision.mode, "web")
        self.assertFalse(decision.local_analysis_owner)
        self.assertFalse(decision.start_alarm_services)

    def test_all_mode_requires_explicit_owner_and_no_socket(self):
        from app.runtime_bootstrap import resolve_bootstrap

        decision = resolve_bootstrap(
            ["manage.py", "runserver", "127.0.0.1:10001", "--noreload"],
            {"CHAOXI_RUNTIME_OWNER": "1"}, main_worker=True)
        self.assertEqual(decision.mode, "all")
        self.assertTrue(decision.local_analysis_owner)
        self.assertTrue(decision.start_alarm_services)

    def test_management_commands_never_bootstrap_services(self):
        from app.runtime_bootstrap import resolve_bootstrap

        for command in ("test", "check", "migrate", "run_analysis_runtime"):
            decision = resolve_bootstrap(
                ["manage.py", command], {"CHAOXI_RUNTIME_OWNER": "1"}, main_worker=True)
            self.assertEqual(decision.mode, "skip")
            self.assertFalse(decision.start_web_services)

    def test_reloader_parent_does_not_bootstrap(self):
        from app.runtime_bootstrap import resolve_bootstrap

        decision = resolve_bootstrap(
            ["manage.py", "runserver", "127.0.0.1:10001"],
            {"CHAOXI_RUNTIME_OWNER": "1"}, main_worker=False)
        self.assertEqual(decision.mode, "skip")

    def test_web_dev_marker_never_owns_analysis(self):
        from app.runtime_bootstrap import resolve_bootstrap

        decision = resolve_bootstrap(
            ["manage.py", "runserver", "127.0.0.1:10001", "--noreload"],
            {"CHAOXI_WEB_ONLY": "1"}, main_worker=True)
        self.assertEqual(decision.mode, "web-dev")
        self.assertTrue(decision.start_web_services)
        self.assertFalse(decision.local_analysis_owner)

    def test_gunicorn_web_bootstrap_serves_media_without_analysis_owner(self):
        from app.runtime_bootstrap import resolve_bootstrap

        decision = resolve_bootstrap(
            ["gunicorn", "framework.wsgi:application", "--workers", "1"],
            {"CHAOXI_WEB_BOOTSTRAP": "1", "CHAOXI_ANALYSIS_SOCKET": "/tmp/a.sock"},
            main_worker=False)
        self.assertEqual(decision.mode, "web")
        self.assertTrue(decision.start_web_services)
        self.assertFalse(decision.local_analysis_owner)


class RuntimeGuardTests(TestCase):
    def setUp(self):
        from app.analysis import runtime_guard

        self.guard = runtime_guard
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.object(runtime_guard, "_registry_path",
                               return_value=os.path.join(self.directory.name, "children.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_registered_child_is_reaped_only_after_its_owner_dies(self):
        import subprocess
        import sys

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.guard.register_child(child.pid, "pipeline")

        # The owner is this live process, so the sweep must leave it alone.
        self.assertEqual(self.guard.reap_orphans(), 0)
        self.assertIsNone(child.poll())

        children = self.guard._load()
        children[str(child.pid)]["owner"] = {"pid": 999999, "start": 1}
        self.guard._save(children)
        self.assertEqual(self.guard.reap_orphans(), 1)
        child.wait(timeout=5)
        self.assertIsNotNone(child.poll())
        self.assertNotIn(str(child.pid), self.guard._load())

    def test_pid_reuse_does_not_kill_an_unrelated_process(self):
        import subprocess
        import sys

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.guard.register_child(child.pid, "pipeline")
        children = self.guard._load()
        children[str(child.pid)]["owner"] = {"pid": 999999, "start": 1}
        # Record a stale start time: the pid now belongs to something else.
        children[str(child.pid)]["start"] = 1
        self.guard._save(children)

        self.assertEqual(self.guard.reap_orphans(), 0)
        self.assertIsNone(child.poll())
        self.guard.forget_child(child.pid)

    def test_records_for_dead_children_are_dropped(self):
        # Without pruning, the registry grows on every restart forever.
        self.guard.register_child(999998, "pipeline")
        children = self.guard._load()
        children["999998"]["owner"] = {"pid": 999999, "start": 1}
        self.guard._save(children)

        self.assertEqual(self.guard.reap_orphans(), 0)
        self.assertNotIn("999998", self.guard._load())

    def test_registered_workers_are_never_treated_as_trackers(self):
        # Every spawn child carries ``tracker_fd=``; only the registry tells a
        # real worker from a leftover tracker. Registered pids must survive
        # the tracker sweep even when their owner record looks stale.
        import subprocess
        import sys

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.guard.register_child(child.pid, "pipeline")
        children = self.guard._load()
        children[str(child.pid)]["owner"] = {"pid": 999999, "start": 1}
        self.guard._save(children)
        # Only this pid looks like a tracker; a blanket patch would make every
        # process on the box (including the test runner) match.
        real_read = self.guard._read_cmdline

        def fake_read(pid):
            if int(pid) == child.pid:
                return "python -c multiprocessing.spawn tracker_fd=1"
            return real_read(pid)

        with patch.object(self.guard, "_read_cmdline", side_effect=fake_read):
            self.guard._reap_orphan_trackers()
        self.assertIsNone(child.poll())

    def test_stale_rings_are_removed_but_live_ones_kept(self):
        live = os.path.join(self.directory.name, "chaoxi-ring-%d-1-0-abc" % os.getpid())
        dead = os.path.join(self.directory.name, "chaoxi-ring-999999-1-0-abc")
        for path in (live, dead):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("ring")

        self.assertEqual(self.guard.cleanup_stale_rings(self.directory.name), 1)
        self.assertTrue(os.path.exists(live))
        self.assertFalse(os.path.exists(dead))


class ZoneFreshnessTests(TestCase):
    """A single missed sampling slot must not mark the whole camera unhealthy."""

    def _pipeline(self):
        from app.analysis.pipeline import CameraPipeline

        zones = [{"id": 7, "detect_interval_sec": 1, "detect_frames": 2,
                  "points": [[0, 0], [0.5, 0], [0.5, 0.5]],
                  "biz_algorithms": [{"id": 1, "flow_type": 1, "small_model_id": 3}]}]
        pipeline = CameraPipeline(1, "camera", "", zone_polygons=zones, analyze_fps=2,
                                  on_event=Mock())
        pipeline._running = True
        pipeline._start_ts = time.time() - 60
        pipeline._last_frame_ts = time.time()
        pipeline._last_h, pipeline._last_w = 100, 100
        return pipeline

    def test_one_missed_slot_is_not_degraded(self):
        pipeline = self._pipeline()
        start = time.monotonic() - 2.0
        pipeline._execution_plan.select(start, True)
        pipeline._execution_plan.select(time.monotonic(), True)
        pipeline._model_health = {"3": {"status": "ok", "updated_at": time.time(),
                                        "last_success_at": time.time(), "counts": {"ok": 10}}}
        pipeline._zone_health = {"7": {"status": "ok", "updated_at": time.time(),
                                       "last_success_at": time.time(),
                                       "target_fps": 2.0, "counts": {"ok": 10}}}
        status = pipeline.status()
        self.assertEqual(status["inference_zones"]["7"]["status"], "ok")
        self.assertFalse(status["inference_degraded"])

    def test_several_missed_slots_are_flagged(self):
        pipeline = self._pipeline()
        pipeline._execution_plan.select(time.monotonic() - 10, True)
        pipeline._model_health = {"3": {"status": "ok", "updated_at": time.time(),
                                        "last_success_at": time.time(), "counts": {"ok": 10}}}
        pipeline._zone_health = {"7": {"status": "ok", "updated_at": time.time(),
                                       "last_success_at": time.time(),
                                       "target_fps": 2.0, "counts": {"ok": 10}}}
        status = pipeline.status()
        self.assertEqual(status["inference_zones"]["7"]["status"], "stale")
        self.assertTrue(status["inference_degraded"])

    def test_motion_gated_rule_does_not_accumulate_missed_slots(self):
        # A perimeter line rule only samples when something moves.  Skipping a
        # still scene is by design, so those slots must not be reported as
        # dropped samples.
        from app.analysis.execution_plan import CameraExecutionPlan

        zones = [{"id": 9, "detect_interval_sec": 1, "detect_frames": 1,
                  "biz_algorithms": [{"id": 1, "flow_type": 1, "small_model_id": 3,
                                      "post_process": "LINE_CROSS"}]}]
        plan = CameraExecutionPlan(zones, [3], 1)
        plan.select(1000.0, True)
        due, _models = plan.select(1030.0, True)
        self.assertEqual(len(due), 1)
        self.assertEqual(plan.missed_slots.get(9, 0), 0)

    def test_motion_only_zone_in_a_still_scene_is_idle_not_degraded(self):
        # A perimeter-intrusion rule never runs while nothing moves. Marking
        # that as "stale" made a calm yard report unhealthy forever.
        from app.analysis.pipeline import CameraPipeline

        zones = [{"id": 8, "detect_interval_sec": 1, "detect_frames": 2,
                  "points": [[0, 0], [0.5, 0], [0.5, 0.5]],
                  "biz_algorithms": [{"id": 1, "flow_type": 1, "small_model_id": 3,
                                      "post_process": "LINE_CROSS"}]}]
        pipeline = CameraPipeline(1, "camera", "", zone_polygons=zones, analyze_fps=2,
                                  on_event=Mock())
        pipeline._running = True
        pipeline._start_ts = time.time() - 60
        pipeline._last_frame_ts = time.time()
        pipeline._last_h, pipeline._last_w = 100, 100
        pipeline._model_health = {"3": {"status": "ok", "updated_at": time.time(),
                                        "last_success_at": time.time(), "counts": {"ok": 10}}}
        pipeline._zone_health = {"8": {"status": "stale", "updated_at": time.time() - 30,
                                       "last_success_at": time.time() - 30,
                                       "target_fps": 2.0, "counts": {"ok": 10}}}
        status = pipeline.status()
        self.assertEqual(status["inference_zones"]["8"]["status"], "idle")
        self.assertFalse(status["inference_degraded"])
        self.assertEqual(status["inference_state"], "idle")

    def test_llm_verification_never_blocks_the_analysis_loop(self):
        # A 30s multimodal call inline would freeze sampling for the whole
        # camera; the analysis thread must return immediately instead.
        from app.analysis.pipeline import CameraPipeline

        pipeline = CameraPipeline(1, "camera", "", analyze_fps=2, on_event=Mock())
        release = threading.Event()
        started = threading.Event()

        class SlowLLM:
            def __init__(self, *args, **kwargs):
                pass

            def infer(self, prompt, payload):
                started.set()
                release.wait(5)
                return "no"

            @staticmethod
            def check_happen(result, validate):
                return False

        zone = {"id": 9, "coords": [[0, 0], [1, 0], [1, 1]]}
        rule = {"id": 4, "llm": {"api_url": "http://x", "timeout": 30}}
        import numpy as np

        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        begin = time.monotonic()
        with patch("app.utils.LLMUtils.LLMUtils", SlowLLM):
            pipeline._start_llm_verification((9, 4), frame, [0, 0, 10, 10], zone, rule, time.time())
            elapsed = time.monotonic() - begin
            self.assertLess(elapsed, 0.5)
            self.assertTrue(started.wait(2))
            # A second attempt while one is in flight must not spawn another.
            pipeline._start_llm_verification((9, 4), frame, [0, 0, 10, 10], zone, rule, time.time())
            self.assertEqual(len(pipeline._llm_pending), 1)
        release.set()
        deadline = time.monotonic() + 3
        while pipeline._llm_pending and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(pipeline._llm_pending)
        self.assertIn((9, 4), pipeline._llm_zone_last_ts)


class BootstrapLockTests(TestCase):
    def test_second_process_lease_is_rejected_and_released(self):
        from app.runtime_bootstrap import acquire_bootstrap_lock

        with TemporaryDirectory() as directory:
            env = {"CHAOXI_RUNTIME_DIR": directory}
            first = acquire_bootstrap_lock(env)
            self.assertIsNotNone(first)
            try:
                if os.name == "posix":
                    self.assertIsNone(acquire_bootstrap_lock(env))
            finally:
                first.close()
            second = acquire_bootstrap_lock(env)
            self.assertIsNotNone(second)
            second.close()


class LocalOwnerGuardTests(TestCase):
    def test_web_only_marker_returns_unavailable_manager(self):
        from app.analysis.manager import AnalysisManager

        env = {key: value for key, value in os.environ.items()
               if key not in ("CHAOXI_ANALYSIS_SOCKET", "CHAOXI_ANALYSIS_DISABLED")}
        env["CHAOXI_ANALYSIS_DISABLED"] = "1"
        with patch.dict(os.environ, env, clear=True):
            manager = AnalysisManager()
        with self.assertRaises(RuntimeError):
            manager.runtime_config()


class MediaBootstrapTests(TestCase):
    def test_proxies_and_recording_wait_for_media(self):
        config = Mock(autoStartMedia=True, autoAddStreamProxy=True, recordingEnabled=True, autoAddStreamProxySleep=0)
        sequence = Mock()
        sequence.media.start.return_value = (True, "started")
        sequence.media.api_alive.side_effect = (False, True)
        sequence.restore.return_value = (True, "restored")
        with patch("app.bootstrap.time.sleep"):
            self.assertTrue(bootstrap_media(config, sequence.media, sequence.restore, sequence.record))
        self.assertEqual([call[0] for call in sequence.mock_calls],
                         ["media.start", "media.api_alive", "media.api_alive", "record", "restore"])

    def test_unavailable_media_does_not_attempt_restore(self):
        config = Mock(autoStartMedia=False, autoAddStreamProxy=True, recordingEnabled=True)
        media = Mock()
        media.api_alive.return_value = False
        restore, record = Mock(), Mock()
        with self.assertLogs("app.bootstrap", "ERROR"):
            self.assertFalse(bootstrap_media(config, media, restore, record, ready_timeout=0))
        restore.assert_not_called()
        record.assert_not_called()

    def test_pipeline_reports_configuration_only_after_applying_it(self):
        from app.analysis.pipeline import CameraPipeline

        pipeline = CameraPipeline(1, "cam", "", config_revision="first")
        pipeline.set_zone_polygons([], config_revision="next")
        self.assertEqual(pipeline.status()["applied_config_revision"], "first")
        self.assertIsNone(pipeline.status()["last_frame_at"])
        pipeline._apply_pending_config()
        state = pipeline.status()
        self.assertEqual(state["applied_config_revision"], "next")
        self.assertEqual(state["inference_state"], "not_observed")
        self.assertGreater(state["heartbeat_at"], 0)

    def test_incremental_zone_reload_keeps_unchanged_runtime_state(self):
        from app.analysis.pipeline import CameraPipeline

        def zone(zone_id, name, interval=5.0):
            return {"id": zone_id, "name": name, "coords": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.4]],
                    "is_required": 1, "loiter_threshold": 0, "detect_interval_sec": interval,
                    "detect_frames": 1, "biz_algorithms": [{
                        "id": 10 + zone_id, "flow_type": 1, "post_process": "AREA",
                        "small_model_id": 1, "rule_version": "v1"}]}

        pipeline = CameraPipeline(1, "cam", "", zone_polygons=[zone(1, "old")], config_revision="first")
        pipeline._zone_health = {"1": {"status": "ok", "updated_at": time.time(), "counts": {"ok": 4}}}
        pipeline._apply_pending_config()
        pipeline.set_zone_polygons([zone(1, "old"), zone(2, "new")], config_revision="second")
        pipeline._apply_pending_config()
        state = pipeline.status()
        # The untouched rule must keep reporting its real health instead of
        # being wiped back to "waiting for first frame" by an unrelated add.
        self.assertEqual(state["inference_zones"]["1"]["status"], "ok")
        self.assertEqual(state["inference_zones"]["2"]["status"], "pending")
        self.assertIsNotNone(state["inference_zones"]["2"]["added_at"])

    def test_zone_edit_resets_only_the_edited_rule(self):
        from app.analysis.pipeline import CameraPipeline

        def zone(zone_id, interval):
            return {"id": zone_id, "name": "z%s" % zone_id,
                    "coords": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.4]],
                    "is_required": 1, "loiter_threshold": 0, "detect_interval_sec": interval,
                    "detect_frames": 1, "biz_algorithms": [{
                        "id": 10, "flow_type": 1, "post_process": "AREA",
                        "small_model_id": 1, "rule_version": "v1"}]}

        pipeline = CameraPipeline(1, "cam", "", zone_polygons=[zone(1, 1.0), zone(2, 5.0)])
        pipeline._zone_health = {
            "1": {"status": "ok", "updated_at": time.time()},
            "2": {"status": "ok", "updated_at": time.time()},
        }
        pipeline._area_alarm_last_ts = {(7, 1, 10): 100.0, (7, 2, 10): 100.0}
        pipeline.set_zone_polygons([zone(1, 1.0), zone(2, 2.0)], config_revision="edit")
        pipeline._apply_pending_config()
        self.assertEqual(pipeline._zone_health["1"]["status"], "ok")
        self.assertNotIn("2", pipeline._zone_health)
        self.assertIn((7, 1, 10), pipeline._area_alarm_last_ts)
        self.assertNotIn((7, 2, 10), pipeline._area_alarm_last_ts)


class SchedulerTests(TestCase):
    def test_remote_transport_uses_model_long_side(self):
        from app.analysis.remote_detector import RemoteDetector

        square = RemoteDetector({"id": 1, "input_width": 640, "input_height": 640}, None, None)
        wide = RemoteDetector({"id": 2, "input_width": 1280, "input_height": 720}, None, None)
        self.assertEqual(square._max_side(), 640)
        self.assertEqual(wide._max_side(), 1280)

    def test_scheduler_batches_same_forward_across_cameras(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False, batch_size=3)
        requests = queue.Queue()
        dispatcher._worker_channels[0] = (requests, Mock(is_alive=lambda: True))
        dispatcher._accepting = True
        spec = {"id": 7, "model_file": "shared.pt", "inference_engine": "yolo_pytorch",
                "algorithm_type": "yolo11", "task_type": "detect", "device": "cpu",
                "input_width": 640, "input_height": 640, "labels": ["person"]}
        deadline = time.monotonic() + 5
        for stream_id in (1, 2, 3):
            dispatcher.register_stream(stream_id, queue.Queue())
            dispatcher._admit_locked({"stream_id": stream_id, "req_id": "r%s" % stream_id,
                                      "deadline": deadline, "algorithms": [spec]})
        dispatcher._dispatch_locked()
        message = requests.get_nowait()
        self.assertEqual(len(message["batch"]), 3)
        self.assertEqual({task["stream_id"] for task in message["batch"]}, {1, 2, 3})
        self.assertEqual(dispatcher._busy[0]["task_ids"],
                         {task["task_id"] for task in message["batch"]})

    def test_executor_batches_frames_into_one_engine_call(self):
        import numpy as np

        class BatchEngine(object):
            def __init__(self):
                self.calls = []

            def supports_batch(self):
                return True

            def max_batch_size(self):
                return 4

            def infer_batch(self, frames):
                self.calls.append(len(frames))
                return [[{"label": "person", "box": [1, 1, 4, 4], "score": 0.9}] for _ in frames]

        engine = BatchEngine()
        executor = FrameInferenceExecutor()
        spec = {"id": 7, "model_file": "shared.pt", "inference_engine": "yolo_pytorch",
                "algorithm_type": "yolo11", "task_type": "detect", "device": "cpu",
                "input_width": 640, "input_height": 640, "labels": ["person"]}
        frames = [np.zeros((32, 32, 3), dtype=np.uint8), np.zeros((32, 32, 3), dtype=np.uint8)]
        with patch.object(executor, "_engine_for", return_value=engine):
            results = executor.execute_batch(frames, [[spec], [spec]],
                                             [time.monotonic() + 5, time.monotonic() + 5])
        self.assertEqual(engine.calls, [2])
        self.assertEqual([result[7]["status"] for result in results], ["ok", "ok"])

    def test_executor_respects_static_batch_one_without_failed_batch(self):
        import numpy as np

        class StaticEngine(object):
            def __init__(self):
                self.calls = []
                self.batch_calls = 0

            def supports_batch(self):
                return False

            def max_batch_size(self):
                return 1

            def forward_frame(self, frame, timing=None):
                self.calls.append(frame.shape)
                return [np.zeros((1, 1, 4), dtype=np.float32)]

            def decode_frame(self, outputs, shape, labels=None, conf_threshold=None, iou_threshold=None):
                return []

            def infer_frame(self, frame):
                self.calls.append(frame.shape)
                return []

            def infer_batch(self, frames):
                self.batch_calls += 1
                return [[] for _ in frames]

        engine = StaticEngine()
        executor = FrameInferenceExecutor()
        spec = {"id": 9, "model_file": "static.onnx", "inference_engine": "onnxruntime",
                "algorithm_type": "yolo11", "task_type": "detect", "device": "cpu",
                "input_width": 320, "input_height": 320, "labels": ["person"]}
        frames = [np.zeros((16, 16, 3), dtype=np.uint8) for _ in range(4)]
        with patch.object(executor, "_engine_for", return_value=engine):
            results = executor.execute_batch(frames, [[spec] for _ in frames],
                                             [time.monotonic() + 5] * len(frames))
        self.assertEqual(engine.batch_calls, 0)
        self.assertEqual(len(engine.calls), 4)
        self.assertEqual([result[9]["status"] for result in results], ["ok"] * 4)

    def test_executor_splits_chunks_by_engine_batch_limit(self):
        import numpy as np

        class LimitedEngine(object):
            def __init__(self):
                self.calls = []
                self.single_calls = 0

            def supports_batch(self):
                return True

            def max_batch_size(self):
                return 2

            def infer_batch(self, frames):
                self.calls.append(len(frames))
                return [[] for _ in frames]

            def infer_frame(self, frame):
                self.single_calls += 1
                return []

        engine = LimitedEngine()
        executor = FrameInferenceExecutor()
        spec = {"id": 4, "model_file": "limited.onnx", "inference_engine": "onnxruntime",
                "algorithm_type": "yolo11", "task_type": "detect", "device": "cpu",
                "input_width": 320, "input_height": 320, "labels": ["person"]}
        frames = [np.zeros((16, 16, 3), dtype=np.uint8) for _ in range(5)]
        with patch.object(executor, "_engine_for", return_value=engine):
            results = executor.execute_batch(frames, [[spec] for _ in frames],
                                             [time.monotonic() + 5] * len(frames))
        self.assertEqual(engine.calls, [2, 2, 1])
        self.assertEqual(engine.single_calls, 0)
        self.assertEqual([result[4]["status"] for result in results], ["ok"] * 5)

    def test_scheduler_caps_batch_by_reported_artifact_limit(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False, batch_size=4)
        requests = queue.Queue()
        dispatcher._worker_channels[0] = (requests, Mock(is_alive=lambda: True))
        dispatcher._placements[0] = [{"placement_key": "k", "max_batch": 1}]
        dispatcher._accepting = True
        spec = {"id": 7, "model_file": "static.onnx", "inference_engine": "onnxruntime",
                "algorithm_type": "yolo11", "task_type": "detect", "device": "cpu",
                "input_width": 320, "input_height": 320, "labels": ["person"]}
        deadline = time.monotonic() + 5
        dispatcher.register_stream(1, queue.Queue())
        dispatcher._admit_locked({"stream_id": 1, "req_id": "r1", "deadline": deadline,
                                  "algorithms": [spec], "placement_key": "k"})
        batch = dispatcher._collect_batch_locked(next(iter(dispatcher._pending.tasks())), 0)
        self.assertEqual(len(batch), 1)

    def test_new_install_defaults_to_fair_model_scheduler_and_shared_memory(self):
        import json
        from app.utils.Config import Config

        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"safe": "test"}), encoding="utf-8")
            config = Config(str(path))
            self.assertEqual(config.analysisSchedulerMode, "model_fair")
            self.assertEqual(config.analysisFrameTransport, "shm")

    def test_scheduler_capacity_settings_survive_web_config_round_trip(self):
        import json
        from app.utils.Config import Config

        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({
                "analysisQueueSize": 128, "analysisPerStreamPending": 16, "analysisWorkerModelCache": 16,
            }), encoding="utf-8")
            config = Config(str(path))
            config.save_from_web({
                "analysisQueueSize": "256", "analysisPerStreamPending": "8", "analysisWorkerModelCache": "32",
                "analysisBatchSize": "6",
            })
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((saved["analysisQueueSize"], saved["analysisPerStreamPending"],
                              saved["analysisWorkerModelCache"], saved["analysisBatchSize"]), (256, 8, 32, 6))
            self.assertEqual((config.analysisQueueSize, config.analysisPerStreamPending,
                              config.analysisWorkerModelCache, config.analysisBatchSize), (256, 8, 32, 6))

    def test_onnx_profiles_share_forward_but_not_thresholds_or_versions(self):
        import numpy as np
        from app.analysis.engines.onnx_engine import OnnxEngine

        base = {"model_file": "shared.onnx", "inference_engine": "onnxruntime", "algorithm_type": "yolo5",
                "labels": ["person"], "revision": 4}
        low = dict(base, id=1, conf_threshold=0.4)
        high = dict(base, id=2, conf_threshold=0.8)
        different = dict(base, id=3, revision=5)
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False)
        dispatcher._worker_channels[0] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._accepting = True
        dispatcher.register_stream(1, queue.Queue())
        deadline = time.monotonic() + 5
        dispatcher._admit_locked({"stream_id": 1, "req_id": "req", "deadline": deadline,
                                  "algorithms": [low, high, different]})
        self.assertEqual(dispatcher._pending.size, 2)
        self.assertEqual(dispatcher._pending.pop()["algorithms"], [low, high])

        engine = OnnxEngine(algorithm_type="yolo5", labels=["person"])
        forward = Mock(return_value=[np.array([[[20, 20, 10, 10, 0.9, 0.7]]], dtype=np.float32)])
        executor = FrameInferenceExecutor()
        frame = np.zeros((640, 640, 3), dtype=np.uint8)
        with patch.object(executor, "_load", return_value=engine) as load, patch.object(engine, "forward_frame", forward):
            outcomes = executor.execute(frame, [low, high], deadline)
            self.assertEqual(load.call_count, 1)
            self.assertEqual(forward.call_count, 1)
            self.assertEqual(outcomes[1]["detections"][0]["label"], "person")
            self.assertEqual(outcomes[2], {"status": "ok", "detections": []})
            executor.execute(frame, [high], deadline)
            self.assertEqual(load.call_count, 1)
            self.assertEqual(forward.call_count, 2)

        first = dict(low, artifact_digest="a" * 64)
        same_weights = dict(high, revision=5, artifact_digest="a" * 64)
        different_weights = dict(high, revision=6, artifact_digest="b" * 64)
        dispatcher._admit_locked({"stream_id": 1, "req_id": "next", "deadline": deadline,
                                  "algorithms": [first, same_weights, different_weights]})
        self.assertEqual(dispatcher._pending.pop()["algorithms"], [different])
        self.assertEqual(dispatcher._pending.pop()["algorithms"], [first, same_weights])
        self.assertEqual(dispatcher._pending.pop()["algorithms"], [different_weights])

    def test_fair_rotation_capacity_and_deadlines(self):
        tasks = FairModelQueue(capacity=3, per_stream=2)
        self.assertTrue(tasks.push("camera1", {"name": "a", "deadline": 10}))
        self.assertTrue(tasks.push("camera1", {"name": "b", "deadline": 10}))
        self.assertFalse(tasks.push("camera1", {"name": "rejected"}))
        self.assertTrue(tasks.push("camera2", {"name": "c", "deadline": 10}))
        self.assertFalse(tasks.push("camera3", {"name": "rejected"}))
        self.assertEqual([tasks.pop()["name"], tasks.pop()["name"]], ["a", "c"])
        self.assertEqual(tasks.expire(10), [{"name": "b", "deadline": 10}])
        self.assertEqual(tasks.size, 0)

    def test_two_workers_can_take_two_models_from_same_frame_and_dedup_identical(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False)
        channels = [queue.Queue(1), queue.Queue(1)]
        for worker_id, requests in enumerate(channels):
            dispatcher._worker_channels[worker_id] = (requests, Mock(is_alive=lambda: True))
        dispatcher._accepting = True
        dispatcher.register_stream(1, queue.Queue())
        message = {"stream_id": 1, "req_id": "req", "deadline": time.monotonic() + 3,
                   "algorithms": [{"id": 1, "model_file": "a"}, {"id": 2, "model_file": "b"},
                                  {"id": 3, "model_file": "a"}]}
        dispatcher._admit_locked(message)
        dispatcher._dispatch_locked()
        self.assertEqual([[spec["id"] for spec in channel.get_nowait()["algorithms"]] for channel in channels],
                         [[1, 3], [2]])
        self.assertEqual(len(dispatcher._busy), 2)

    def test_dead_worker_fails_only_its_inflight_model(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False)
        dead, healthy = Mock(), Mock()
        dead.is_alive.return_value = False
        healthy.is_alive.return_value = True
        dispatcher._worker_channels.update({0: (queue.Queue(1), dead), 1: (queue.Queue(1), healthy)})
        dispatcher._accepting = True
        response = queue.Queue()
        dispatcher.register_stream(7, response)
        deadline = time.monotonic() + 3
        dispatcher._busy[0] = {"deadline": deadline, "stream_id": 7, "req_id": "frame", "algorithms": [{"id": 1}]}
        dispatcher._admit_locked({"deadline": deadline, "stream_id": 7, "req_id": "frame", "algorithms": [{"id": 2}]})
        dispatcher._dispatch_locked()
        self.assertEqual(response.get_nowait()["outcome"]["status"], "worker_lost")
        self.assertEqual(dispatcher._busy[1]["algorithms"][0]["id"], 2)

    def test_placement_groups_same_artifact_across_business_thresholds(self):
        from app.analysis.inference_pool import EngineKey, _placement_key

        base = EngineKey("yolo_pytorch", "yolo11n.pt", ("person",), 640, 640,
                         0.4, 0.5, "yolo8", "detect", "cuda", 1)
        stricter = base._replace(labels=("person", "car"), conf=0.7, iou=0.6)
        other = base._replace(model_file="dfine.onnx")
        self.assertEqual(_placement_key(base), _placement_key(stricter))
        self.assertNotEqual(_placement_key(base), _placement_key(other))

    def test_idle_pool_scales_down_gradually_and_keeps_minimum_workers(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               scale_down_idle_sec=5, min_workers=1)
        dead = Mock(is_alive=lambda: True)
        dispatcher._worker_channels[0] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._worker_channels[1] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._workers = [dead]
        dispatcher._last_busy_ts = time.monotonic()
        dispatcher._last_model_unload_ts = time.monotonic()
        with patch.object(dispatcher, "_retire_worker_locked") as retire:
            with dispatcher._schedule_lock:
                self.assertFalse(dispatcher._maybe_idle_unload_locked())
            retire.assert_not_called()
            dispatcher._last_busy_ts = time.monotonic() - 6
            with dispatcher._schedule_lock:
                self.assertTrue(dispatcher._maybe_idle_unload_locked())
            retire.assert_called_once()
        self.assertFalse(dispatcher._idle_unloaded)

    def test_workers_start_lazily_and_only_when_no_live_worker_exists(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False)
        dispatcher.register_stream(1, queue.Queue())
        with patch.object(dispatcher, "_spawn_worker_locked") as spawn:
            dispatcher._ensure_min_workers_locked()
            spawn.assert_called_once_with(0)
        dispatcher._worker_channels[0] = (queue.Queue(1), Mock(is_alive=lambda: True))
        with patch.object(dispatcher, "_spawn_worker_locked") as spawn:
            dispatcher._ensure_min_workers_locked()
            spawn.assert_not_called()

    def test_hot_artifact_is_marked_for_a_second_replica(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               replica_wait_sec=0.5)
        dispatcher._accepting = True
        dispatcher._worker_channels[0] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._worker_channels[1] = (queue.Queue(1), Mock(is_alive=lambda: True))
        key = "k" * 64
        now = time.monotonic()
        dispatcher._placements[0] = [{"placement_key": key}]
        dispatcher._busy[0] = {"task_id": 1, "stream_id": "1", "placement_key": key,
                               "deadline": now + 5, "req_id": "a", "algorithms": [{"id": 1}]}
        task = {"task_id": 2, "stream_id": "2", "req_id": "b", "deadline": now + 5,
                "submitted_at": now - 1.0, "placement_key": key, "algorithms": [{"id": 1}]}
        dispatcher._pending.push("2", task)
        dispatcher._refresh_replica_keys_locked(now)
        self.assertIn(key, dispatcher._replica_keys)
        idle = {1: dispatcher._worker_channels[1][0]}
        self.assertEqual(dispatcher._choose_worker_locked(task, idle), 1)
        # 去掉热标记后，同一权重仍只等原 worker，不再复制第二份
        dispatcher._replica_keys.discard(key)
        self.assertIsNone(dispatcher._choose_worker_locked(task, idle))

    def test_replicas_stop_at_the_configured_cap(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               replica_wait_sec=0.0, max_copies=2)
        dispatcher._accepting = True
        key = "k" * 64
        for worker_id in range(3):
            dispatcher._worker_channels[worker_id] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._placements[0] = [{"placement_key": key}]
        dispatcher._placements[1] = [{"placement_key": key}]
        now = time.monotonic()
        task = {"task_id": 2, "stream_id": "2", "req_id": "b", "deadline": now + 5,
                "submitted_at": now - 0.1, "placement_key": key, "algorithms": [{"id": 1}]}
        dispatcher._pending.push("2", task)
        dispatcher._refresh_replica_keys_locked(now)
        self.assertNotIn(key, dispatcher._replica_keys)
        idle = {2: dispatcher._worker_channels[2][0]}
        self.assertIsNone(dispatcher._choose_worker_locked(task, idle))

    def test_stream_key_keeps_only_one_inflight_task(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               replica_wait_sec=0.0)
        dispatcher._accepting = True
        key = "k" * 64
        dispatcher._worker_channels[0] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._worker_channels[1] = (queue.Queue(1), Mock(is_alive=lambda: True))
        dispatcher._placements[0] = [{"placement_key": key}]
        dispatcher._placements[1] = [{"placement_key": key}]
        now = time.monotonic()
        dispatcher._busy[0] = {"task_id": 1, "stream_id": "1", "placement_key": key,
                               "deadline": now + 5, "req_id": "a", "algorithms": [{"id": 1}]}
        task = {"task_id": 2, "stream_id": "1", "req_id": "b", "deadline": now + 5,
                "submitted_at": now, "placement_key": key, "algorithms": [{"id": 1}]}
        self.assertIsNone(dispatcher._choose_worker_locked(task, {1: dispatcher._worker_channels[1][0]}))

    def test_vram_admission_blocks_growth_but_not_first_worker(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               min_free_vram_mb=1024, per_worker_vram_mb=0,
                                               spawn_cooldown_sec=0)
        with patch("app.analysis.inference_pool._vram_free_mb", return_value=100), \
                patch.object(dispatcher, "_spawn_next_worker_locked") as spawn:
            self.assertFalse(dispatcher._spawn_for_capacity_locked(True))
            spawn.assert_not_called()
            self.assertEqual(dispatcher._vram_blocked, 1)
            self.assertTrue(dispatcher._spawn_for_capacity_locked(False))
            spawn.assert_called_once()
        with patch("app.analysis.inference_pool._vram_free_mb", return_value=4096), \
                patch.object(dispatcher, "_spawn_next_worker_locked") as spawn:
            self.assertTrue(dispatcher._spawn_for_capacity_locked(True))
            spawn.assert_called_once()

    def test_spawn_reserves_vram_for_the_next_worker(self):
        # 8GB card, 512MB floor, 1GB per runtime: 1200MB free must not admit a
        # third runtime just because it clears the bare 512MB floor.
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               min_free_vram_mb=512,
                                               per_worker_vram_mb=1024,
                                               spawn_cooldown_sec=0)
        with patch("app.analysis.inference_pool._vram_free_mb", return_value=1200), \
                patch.object(dispatcher, "_spawn_next_worker_locked") as spawn:
            self.assertFalse(dispatcher._spawn_for_capacity_locked(True))
            spawn.assert_not_called()
            self.assertEqual(dispatcher._spawn_reserve_skipped, 1)
        with patch("app.analysis.inference_pool._vram_free_mb", return_value=1600), \
                patch.object(dispatcher, "_spawn_next_worker_locked") as spawn:
            self.assertTrue(dispatcher._spawn_for_capacity_locked(True))
            spawn.assert_called_once()

    def test_cold_start_spawns_are_rate_limited(self):
        # 32 cameras enqueue together and the VRAM reading is cached for 3s.
        # Without a cooldown the pool burst-spawned every configured worker.
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               min_free_vram_mb=0,
                                               per_worker_vram_mb=0,
                                               spawn_cooldown_sec=30)
        with patch("app.analysis.inference_pool._vram_free_mb", return_value=8000), \
                patch.object(dispatcher, "_spawn_next_worker_locked") as spawn:
            self.assertTrue(dispatcher._spawn_for_capacity_locked(True))
            self.assertFalse(dispatcher._spawn_for_capacity_locked(True))
            spawn.assert_called_once()

    def test_capacity_grows_for_parallel_backlog_up_to_budget(self):
        # Eight queued models must not serialize behind one worker.  The
        # dispatcher should request growth while staying under the ceiling.
        dispatcher = SharedInferenceDispatcher(num_workers=4, mode="model_fair",
                                               start_workers=False, spawn_cooldown_sec=0,
                                               min_free_vram_mb=0, per_worker_vram_mb=0)
        dispatcher._worker_channels[0] = (queue.Queue(4), Mock(is_alive=lambda: True))
        dispatcher._accepting = True
        dispatcher.register_stream(1, queue.Queue())
        now = time.monotonic()
        for index in range(6):
            dispatcher._pending.push("1", {
                "task_id": index, "stream_id": "1", "req_id": "r%d" % index,
                "deadline": now + 30, "submitted_at": now - 1.0,
                "placement_key": ("k%d" % index) * 32,
                "algorithms": [{"id": index, "model_file": "m%d.onnx" % index}],
            })
        dispatcher._busy[0] = {"task_id": 99, "stream_id": "9", "req_id": "busy",
                               "algorithms": [{"id": 99}]}
        with patch.object(dispatcher, "_effective_worker_limit_locked", return_value=4), \
                patch.object(dispatcher, "_spawn_for_capacity_locked", return_value=True) as spawn:
            dispatcher._ensure_capacity_locked(now, dispatcher._pending_by_key_locked(now))
            dispatcher._ensure_capacity_locked(now + 3, dispatcher._pending_by_key_locked(now + 3))
            self.assertGreaterEqual(spawn.call_count, 1)

    def test_capacity_never_grows_past_the_hard_ceiling(self):
        dispatcher = SharedInferenceDispatcher(num_workers=2, mode="model_fair",
                                               start_workers=False, spawn_cooldown_sec=0)
        for worker_id in (0, 1):
            dispatcher._worker_channels[worker_id] = (queue.Queue(2), Mock(is_alive=lambda: True))
        dispatcher._accepting = True
        dispatcher.register_stream(1, queue.Queue())
        now = time.monotonic()
        for index in range(4):
            dispatcher._pending.push("1", {
                "task_id": index, "stream_id": "1", "req_id": "r%d" % index,
                "deadline": now + 30, "submitted_at": now - 1.0,
                "placement_key": ("k%d" % index) * 32,
                "algorithms": [{"id": index, "model_file": "m%d.onnx" % index}],
            })
        with patch.object(dispatcher, "_spawn_for_capacity_locked") as spawn:
            dispatcher._ensure_capacity_locked(now, dispatcher._pending_by_key_locked(now))
            spawn.assert_not_called()

    def test_sustained_pressure_grows_a_trickle_workload(self):
        # One frame at a time never creates a big backlog, but all workers
        # staying busy is enough reason to use one more slot.
        dispatcher = SharedInferenceDispatcher(num_workers=4, mode="model_fair",
                                               start_workers=False, spawn_cooldown_sec=0,
                                               min_free_vram_mb=0, per_worker_vram_mb=0)
        dispatcher._worker_channels[0] = (queue.Queue(4), Mock(is_alive=lambda: True))
        dispatcher._busy[0] = {"task_id": 1, "stream_id": "1", "req_id": "r",
                               "algorithms": [{"id": 1}]}
        dispatcher._accepting = True
        dispatcher.register_stream(1, queue.Queue())
        now = time.monotonic()
        dispatcher._pending.push("1", {
            "task_id": 2, "stream_id": "1", "req_id": "r2",
            "deadline": now + 30, "submitted_at": now,
            "placement_key": "k" * 64, "algorithms": [{"id": 2}],
        })
        with patch.object(dispatcher, "_effective_worker_limit_locked", return_value=4), \
                patch.object(dispatcher, "_spawn_for_capacity_locked", return_value=True) as spawn:
            self.assertFalse(dispatcher._grow_for_pressure_locked(now, {"k": {}}))
            self.assertTrue(dispatcher._grow_for_pressure_locked(now + 3, {"k": {}}))
            spawn.assert_called_once()

    def test_pressure_growth_respects_the_hard_ceiling(self):
        dispatcher = SharedInferenceDispatcher(num_workers=1, mode="model_fair",
                                               start_workers=False, spawn_cooldown_sec=0)
        dispatcher._worker_channels[0] = (queue.Queue(4), Mock(is_alive=lambda: True))
        dispatcher._busy[0] = {"task_id": 1, "stream_id": "1", "req_id": "r",
                               "algorithms": [{"id": 1}]}
        dispatcher._accepting = True
        now = time.monotonic()
        with patch.object(dispatcher, "_spawn_for_capacity_locked") as spawn:
            dispatcher._grow_for_pressure_locked(now, {"k": {}})
            dispatcher._grow_for_pressure_locked(now + 3, {"k": {}})
            spawn.assert_not_called()

    def test_cold_start_spreads_multiple_new_models_into_a_second_lane(self):
        # One frame referencing several unseen artifacts must not load all of
        # them into worker 0 and serialize six forwards behind it.
        dispatcher = SharedInferenceDispatcher(num_workers=4, mode="model_fair",
                                               start_workers=False, spawn_cooldown_sec=0,
                                               min_free_vram_mb=0, per_worker_vram_mb=0)
        dispatcher._worker_channels[0] = (queue.Queue(4), Mock(is_alive=lambda: True))
        dispatcher._accepting = True
        dispatcher.register_stream(1, queue.Queue())
        now = time.monotonic()
        for index in range(3):
            dispatcher._pending.push("1", {
                "task_id": index, "stream_id": "1", "req_id": "r%d" % index,
                "deadline": now + 30, "submitted_at": now - 1.0,
                "placement_key": ("k%d" % index) * 32,
                "algorithms": [{"id": index, "model_file": "m%d.onnx" % index}],
            })
        with patch.object(dispatcher, "_effective_worker_limit_locked", return_value=4), \
                patch.object(dispatcher, "_spawn_for_capacity_locked", return_value=True) as spawn:
            dispatcher._ensure_capacity_locked(now, dispatcher._pending_by_key_locked(now))
            self.assertGreaterEqual(spawn.call_count, 1)
            self.assertLessEqual(spawn.call_count, 2)

    def test_overloaded_stream_is_shed_instead_of_expiring_in_queue(self):
        dispatcher = SharedInferenceDispatcher(mode="model_fair", start_workers=False,
                                               per_stream=1)
        dispatcher._accepting = True
        dispatcher._worker_channels[0] = (queue.Queue(1), Mock(is_alive=lambda: True))
        response = queue.Queue()
        dispatcher.register_stream(1, response)
        deadline = time.monotonic() + 5
        dispatcher._pending.push("1", {
            "task_id": 0, "stream_id": "1", "req_id": "old", "deadline": deadline,
            "submitted_at": time.monotonic(), "placement_key": "a",
            "algorithms": [{"id": 9}],
        })
        dispatcher._admit_locked({"stream_id": 1, "req_id": "new", "deadline": deadline,
                                  "algorithms": [{"id": 1}]})
        self.assertEqual(response.get_nowait()["outcome"]["status"], "shed")
        self.assertEqual(dispatcher._shed, 1)

    def test_engine_listing_does_not_import_runtime_modules(self):
        from app.analysis.engines.factory import list_engines

        with patch("app.analysis.engines.factory._load_engine_class",
                   side_effect=AssertionError("heavy import")):
            items = list_engines()
        self.assertEqual([item["name"] for item in items],
                         ["yolo_pytorch", "onnxruntime", "rknn", "openvino"])
        self.assertTrue(all(item["probed"] is False for item in items))

    def test_dispatcher_restart_keeps_transport_and_rotates_worker_count(self):
        dispatcher = SharedInferenceDispatcher(num_workers=2, start_workers=False, mode="frame", queue_size=4)
        old_requests, old_responses = dispatcher.req_queue, dispatcher.resp_queue
        with patch.object(dispatcher, "_start_workers"):
            dispatcher.restart(num_workers=2)
        try:
            self.assertIs(dispatcher.req_queue, old_requests)
            self.assertIs(dispatcher.resp_queue, old_responses)
            self.assertEqual(dispatcher.num_workers, 2)
            self.assertEqual(dispatcher.status()["workers"], 2)
        finally:
            dispatcher.stop()

    def test_dispatcher_rebuild_is_transport_preserving_restart(self):
        dispatcher = SharedInferenceDispatcher(num_workers=1, start_workers=False, mode="frame", queue_size=4)
        old_requests, old_responses = dispatcher.req_queue, dispatcher.resp_queue
        with patch.object(dispatcher, "_start_workers"):
            dispatcher.rebuild(num_workers=2)
        try:
            self.assertIs(dispatcher.req_queue, old_requests)
            self.assertIs(dispatcher.resp_queue, old_responses)
            self.assertEqual(dispatcher.num_workers, 2)
        finally:
            dispatcher.stop()

    def test_dispatcher_can_start_again_after_full_stop(self):
        dispatcher = SharedInferenceDispatcher(
            num_workers=1, start_workers=False, mode="frame", queue_size=4,
        )
        old_requests, old_responses = dispatcher.req_queue, dispatcher.resp_queue
        dispatcher.start()
        dispatcher.stop()
        self.assertTrue(dispatcher._queues_closed)
        dispatcher.start()
        try:
            self.assertFalse(dispatcher._queues_closed)
            self.assertIsNot(dispatcher.req_queue, old_requests)
            self.assertIsNot(dispatcher.resp_queue, old_responses)
            dispatcher.req_queue.put_nowait({"probe": 1})
            self.assertEqual(dispatcher.req_queue.get(timeout=2), {"probe": 1})
        finally:
            dispatcher.stop()

    def test_dispatcher_status_exposes_model_placement_and_provider_fallback(self):
        dispatcher = SharedInferenceDispatcher(num_workers=2, start_workers=False, mode="model_fair")
        dispatcher._placements = {
            0: [{"artifact": "a.onnx", "backend": "onnxruntime", "requested_device": "cuda",
                 "providers": ["CPUExecutionProvider"], "provider_fallback": True}],
            1: [{"artifact": "b.pt", "backend": "yolo_pytorch", "requested_device": "cuda",
                 "providers": ["CUDA"], "provider_fallback": False}],
        }
        dispatcher._resident = {0: 1, 1: 1}
        dispatcher._busy = {0: {"task_id": 1, "stream_id": 1, "req_id": "r1",
                                "algorithms": [{"id": 1}]}}
        try:
            status = dispatcher.status()
            self.assertEqual(status["scheduler"]["workers_with_model"], 2)
            self.assertEqual(len(status["scheduler"]["provider_fallbacks"]), 1)
            self.assertTrue(status["inference_degraded"])
        finally:
            dispatcher.stop()

    def test_inference_process_pool_stop_closes_multiprocessing_queues(self):
        pool = InferenceProcessPool(num_workers=1)
        request_queue = pool._req_queue
        pool.stop()
        with self.assertRaises(ValueError):
            request_queue.put({"cmd": "stop"}, timeout=0.1)

    def test_model_error_does_not_cancel_other_models(self):
        import numpy as np

        requests, responses = queue.Queue(), queue.Queue()
        detectors = [RemoteDetector({"id": model_id}, requests, responses) for model_id in (1, 2)]

        def worker():
            request = requests.get(timeout=3)
            responses.put({"req_id": request["req_id"], "ok": False, "status": "decode_error", "failed_models": [1]})
            responses.put({"req_id": request["req_id"], "ok": True, "model_id": 2,
                           "outcome": {"status": "ok", "detections": []}})

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            outcome = detectors[0].detect_frame(np.zeros((32, 32, 3), dtype=np.uint8), detectors, time.monotonic())
            self.assertEqual(outcome[1]["status"], "decode_error")
            self.assertEqual(outcome[2]["status"], "ok")
        finally:
            detectors[0].close()
            thread.join(timeout=3)

    def test_shm_transport_reuses_ring_slot(self):
        import os
        from multiprocessing.shared_memory import SharedMemory
        import numpy as np
        from app.analysis.remote_detector import close_frame_pools

        if os.name != "nt" and not (hasattr(os, "posix_fallocate") and os.path.isdir("/dev/shm")):
            self.skipTest("SHM transport not supported")
        requests, responses = queue.Queue(), queue.Queue()
        engine = Mock()
        observed = []

        def infer(frame):
            observed.append(frame.copy())
            return []

        engine.infer_frame = infer
        detector = RemoteDetector({"id": 1}, requests, responses, transport="shm")
        frame = np.full((32, 32, 3), 27, dtype=np.uint8)
        with patch.object(FrameInferenceExecutor, "_load", return_value=engine), patch.object(
                requests, "put_nowait", wraps=requests.put_nowait) as submitted:
            thread = threading.Thread(target=_inference_worker_loop, args=(requests, responses, 0))
            thread.start()
            try:
                self.assertEqual(detector.detect_frame(frame, [detector], time.monotonic())[1]["status"], "ok")
                first_name, first_shape = submitted.call_args.args[0]["shared_frame"]
                self.assertEqual(first_shape, frame.shape)
                np.testing.assert_array_equal(observed[0], frame)
                self.assertEqual(detector.detect_frame(frame, [detector], time.monotonic())[1]["status"], "ok")
                second_name, _ = submitted.call_args.args[0]["shared_frame"]
                self.assertEqual(first_name, second_name)
                reopened = SharedMemory(name=first_name)
                reopened.close()
            finally:
                requests.put(None)
                thread.join(timeout=3)
                detector.close()
                close_frame_pools()

    def test_fast_model_reaches_rules_before_slow_model(self):
        import numpy as np
        from app.analysis.pipeline import CameraPipeline

        requests, responses = queue.Queue(), queue.Queue()
        fast_rule = threading.Event()
        detectors = [{"algorithm_id": model_id, "algorithm_name": str(model_id),
                      "engine": RemoteDetector({"id": model_id}, requests, responses, timeout=1.5)}
                     for model_id in (1, 2)]
        zone = {"id": 3, "coords": [(0, 0), (1, 0), (1, 1), (0, 1)],
                "biz_algorithms": [{"id": model_id, "flow_type": 1, "small_model_id": model_id,
                                    "post_process": "AREA", "target_labels": ["person"]} for model_id in (1, 2)]}
        received_early = []

        def worker():
            request = requests.get(timeout=3)
            for model_id in (1, 2):
                if model_id == 2:
                    received_early.append(fast_rule.wait(timeout=1))
                responses.put({"req_id": request["req_id"], "ok": True, "model_id": model_id,
                               "outcome": {"status": "ok", "detections": [
                                   {"label": "person", "score": 0.8, "box": [1, 1, 8, 8]}]}})

        def persist(event, frame, coords, track):
            if event["biz_algorithm_id"] == 1:
                fast_rule.set()
            return True

        thread = threading.Thread(target=worker)
        thread.start()
        pipeline = CameraPipeline(1, "cam", "", detectors=detectors, zone_polygons=[zone],
                                  alarm_sink=persist, stream_model_results=True)
        pipeline._last_h = pipeline._last_w = 32
        try:
            pipeline._process_frame(np.zeros((32, 32, 3), dtype=np.uint8))
            self.assertEqual(received_early, [True])
            self.assertEqual(pipeline._alarm_counts["accepted"], 2)
            self.assertEqual(pipeline._zone_health["3"]["counts"]["ok"], 1)
        finally:
            detectors[0]["engine"].close()
            thread.join(timeout=3)


class ResourceBudgetTests(TestCase):
    """The pool must size itself from the host, not from the dev machine."""

    def test_weak_gpu_gets_fewer_workers_than_the_configured_ceiling(self):
        from app.analysis.resource_probe import compute_budget

        weak = {
            "cpu": {"logical": 8, "effective_cores": 8},
            "memory": {"total_mb": 8192},
            "accelerators": [{"kind": "nvidia", "memory_total_mb": 8192}],
        }
        budget = compute_budget(weak, configured_max=15, per_worker_vram_mb=2048,
                                intra_op_threads=2, vram_percent=80, cpu_percent=70,
                                memory_percent=80, min_free_vram_mb=512)
        self.assertLess(budget["effective_workers"], 15)
        self.assertEqual(budget["limiting"], "vram")
        self.assertGreaterEqual(budget["effective_workers"], 1)

    def test_strong_host_can_exceed_the_weak_host_budget(self):
        from app.analysis.resource_probe import compute_budget

        strong = {
            "cpu": {"logical": 64, "effective_cores": 64},
            "memory": {"total_mb": 262144},
            "accelerators": [{"kind": "nvidia", "memory_total_mb": 98304}],
        }
        weak = {
            "cpu": {"logical": 4, "effective_cores": 4},
            "memory": {"total_mb": 8192},
            "accelerators": [{"kind": "nvidia", "memory_total_mb": 8192}],
        }
        strong_budget = compute_budget(strong, configured_max=15, per_worker_vram_mb=1024,
                                       intra_op_threads=2, vram_percent=80, cpu_percent=70,
                                       memory_percent=80, min_free_vram_mb=512)
        weak_budget = compute_budget(weak, configured_max=15, per_worker_vram_mb=1024,
                                     intra_op_threads=2, vram_percent=80, cpu_percent=70,
                                     memory_percent=80, min_free_vram_mb=512)
        self.assertGreater(strong_budget["effective_workers"], weak_budget["effective_workers"])
        self.assertEqual(strong_budget["effective_workers"], 15)

    def test_config_ceiling_is_never_exceeded(self):
        from app.analysis.resource_probe import compute_budget

        huge = {
            "cpu": {"logical": 256, "effective_cores": 256},
            "memory": {"total_mb": 1048576},
            "accelerators": [{"kind": "nvidia", "memory_total_mb": 524288}],
        }
        budget = compute_budget(huge, configured_max=3, per_worker_vram_mb=512,
                                intra_op_threads=1, vram_percent=90, cpu_percent=90,
                                memory_percent=90, min_free_vram_mb=256)
        self.assertEqual(budget["effective_workers"], 3)

    def test_missing_probe_still_allows_one_worker(self):
        from app.analysis.resource_probe import compute_budget

        budget = compute_budget({}, configured_max=8, per_worker_vram_mb=1024,
                                intra_op_threads=2, vram_percent=80, cpu_percent=70,
                                memory_percent=80, min_free_vram_mb=512)
        self.assertGreaterEqual(budget["effective_workers"], 1)
        self.assertLessEqual(budget["effective_workers"], 8)

    def test_cgroup_cpu_quota_limits_worker_budget(self):
        from app.analysis.resource_probe import compute_budget

        # A 32-core host inside a 4-core container must be treated as 4 cores.
        container = {
            "cpu": {"logical": 32, "quota_cores": 4.0, "effective_cores": 4.0},
            "memory": {"total_mb": 65536},
            "accelerators": [],
        }
        budget = compute_budget(container, configured_max=32, per_worker_vram_mb=512,
                                intra_op_threads=2, vram_percent=80, cpu_percent=70,
                                memory_percent=80, min_free_vram_mb=0, measured_rss_mb=512)
        self.assertLessEqual(budget["effective_workers"], 2)
        self.assertEqual(budget["cpu_cores"], 4.0)

    def test_unused_model_is_never_loaded_and_idle_engine_is_released(self):
        from app.analysis.inference_pool import EngineKey

        class FakeEngine(object):
            def __init__(self):
                self.unloaded = False

            def unload(self):
                self.unloaded = True

        executor = FrameInferenceExecutor(cache_size=4)
        key = EngineKey("onnxruntime", "unused.onnx", ("person",), 640, 640,
                        0.4, 0.5, "yolo11", "detect", "cpu", 1)
        self.assertEqual(executor.engines, {})
        engine = FakeEngine()
        with patch.object(executor, "_load", return_value=engine) as load:
            self.assertEqual(len(executor.engines), 0)
            load.assert_not_called()
            executor._engine_for(key)
            executor._engine_for(key)
            self.assertEqual(load.call_count, 1)
            # Simulate an engine that has not run for a long time.
            executor._last_used[key] = time.monotonic() - 3600
            unloaded = executor.unload_idle(300)
            self.assertEqual(unloaded, ["unused.onnx"])
            self.assertTrue(engine.unloaded)
            self.assertEqual(executor.engines, {})

    def test_budget_uses_measured_worker_cost_when_available(self):
        from app.analysis.resource_probe import compute_budget

        host = {
            "cpu": {"logical": 16, "effective_cores": 16},
            "memory": {"total_mb": 32768},
            "accelerators": [{"kind": "nvidia", "memory_total_mb": 8192}],
        }
        baseline = compute_budget(host, configured_max=15, per_worker_vram_mb=1024,
                                  intra_op_threads=2, vram_percent=80,
                                  min_free_vram_mb=512)
        measured = compute_budget(host, configured_max=15, per_worker_vram_mb=1024,
                                  intra_op_threads=2, vram_percent=80,
                                  min_free_vram_mb=512, measured_vram_mb=2048)
        self.assertLess(measured["effective_workers"], baseline["effective_workers"])

    def test_dispatcher_status_reports_budget_and_effective_workers(self):
        dispatcher = SharedInferenceDispatcher(num_workers=8, start_workers=False,
                                               mode="model_fair", auto_scale=False,
                                               min_workers=2)
        try:
            status = dispatcher.status()
            self.assertEqual(status["workers"], 8)
            self.assertEqual(status["workers_effective"], 8)
            self.assertEqual(status["workers_min"], 2)
            self.assertFalse(status["auto_scale"])
            self.assertIn("resource_budget", status)
        finally:
            dispatcher.stop()

    def test_free_vram_caps_growth_below_the_total_percent_budget(self):
        # On this box 32 NVDEC decoders already hold ~5.6GB of an 8GB card.
        # A percentage-of-total budget alone would admit four workers and
        # OOM; the free-VRAM constraint must pull the ceiling down instead.
        from app.analysis.resource_probe import compute_budget

        host = {
            "cpu": {"logical": 16, "effective_cores": 16},
            "memory": {"total_mb": 65536},
            "accelerators": [{"kind": "nvidia", "memory_total_mb": 8192,
                              "memory_free_mb": 2143}],
        }
        budget = compute_budget(host, configured_max=15, per_worker_vram_mb=1024,
                                intra_op_threads=2, vram_percent=80, cpu_percent=70,
                                memory_percent=80, min_free_vram_mb=512,
                                live_workers=2)
        self.assertLessEqual(budget["effective_workers"], 3)
        self.assertIn("vram_free", budget["limits"])


class PipelineShedBackoffTests(TestCase):
    def _pipeline(self):
        from app.analysis.pipeline import CameraPipeline

        class _Source(object):
            def health_snapshot(self):
                return {}

            def close(self):
                pass

        with patch("app.analysis.pipeline.build_frame_source", return_value=_Source()):
            return CameraPipeline(stream_id=1, stream_code="cam-1",
                                  rtsp_url="rtsp://example/live", detectors=[])

    def test_shed_pause_escalates_once_per_frame(self):
        pipeline = self._pipeline()
        pipeline._frame_index = 5
        pipeline._note_shed()
        self.assertEqual(pipeline._shed_count, 1)
        self.assertEqual(pipeline._shed_level, 1)
        self.assertGreater(pipeline._shed_until, time.monotonic() - 0.01)
        pipeline._note_shed()
        self.assertEqual(pipeline._shed_count, 1)
        pipeline._frame_index = 6
        pipeline._note_shed()
        self.assertEqual(pipeline._shed_level, 2)
        self.assertEqual(pipeline._shed_count, 2)

    def test_shed_outcome_marks_pipeline_throttled(self):
        pipeline = self._pipeline()
        pipeline._frame_index = 1
        pipeline._apply_model_outcomes(None, time.monotonic(), time.time(), [],
                                       {3: {"status": "shed"}})
        self.assertEqual(pipeline._shed_count, 1)
        status = pipeline.status()
        self.assertEqual(status["inference_state"], "throttled")
        self.assertGreater(status["shed_pause_sec"], 0)


class AlarmSpoolTests(DatabaseTestCase):
    def test_repeated_track_in_same_zone_does_not_flood_alarms(self):
        from app.models import AlarmModel, StreamModel
        from app.services.alarm_service import write_alarm

        stream = StreamModel.objects.create(user_id=1, sort=1, code="cam-flood", app="live", name="cam-flood",
                                            pull_stream_type=1, pull_stream_transfer_mode=0, pull_stream_port=554,
                                            forward_state=1)
        now = time.time()

        def event(event_id):
            return {"event_id": event_id, "stream_id": stream.pk, "stream_code": "cam-flood",
                    "type": "entered_zone", "zone_id": 9, "biz_algorithm_id": 42,
                    "track_id": 7, "notification_mode": "manual",
                    "verification_status": "not_required", "timestamp": now}

        self.assertIsNotNone(write_alarm(event("a" * 32)))
        self.assertIsNone(write_alarm(event("b" * 32)))
        self.assertEqual(AlarmModel.objects.filter(stream_id=stream.pk).count(), 1)

    def test_distinct_zones_still_raise_separate_alarms(self):
        from app.models import AlarmModel, StreamModel
        from app.services.alarm_service import write_alarm

        stream = StreamModel.objects.create(user_id=1, sort=1, code="cam-zones", app="live", name="cam-zones",
                                            pull_stream_type=1, pull_stream_transfer_mode=0, pull_stream_port=554,
                                            forward_state=1)
        now = time.time()
        for zone_id in (9, 10):
            write_alarm({"event_id": ("c" if zone_id == 9 else "d") * 32, "stream_id": stream.pk,
                         "stream_code": "cam-zones", "type": "entered_zone", "zone_id": zone_id,
                         "biz_algorithm_id": 42, "track_id": 7, "notification_mode": "manual",
                         "verification_status": "not_required", "timestamp": now})
        self.assertEqual(AlarmModel.objects.filter(stream_id=stream.pk).count(), 2)

    def test_distinct_tracks_in_same_zone_raise_separate_alarms(self):
        from app.models import AlarmModel, StreamModel
        from app.services.alarm_service import write_alarm

        stream = StreamModel.objects.create(user_id=1, sort=1, code="cam-tracks", app="live", name="cam-tracks",
                                            pull_stream_type=1, pull_stream_transfer_mode=0, pull_stream_port=554,
                                            forward_state=1)
        now = time.time()
        for index, track_id in enumerate((7, 8)):
            write_alarm({"event_id": ("e" if index == 0 else "f") * 32, "stream_id": stream.pk,
                         "stream_code": "cam-tracks", "type": "entered_zone", "zone_id": 9,
                         "biz_algorithm_id": 42, "track_id": track_id, "notification_mode": "manual",
                         "verification_status": "not_required", "timestamp": now})
        self.assertEqual(AlarmModel.objects.filter(stream_id=stream.pk).count(), 2)

    def test_area_alarm_fires_once_per_occupancy_episode(self):
        from app.analysis.pipeline import CameraPipeline

        zone = {
            "id": 9, "name": "gate", "coords": [[0, 0], [1, 0], [1, 1], [0, 1]],
            "is_required": 1, "loiter_threshold": 0, "detect_interval_sec": 5.0,
            "biz_algorithms": [{"id": 42, "flow_type": 1, "post_process": "AREA",
                                "small_model_id": 1, "target_labels": ["person"],
                                "rule_version": "v1"}],
        }
        pipeline = CameraPipeline(1, "cam", "", zone_polygons=[zone], analyze_fps=0.2, on_event=Mock())
        pipeline._save_alarm_snapshot = Mock(return_value="snap.jpg")
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        box = [10, 10, 40, 80]
        # A jittery detector alternates the track id every sampling slot.
        for index, track_id in enumerate((7, 8, 9, 10)):
            pipeline._fire_area_alarms(
                {"track_id": track_id, "label": "person", "box": box, "algorithm_id": 1},
                9, zone, set(), frame, box, 100.0 + index * 5.0, track_id)
        self.assertEqual(pipeline._on_event.call_count, 1)

    def test_area_alarm_rearms_after_sustained_clear(self):
        from app.analysis.pipeline import CameraPipeline

        zone = {
            "id": 9, "name": "gate", "coords": [[0, 0], [1, 0], [1, 1], [0, 1]],
            "is_required": 1, "loiter_threshold": 0, "detect_interval_sec": 5.0,
            "biz_algorithms": [{"id": 42, "flow_type": 1, "post_process": "AREA",
                                "small_model_id": 1, "target_labels": ["person"],
                                "rule_version": "v1"}],
        }
        pipeline = CameraPipeline(1, "cam", "", zone_polygons=[zone], analyze_fps=0.2, on_event=Mock())
        pipeline._save_alarm_snapshot = Mock(return_value="snap.jpg")
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        box = [10, 10, 40, 80]
        pipeline._fire_area_alarms(
            {"track_id": 7, "label": "person", "box": box, "algorithm_id": 1},
            9, zone, set(), frame, box, 100.0, 7)
        # The zone stays empty well past the 15s grace window.
        pipeline._area_episode[(9, 42)] = 100.0
        pipeline._fire_area_alarms(
            {"track_id": 11, "label": "person", "box": box, "algorithm_id": 1},
            9, zone, set(), frame, box, 200.0, 11)
        self.assertEqual(pipeline._on_event.call_count, 2)

    def test_async_alarm_sink_drains_without_blocking_caller(self):
        delivered = []

        def persist(event, frame, coords, track):
            delivered.append(event["event_id"])
            return True

        sink = AsyncAlarmSink(persist, capacity=4)
        self.assertTrue(sink.submit({"event_id": "a"}, None, [], {}))
        self.assertTrue(sink.submit({"event_id": "b"}, None, [], {}))
        sink.close()
        self.assertEqual(delivered, ["a", "b"])
        self.assertEqual(sink.status()["committed"], 2)
        self.assertFalse(sink.durable)

    def test_async_sink_reports_accepted_before_commit(self):
        gate = threading.Event()
        delivered = []

        def persist(event, frame, coords, track):
            gate.wait(2)
            delivered.append(event["event_id"])
            return True

        sink = AsyncAlarmSink(persist, capacity=2)
        self.assertTrue(sink.submit({"event_id": "a"}, None, [], {}))
        status = sink.status()
        self.assertEqual((status["accepted"], status["committed"], status["queued"]), (1, 0, 1))
        gate.set()
        sink.close()
        self.assertEqual(delivered, ["a"])

    def test_restart_handoff_idempotency_and_notification_retry(self):
        import numpy as np
        from app.models import AlarmDelivery, AlarmModel
        from app.services.alarm_consumer import AlarmConsumer
        from app.services.alarm_delivery import deliver_once

        with TemporaryDirectory() as directory, patch.dict(os.environ, CHAOXI_ALARM_WEBHOOK="configured"):
            path = Path(directory)
            spool = AlarmSpool(path / "alarms.sqlite3", capacity=1)
            spool.initialize()
            event = {"event_id": "1" * 32, "stream_code": "cam", "type": "line_cross",
                     "timestamp": time.time(), "verification_status": "not_required"}
            frame = np.zeros((48, 64, 3), dtype=np.uint8)
            self.assertTrue(spool.submit(event, frame, [], {}))
            self.assertFalse(spool.submit(dict(event, event_id="2" * 32), frame, [], {}))
            reopened = AlarmSpool(spool.path, capacity=1)
            consumer = AlarmConsumer(reopened, path / "evidence", path, webhook="configured")
            with patch.object(reopened, "finish", side_effect=OSError("crash after alarm commit")):
                with self.assertLogs("services.alarm_consumer", "ERROR"):
                    consumer._consume(event["event_id"])
            self.assertEqual(AlarmModel.objects.count(), 1)
            self.assertEqual(reopened.status()["retrying"], 1)
            consumer._consume(event["event_id"])
            self.assertEqual(AlarmModel.objects.count(), 1)
            self.assertEqual(reopened.status()["pending"], 0)
            self.assertEqual(AlarmDelivery.objects.count(), 1)
            session = MagicMock()
            session.post.return_value.__enter__.return_value.status_code = 503
            self.assertTrue(deliver_once(session, "configured"))
            delivery = AlarmDelivery.objects.get()
            self.assertEqual((delivery.status, delivery.attempts, delivery.last_error), ("retrying", 1, "HTTP 503"))
            self.assertEqual(session.post.call_args.kwargs["headers"]["Idempotency-Key"], event["event_id"])
            self.assertFalse(deliver_once(session, "configured"))
            self.assertEqual(AlarmModel.objects.get().evidence_status, "ready")

    def test_human_review_and_outbox_commit_together(self):
        import json
        from app.models import AlarmDelivery, AlarmModel
        from app.services.alarm_service import write_alarm
        from app.views.AnalysisView import alarm_openReview

        factory = RequestFactory()
        with patch.dict(os.environ, CHAOXI_ALARM_WEBHOOK="configured"):
            alarm = write_alarm({"event_id": "3" * 32, "notification_mode": "after_review",
                                 "verification_status": "unverified"})
            self.assertFalse(AlarmDelivery.objects.exists())
            request = factory.post("/alarm/openReview", data={"id": alarm.pk, "status": "confirmed"},
                                   content_type="application/json")
            request.session = {"user": {"id": 1}}
            with patch("app.services.alarm_delivery.enqueue_delivery", side_effect=RuntimeError("cannot enqueue")):
                with self.assertRaises(RuntimeError):
                    alarm_openReview(request)
            self.assertEqual(AlarmModel.objects.get().review_status, "pending")
            self.assertEqual(json.loads(alarm_openReview(request).content)["code"], 1000)
            self.assertEqual(json.loads(alarm_openReview(request).content)["code"], 0)
            self.assertEqual(AlarmDelivery.objects.get().alarm_id, alarm.pk)

    def test_human_review_is_independent_from_ai_verification_and_auto_mode(self):
        import json
        from app.models import AlarmDelivery, AlarmModel
        from app.services.alarm_service import write_alarm
        from app.views.AnalysisView import alarm_openReview

        with patch.dict(os.environ, CHAOXI_ALARM_WEBHOOK="configured"):
            alarm = write_alarm({"event_id": "5" * 32, "notification_mode": "auto",
                                 "verification_status": "pending"})
            self.assertFalse(AlarmDelivery.objects.exists())
            request = RequestFactory().post(
                "/alarm/openReview", data={"id": alarm.pk, "status": "confirmed"},
                content_type="application/json"
            )
            request.session = {"user": {"id": 1}}
            self.assertEqual(json.loads(alarm_openReview(request).content)["code"], 1000)
        self.assertEqual(AlarmDelivery.objects.get().alarm_id, alarm.pk)
        self.assertEqual(AlarmModel.objects.get(pk=alarm.pk).review_status, "confirmed")

    def test_failed_notification_can_be_requeued_and_delivered(self):
        import json
        from django.utils import timezone
        from app.models import AlarmDelivery, AlarmModel
        from app.services.alarm_delivery import MAX_ATTEMPTS, deliver_once
        from app.views.AnalysisView import alarm_openRetryDelivery

        alarm = AlarmModel.objects.create(timestamp=timezone.now(), event_id="4" * 32)
        delivery = AlarmDelivery.objects.create(alarm=alarm, attempts=MAX_ATTEMPTS - 1)
        session = MagicMock()
        session.post.return_value.__enter__.return_value.status_code = 429
        self.assertTrue(deliver_once(session, "configured"))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, "failed")
        self.assertFalse(deliver_once(session, "configured"))
        request = RequestFactory().post("/alarm/openRetryDelivery", {"id": alarm.pk}, content_type="application/json")
        request.session = {"user": {"id": 1}}
        with patch.dict(os.environ, CHAOXI_ALARM_WEBHOOK="configured"):
            self.assertEqual(json.loads(alarm_openRetryDelivery(request).content)["code"], 1000)
        session.post.return_value.__enter__.return_value.status_code = 204
        self.assertTrue(deliver_once(session, "configured"))
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts), ("delivered", 1))
        self.assertFalse(deliver_once(session, "configured"))

    def test_recordings_from_both_sides_are_protected_only_for_related_camera(self):
        from app.models import AlarmModel, RecordingModel, StreamModel
        from app.recording.evidence import protected_recordings, recordings_for_event

        stream_fields = dict(user_id=1, sort=0, pull_stream_type=1, pull_stream_transfer_mode=0,
                             pull_stream_port=554, forward_state=1)
        camera = StreamModel.objects.create(**stream_fields)
        other = StreamModel.objects.create(**stream_fields)
        now = datetime.now()
        alarm = AlarmModel.objects.create(stream=camera, timestamp=now - timedelta(seconds=3))
        with patch.dict(os.environ, CHAOXI_EVENT_PRE_SECONDS="15", CHAOXI_EVENT_POST_SECONDS="30",
                        CHAOXI_EVENT_RETAIN_DAYS="7"):
            early = RecordingModel.objects.create(stream=camera, file_path="early.mp4",
                start_time=now - timedelta(seconds=25), end_time=now - timedelta(seconds=4))
            late = RecordingModel.objects.create(stream=camera, file_path="late.mp4",
                start_time=now - timedelta(seconds=4), end_time=now - timedelta(seconds=1))
            RecordingModel.objects.create(stream=other, file_path="other.mp4",
                start_time=early.start_time, end_time=early.end_time)
            RecordingModel.objects.create(stream=camera, file_path="old.mp4",
                start_time=now - timedelta(days=10), end_time=early.start_time)
            self.assertEqual(set(protected_recordings(now)), {early, late})
            self.assertEqual(list(recordings_for_event(alarm)), [early, late])
            AlarmModel.objects.filter(pk=alarm.pk).update(review_status="dismissed")
            self.assertFalse(protected_recordings(now).exists())

    def test_alarm_associates_closed_recording_and_review_is_single_transition(self):
        import json
        from app.models import AlarmModel, RecordingModel, StreamModel
        from app.views.AnalysisView import alarm_openIndex, alarm_openReview

        stream = StreamModel.objects.create(user_id=1, sort=0, pull_stream_type=1, pull_stream_transfer_mode=0,
                                            pull_stream_port=554, forward_state=1, nickname="Test")
        now = datetime.now()
        alarm = AlarmModel.objects.create(stream=stream, timestamp=now)
        recording = RecordingModel.objects.create(stream=stream, file_path="test.mp4", start_time=now - timedelta(seconds=4),
                                                   end_time=now + timedelta(seconds=4))
        factory = RequestFactory()
        request = factory.get("/alarm/openIndex")
        request.session = {"user": {"id": 1}}
        item = json.loads(alarm_openIndex(request).content)["data"][0]
        self.assertEqual(item["recording_id"], recording.pk)
        self.assertEqual(item["recording_offset"], 4)
        request = factory.post("/alarm/openReview", data={"id": alarm.pk, "status": "confirmed"},
                               content_type="application/json")
        request.session = {"user": {"id": 1}}
        self.assertEqual(json.loads(alarm_openReview(request).content)["code"], 1000)
        self.assertEqual(json.loads(alarm_openReview(request).content)["code"], 0)
        alarm.refresh_from_db()
        self.assertEqual(alarm.reviewed_by, "1")

    def test_recording_can_seek_without_reading_full_file(self):
        from app.views.NvrView import _recording_response

        with TemporaryDirectory() as directory:
            path = Path(directory) / "recording.mp4"
            path.write_bytes(b"0123456789")
            response = _recording_response(path, "bytes=2-5")
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response["Content-Range"], "bytes 2-5/10")
            self.assertEqual(b"".join(response.streaming_content), b"2345")
            self.assertEqual(_recording_response(path, "bytes=20-").status_code, 416)

    def test_retention_removes_non_event_files_before_pinned_clips(self):
        from app.recording.manager import RecordingManager

        with TemporaryDirectory() as directory:
            root = Path(directory)
            pinned, ordinary = root / "pinned.mp4", root / "ordinary.mp4"
            for path in (pinned, ordinary):
                path.write_bytes(b"0123456789")
                os.utime(path, (100, 100))
            RecordingManager()._enforce_size_cap(directory, 11 / 1024 ** 3, {str(pinned)})
            self.assertTrue(pinned.exists())
            self.assertFalse(ordinary.exists())

    def test_recording_segment_index_is_idempotent(self):
        from app.models import RecordingModel, StreamModel
        from app.recording.manager import RecordingManager

        stream = StreamModel.objects.create(user_id=1, sort=0, pull_stream_type=1, pull_stream_transfer_mode=0,
                                            pull_stream_port=554, forward_state=1, nickname="recording")
        with TemporaryDirectory() as directory:
            path = Path(directory) / f"{stream.pk}_20261121_235500.mp4"
            path.write_bytes(b"segment")
            for _ in range(2):
                RecordingManager._index_segment(stream.pk, Path(directory), [path.name, "2.5", "7.5"])
            result = RecordingModel.objects.get()
            self.assertEqual(result.stream_id, stream.pk)
            self.assertEqual(result.duration, 5)
            self.assertEqual(result.start_time, datetime(2026, 11, 21, 23, 55))


class DecoderCapabilitiesTests(TestCase):
    @staticmethod
    def capabilities(**overrides):
        values = {
            "ffmpeg": "ffmpeg",
            "preferred": "ffmpeg_cuda",
            "reason": "NVDEC 可用",
            "cuda": True,
            "cuda_build": True,
            "cuda_runtime": True,
            "nvdec": True,
            "scale_cuda": True,
            "vaapi": False,
            "vaapi_device": "",
            "cuda_error": "",
            "vaapi_error": "",
        }
        values.update(overrides)
        return values

    def test_auto_prefers_cuda_and_builds_gpu_scaled_nv12_pipe(self):
        from app.analysis.ffmpeg_frames import FFmpegFrameSource

        options = {"mode": "auto", "max_side": 960, "ffmpeg": "ffmpeg", "vaapi_device": ""}
        with patch("app.analysis.ffmpeg_frames.probe_ffmpeg", return_value=self.capabilities()):
            source = FFmpegFrameSource("rtsp://example/live", 5, options)
            source._raw_size = (960, 540)
            source._raw_output = True
            self.assertEqual(source._resolve_backend(), "cuda")
            command = source._command("cuda")
        joined = " ".join(command)
        self.assertIn("-hwaccel cuda", joined)
        self.assertIn("scale_cuda=w=960:h=540", joined)
        self.assertIn("hwdownload,format=nv12", joined)
        self.assertIn("-c:v rawvideo", joined)
        self.assertIn("-pix_fmt nv12", joined)
        self.assertIn("-f rawvideo", joined)

    def test_explicit_cuda_falls_back_with_reason_when_build_lacks_nvdec(self):
        from app.analysis.ffmpeg_frames import FFmpegFrameSource

        options = {"mode": "ffmpeg_cuda", "max_side": 960, "ffmpeg": "ffmpeg", "vaapi_device": ""}
        capabilities = self.capabilities(
            preferred="ffmpeg_cpu", reason="FFmpeg 未编译 CUDA/NVDEC 支持",
            cuda=False, cuda_build=False, cuda_runtime=False, nvdec=False, scale_cuda=False,
        )
        with patch("app.analysis.ffmpeg_frames.probe_ffmpeg", return_value=capabilities):
            source = FFmpegFrameSource("rtsp://example/live", 5, options)
            self.assertEqual(source._resolve_backend(), "cpu")
            self.assertTrue(source._fallback.startswith("cuda_unavailable"))
            self.assertIn("NVDEC", source._fallback)

    def test_auto_uses_ffmpeg_source_on_posix(self):
        from app.analysis.ffmpeg_frames import FFmpegFrameSource, build_frame_source

        if os.name != "posix":
            self.skipTest("FFmpeg frame source is POSIX-only")
        options = {"mode": "auto", "max_side": 960, "ffmpeg": "ffmpeg", "vaapi_device": ""}
        with patch("app.analysis.ffmpeg_frames.probe_ffmpeg", return_value=self.capabilities()):
            source = build_frame_source("rtsp://example/live", 5, options)
            self.assertIsInstance(source, FFmpegFrameSource)
            self.assertEqual(source._resolve_backend(), "cuda")

    def test_cuda_without_scale_cuda_downloads_before_cpu_scaling(self):
        from app.analysis.ffmpeg_frames import FFmpegFrameSource

        options = {"mode": "ffmpeg_cuda", "max_side": 960, "ffmpeg": "ffmpeg", "vaapi_device": ""}
        capabilities = self.capabilities(scale_cuda=False)
        with patch("app.analysis.ffmpeg_frames.probe_ffmpeg", return_value=capabilities):
            source = FFmpegFrameSource("rtsp://example/live", 5, options)
            source._raw_size = (960, 540)
            source._raw_output = True
            filters = source._command("cuda")[source._command("cuda").index("-vf") + 1]
        self.assertLess(filters.index("hwdownload"), filters.index("scale=960:540"))

    def test_upstream_failure_keeps_hardware_decoder(self):
        from app.analysis.ffmpeg_frames import FFmpegFrameSource, _classify_first_frame_failure

        self.assertEqual(
            _classify_first_frame_failure(
                EOFError("decoder exited"), "Error opening input files: Invalid data found"),
            "source",
        )
        self.assertEqual(_classify_first_frame_failure(EOFError("decoder exited"), ""), "source")
        self.assertEqual(
            _classify_first_frame_failure(
                ValueError("bad"), "Cannot load libcuda.so.1"),
            "hardware",
        )

        options = {"mode": "auto", "max_side": 960, "ffmpeg": "ffmpeg", "vaapi_device": ""}
        with patch("app.analysis.ffmpeg_frames.probe_ffmpeg", return_value=self.capabilities()):
            source = FFmpegFrameSource("rtsp://example/live", 5, options)
            source._process = Mock()
            source._process.stdout = Mock()
            source._process.poll.return_value = None
            source._disconnect = Mock()
            source._read_frame = Mock(side_effect=EOFError("decoder exited"))
            source._last_stderr = lambda: "Error opening input files: Invalid data found"
            ok, frame = source.read()
            self.assertFalse(ok)
            self.assertIsNone(frame)
            self.assertIsNone(source._fallback)
            source._disconnect.assert_called()

    def test_hardware_failure_downgrades_then_retries_with_backoff(self):
        from app.analysis import ffmpeg_frames
        from app.analysis.ffmpeg_frames import FFmpegFrameSource

        options = {"mode": "auto", "max_side": 960, "ffmpeg": "ffmpeg", "vaapi_device": ""}
        with patch("app.analysis.ffmpeg_frames.probe_ffmpeg", return_value=self.capabilities()):
            source = FFmpegFrameSource("rtsp://example/live", 5, options)
            source._process = Mock()
            source._process.stdout = Mock()
            source._process.poll.return_value = None
            source._disconnect = Mock()
            source._read_frame = Mock(side_effect=ValueError("hw"))
            source._last_stderr = lambda: "Cannot load libcuda.so.1"
            source.read()
        self.assertTrue(source._fallback.startswith("hardware_first_frame_"))
        self.assertEqual(source._hardware_retry_failures, 1)
        # Retry only after the backoff window; a single error must not thrash.
        with patch.object(ffmpeg_frames.time, "monotonic", return_value=source._hardware_retry_ts + 1):
            source._process = None
            source._resolve_backend = Mock(return_value="cpu")
            source._read_frame = Mock(return_value=object())
            with patch.object(source, "_prepare_output_format"):
                source.read()
        self.assertTrue(source._fallback.startswith("hardware_first_frame_"))


class DecoderMigrationTests(DatabaseTestCase):
    def _camera(self, code, decoder):
        from app.models import StreamModel

        return StreamModel.objects.create(
            user_id=1, sort=0, code=code, name=code, nickname=code,
            pull_stream_type=1, pull_stream_transfer_mode=0, pull_stream_port=554,
            forward_state=1, analysis_decoder=decoder,
        )

    def test_migrates_non_auto_decoders_in_one_update(self):
        import json
        from app.views.StreamView import api_openMigrateDecoders

        old_opencv = self._camera("decoder-a", "opencv")
        old_cuda = self._camera("decoder-b", "ffmpeg_cuda")
        already_auto = self._camera("decoder-c", "auto")
        request = RequestFactory().post(
            "/stream/openMigrateDecoders", data=json.dumps({"mode": "auto"}),
            content_type="application/json",
        )
        request.session = {"user": {"id": 1}}

        payload = json.loads(api_openMigrateDecoders(request).content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"], {"updated": 2, "mode": "auto"})
        for camera in (old_opencv, old_cuda, already_auto):
            camera.refresh_from_db()
            self.assertEqual(camera.analysis_decoder, "auto")

    def test_rejects_unknown_decoder_without_touching_rows(self):
        import json
        from app.views.StreamView import api_openMigrateDecoders

        camera = self._camera("decoder-d", "opencv")
        request = RequestFactory().post(
            "/stream/openMigrateDecoders", data=json.dumps({"mode": "bogus"}),
            content_type="application/json",
        )
        request.session = {"user": {"id": 1}}

        payload = json.loads(api_openMigrateDecoders(request).content)
        self.assertEqual(payload["code"], 0)
        camera.refresh_from_db()
        self.assertEqual(camera.analysis_decoder, "opencv")


class ModelRevisionsTests(DatabaseTestCase):
    def test_restore_configuration_and_reject_changed_artifact(self):
        from app.models import AlgorithmModel
        from app.services.model_revisions import capture_revision, rollback_revision

        with TemporaryDirectory() as directory:
            weight = Path(directory) / "test.onnx"
            weight.write_bytes(b"artifact")
            model = AlgorithmModel.objects.create(name="test", model_file=str(weight))
            first = capture_revision(model)
            model.input_width = 320
            model.save()
            second = capture_revision(model)
            rollback_revision(model.pk, first.pk)
            model.refresh_from_db()
            self.assertEqual((model.input_width, model.active_revision), (640, first.pk))
            weight.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                rollback_revision(model.pk, second.pk)
            model.refresh_from_db()
            self.assertEqual(model.active_revision, first.pk)


class RuntimeProtocolTests(TestCase):
    def test_allowlisted_methods_and_version(self):
        from app.analysis.runtime_ipc import dispatch

        manager = Mock()
        lookup = Mock()
        request = {"version": 1, "method": "start", "args": [3]}
        dispatch(manager, request, lookup)
        lookup.assert_called_once_with(3)
        manager.start.assert_called_once_with(lookup.return_value)
        for invalid in (dict(request, version=2), dict(request, method="shutdown")):
            with self.assertRaises(ValueError):
                dispatch(manager, invalid, lookup)


class StreamHealthSemanticsTests(TestCase):
    def test_low_rate_idle_window_is_not_reported_as_camera_fault(self):
        from app.analysis.manager import AnalysisManager

        manager = AnalysisManager.__new__(AnalysisManager)
        manager._pipelines = {7: {"desired_config_revision": "rev-1"}}
        info = {
            "stream_health": "ok",
            "analysis_fps": 0.0,
            "analyze_fps_target": 0.2,
            "stalled_sec": 0.4,
            "heartbeat_at": time.time(),
            "applied_config_revision": "rev-1",
            "inference_degraded": False,
            "active_zone_ids": [8],
        }
        result = manager._enrich_pipeline_status(7, info, names={7: "low-rate"})
        self.assertTrue(result["healthy"])

    def test_disconnected_source_keeps_pipeline_running(self):
        from app.analysis.pipeline import CameraPipeline

        class _Plan(object):
            zones = ()

        pipeline = CameraPipeline.__new__(CameraPipeline)
        pipeline.stream_id = 7
        pipeline._running = True
        pipeline._last_frame_ts = 0.0
        pipeline._decoded_count = 0
        pipeline._analysis_fps = 0.0
        pipeline._start_ts = 900.0
        pipeline._config_revision = ""
        pipeline._model_health = {}
        pipeline._zone_health = {}
        pipeline._execution_plan = _Plan()
        pipeline._shed_until = 0.0
        pipeline._shed_count = 0
        pipeline._alarm_counts = {}
        pipeline._algorithm_name = ""
        pipeline._detector = None
        pipeline._detectors = []
        pipeline._frame_index = 0
        pipeline._analyzed_count = 0
        pipeline._dropped_count = 0
        pipeline._decode_fps = 0.0
        pipeline.zone_polygons = []
        pipeline.analyze_fps = 5
        pipeline._frame_source = Mock()
        pipeline._frame_source.health_snapshot.return_value = {
            "stream_health": "disconnected", "stalled_sec": 45.0, "reconnect_fail_count": 12,
        }
        with patch("app.analysis.pipeline.time.time", return_value=1000.0), \
                patch("app.analysis.remote_detector.frame_transport_stats", return_value={}):
            status = pipeline.status()
        self.assertTrue(status["running"])
        self.assertEqual(status["stream_health"], "disconnected")


class StreamAnalysisSchemaTests(DatabaseTestCase):
    def test_upgrade_backfills_desired_state_for_enabled_zones(self):
        from app.models import StreamModel, ZoneModel
        from app.utils.schema_upgrade import _backfill_analysis_enabled
        from django.db import connection

        running = StreamModel.objects.create(
            user_id=1, sort=0, code="bf-run", name="bf-run", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=0,
            analysis_enabled=0,
        )
        idle = StreamModel.objects.create(
            user_id=1, sort=0, code="bf-idle", name="bf-idle", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=0,
            analysis_enabled=0,
        )
        ZoneModel.objects.create(stream=running, name="区域", coordinates="[]", state=1)
        ZoneModel.objects.create(stream=idle, name="区域", coordinates="[]", state=0)
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS av_schema_meta "
                "(name VARCHAR(64) PRIMARY KEY, value VARCHAR(200) NOT NULL DEFAULT '')"
            )
            cursor.execute("DELETE FROM av_schema_meta WHERE name = %s", ("stream_analysis_enabled_v1",))
        _backfill_analysis_enabled()
        running.refresh_from_db()
        idle.refresh_from_db()
        self.assertEqual(running.analysis_enabled, 1)
        self.assertEqual(idle.analysis_enabled, 0)
        running.analysis_enabled = 0
        running.save(update_fields=["analysis_enabled"])
        _backfill_analysis_enabled()
        running.refresh_from_db()
        self.assertEqual(running.analysis_enabled, 0)


class ManagerStartConcurrencyTests(DatabaseTestCase):
    def test_start_does_not_block_status_queries_for_other_cameras(self):
        import threading
        import time
        from app.analysis.manager import AnalysisManager
        from app.models import StreamModel

        camera = StreamModel.objects.create(
            user_id=1, sort=0, code="conc-start", app="live", name="conc-start",
            pull_stream_url="rtsp://127.0.0.1/conc", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=1,
        )
        manager = AnalysisManager.__new__(AnalysisManager)
        manager._lock = threading.RLock()
        manager._pipelines = {}
        manager._starting = set()
        manager._target_fps = 5
        manager._dispatcher = None
        manager._status_dict = None
        manager._worker_pool = Mock()

        release = threading.Event()

        def slow_resolve(_stream, **_kwargs):
            release.wait(2.0)
            return []

        observed = {}
        manager._resolve_algorithms_for_stream = slow_resolve
        manager._load_zones = lambda _sid: []
        manager._use_multiprocess = lambda: True
        manager._start_process = lambda *args: (True, "started")
        manager._is_pipeline_alive = lambda item: bool(item and item.get("running"))

        def starter():
            observed["start"] = manager.start(camera)

        manager._start_process = lambda *args: (
            manager._pipelines.__setitem__(camera.pk, {
                "mode": "process", "running": True, "process": Mock(is_alive=lambda: True),
            }) or (True, "started"))

        thread = threading.Thread(target=starter)
        thread.start()
        begin = time.monotonic()
        self.assertFalse(manager.is_starting(camera.pk + 999))
        elapsed = time.monotonic() - begin
        release.set()
        thread.join(5)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(observed["start"], (True, "started"))


class AnalysisWatchdogTests(DatabaseTestCase):
    def setUp(self):
        from app.analysis import watchdog
        from app.models import StreamModel

        watchdog.reset_status()
        self.watchdog = watchdog
        self.StreamModel = StreamModel
        self.stream = StreamModel.objects.create(
            user_id=1, sort=0, code="wd-camera", app="live", name="wd-camera",
            pull_stream_url="rtsp://127.0.0.1/live", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=1,
            analysis_enabled=1,
        )

    def _manager(self, running=False, info=None):
        manager = MagicMock()
        manager.is_running.return_value = running
        manager.start.return_value = (True, "started")
        manager.get_pipeline_info.return_value = info or {}
        return manager

    def test_restarts_pipeline_that_is_desired_but_gone(self):
        manager = self._manager(running=False)
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(False, "proxy present")):
            result = self.watchdog.run_once(manager, now=1000.0)
        self.assertEqual(result["recovered"], 1)
        manager.start.assert_called_once()
        self.assertEqual(manager.start.call_args.args[0].pk, self.stream.pk)
        record = self.watchdog.status()["streams"][str(self.stream.pk)]
        self.assertEqual(record["action"], "started")

    def test_does_not_revive_after_operator_stop(self):
        self.stream.analysis_enabled = 0
        self.stream.forward_state = 0
        self.stream.save(update_fields=["analysis_enabled", "forward_state"])
        manager = self._manager(running=False)
        result = self.watchdog.run_once(manager, now=1000.0)
        self.assertEqual(result["desired"], 0)
        manager.start.assert_not_called()

    def test_stops_pipeline_after_last_binding_is_removed(self):
        self.stream.analysis_enabled = 0
        self.stream.save(update_fields=["analysis_enabled"])
        manager = self._manager(running=True)
        manager.list_running.return_value = [self.stream.pk]

        self.watchdog.run_once(manager, now=1000.0)

        manager.stop.assert_called_once_with(self.stream.pk, keep_desired=True)

    def test_offline_camera_repairs_proxy_without_killing_pipeline(self):
        manager = self._manager(running=True, info={
            "stream_health": "disconnected", "stalled_sec": 600.0, "decoded_count": 0,
        })
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(True, "added")) as proxy:
            result = self.watchdog.run_once(manager, now=1000.0)
        self.assertEqual(result["proxy_restored"], 1)
        self.assertEqual(result["restarted"], 0)
        manager.stop.assert_not_called()
        proxy.assert_called_once()
        record = self.watchdog.status()["streams"][str(self.stream.pk)]
        self.assertEqual(record["action"], "proxy_restored")

    def test_stalled_pipeline_is_rebuilt_with_desired_intent_kept(self):
        manager = self._manager(running=True, info={
            "stream_health": "stalled", "stalled_sec": 120.0, "decoded_count": 500,
        })
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(False, "proxy present")):
            result = self.watchdog.run_once(manager, now=1000.0)
        self.assertEqual(result["restarted"], 1)
        manager.stop.assert_called_once_with(self.stream.pk, keep_desired=True)
        manager.start.assert_called_once()

    def test_proxy_retry_is_throttled_between_passes(self):
        manager = self._manager(running=True, info={
            "stream_health": "disconnected", "stalled_sec": 600.0, "decoded_count": 0,
        })
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(False, "404")) as proxy:
            self.watchdog.run_once(manager, now=1000.0)
            self.watchdog.run_once(manager, now=1005.0)
        self.assertEqual(proxy.call_count, 1)
        manager.stop.assert_not_called()

    def test_proxy_rebuilt_when_lost_and_pipeline_is_stalled(self):
        manager = self._manager(running=True, info={
            "stream_health": "stalled", "stalled_sec": 200.0, "decoded_count": 800,
        })
        manager.start.return_value = (True, "started")
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(True, "proxy restored")):
            result = self.watchdog.run_once(manager, now=1000.0)
        self.assertEqual(result["restarted"], 1)
        self.assertEqual(result["proxy_restored"], 1)
        manager.stop.assert_called_once_with(self.stream.pk, keep_desired=True)

    def test_cold_start_rebuilds_pipeline_after_proxy_restore(self):
        manager = self._manager(running=False)
        with patch.object(self.watchdog, "_ensure_proxy",
                          side_effect=[(True, "proxy restored"), (False, "proxy present")]):
            first = self.watchdog.run_once(manager, now=1000.0)
            second = self.watchdog.run_once(manager, now=1040.0)
        self.assertEqual(first["recovered"], 0)
        self.assertEqual(second["recovered"], 1)
        manager.start.assert_called_once()

    def test_start_failure_uses_backoff(self):
        manager = self._manager(running=False)
        manager.start.return_value = (False, "rtsp timeout")
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(False, "proxy present")):
            self.watchdog.run_once(manager, now=1000.0)
            self.watchdog.run_once(manager, now=1005.0)
        self.assertEqual(manager.start.call_count, 1)
        record = self.watchdog.status()["streams"][str(self.stream.pk)]
        self.assertEqual(record["start_failures"], 1)

    def test_stale_proxy_is_rebuilt_even_while_a_preview_reader_holds_it(self):
        # ZLM keeps listing a dead proxy with clients>0 after the upstream
        # dropped. Skipping the rebuild because "somebody is watching" leaves
        # both the preview and analysis stuck forever.
        from app.utils import GlobalUtils

        entries = [{"app": self.stream.app, "name": self.stream.name, "clients": 2}]
        with patch.object(self.watchdog, "_media_entries", return_value=entries), \
                patch.object(self.watchdog, "_proxy_stale", return_value=True), \
                patch.object(self.watchdog, "_invalidate_media_cache"):
            deleted = MagicMock()
            with patch.object(GlobalUtils.g_zlm, "delStreamProxy", deleted), \
                    patch.object(GlobalUtils.GlobalUtils, "addStreamProxy",
                                 return_value=(True, "ok")) as added:
                ok, message = self.watchdog._ensure_proxy(self.stream)
        self.assertTrue(ok)
        self.assertEqual(message, "proxy restored")
        deleted.assert_called_once()
        added.assert_called_once()

    def test_healthy_proxy_with_readers_is_left_alone(self):
        from app.utils import GlobalUtils

        entries = [{"app": self.stream.app, "name": self.stream.name, "clients": 2}]
        with patch.object(self.watchdog, "_media_entries", return_value=entries), \
                patch.object(self.watchdog, "_proxy_stale", return_value=False):
            with patch.object(GlobalUtils.g_zlm, "delStreamProxy") as deleted:
                ok, message = self.watchdog._ensure_proxy(self.stream)
        self.assertFalse(ok)
        self.assertEqual(message, "proxy present")
        deleted.assert_not_called()

    def test_offline_media_entry_is_detected_without_extra_probe(self):
        from app.utils import GlobalUtils

        entries = [{"app": self.stream.app, "name": self.stream.name,
                    "clients": 1, "is_online": 0}]
        with patch.object(self.watchdog, "_media_entries", return_value=entries), \
                patch.object(self.watchdog, "_proxy_stale", return_value=False) as stale:
            with patch.object(GlobalUtils.g_zlm, "delStreamProxy") as deleted, \
                    patch.object(GlobalUtils.GlobalUtils, "addStreamProxy",
                                 return_value=(True, "ok")):
                ok, message = self.watchdog._ensure_proxy(self.stream)
        # ``is_online=0`` is conclusive, so no getMediaInfo round trip is made.
        stale.assert_not_called()
        self.assertTrue(ok)
        deleted.assert_called_once()

    def test_forward_only_proxy_that_went_offline_is_rebuilt(self):
        from app.utils import GlobalUtils

        entries = [{"app": self.stream.app, "name": self.stream.name, "is_online": 0}]
        with patch.object(self.watchdog, "_media_entries", return_value=entries), \
                patch.object(self.watchdog, "_forward_streams", return_value=[self.stream]), \
                patch.object(self.watchdog, "_invalidate_media_cache"):
            with patch.object(GlobalUtils.g_zlm, "delStreamProxy") as deleted, \
                    patch.object(GlobalUtils.GlobalUtils, "addStreamProxy",
                                 return_value=(True, "ok")) as added:
                repaired = self.watchdog._reconcile_forward_proxies(1000.0, 30, {})
        self.assertEqual(repaired, 1)
        deleted.assert_called_once()
        added.assert_called_once()

    def test_cold_start_waits_for_proxy_then_retries(self):
        manager = self._manager(running=False)
        with patch.object(self.watchdog, "_ensure_proxy", return_value=(True, "added")) as proxy:
            first = self.watchdog.run_once(manager, now=1000.0)
            second = self.watchdog.run_once(manager, now=1003.0)
        self.assertEqual(first["recovered"], 0)
        self.assertEqual(first["proxy_restored"], 1)
        manager.start.assert_not_called()
        self.assertEqual(proxy.call_count, 1)
        record = self.watchdog.status()["streams"][str(self.stream.pk)]
        self.assertEqual(record["action"], "waiting_proxy")

    def test_status_is_exposed_through_runtime_config(self):
        from app.analysis import watchdog
        snapshot = watchdog.status()
        self.assertIn("streams", snapshot)
        self.assertIn("proxy_restored", snapshot)

    def test_forward_proxy_is_repaired_for_viewable_camera(self):
        from app.models import StreamModel

        stream = StreamModel.objects.create(
            user_id=1, sort=0, code="fwd-camera", app="live", name="fwd-camera",
            pull_stream_url="rtsp://127.0.0.1/fwd", pull_stream_type=1,
            pull_stream_transfer_mode=0, pull_stream_port=554, forward_state=1,
            analysis_enabled=0,
        )
        manager = self._manager(running=False)
        self.stream.analysis_enabled = 0
        self.stream.forward_state = 0
        self.stream.save(update_fields=["analysis_enabled", "forward_state"])
        fake_zlm = MagicMock()
        fake_zlm.getMediaList.return_value = []
        proxy = MagicMock(return_value=(True, "added"))
        with patch("app.utils.GlobalUtils.g_zlm", fake_zlm), \
                patch("app.utils.GlobalUtils.GlobalUtils.addStreamProxy", proxy), \
                patch.object(self.watchdog, "_still_desired", return_value=True):
            result = self.watchdog.run_once(manager, now=2000.0)
        self.assertEqual(result["forward_repaired"], 1)
        self.assertEqual(proxy.call_count, 1)
        stream.refresh_from_db()
        self.assertEqual(stream.forward_state, 1)

    def test_media_list_is_fetched_once_per_pass(self):
        from app.analysis import watchdog as wd

        wd._invalidate_media_cache()
        fake = MagicMock()
        fake.getMediaList.return_value = [{"app": "live", "name": "x", "clients": 0}]
        with patch("app.utils.GlobalUtils.g_zlm", fake):
            for _ in range(20):
                wd._media_entries()
        self.assertEqual(fake.getMediaList.call_count, 1)

    def test_stale_proxy_is_deleted_before_recreating(self):
        from app.analysis import watchdog as wd

        fake_zlm = MagicMock()
        fake_zlm.getMediaInfo.return_value = {}
        proxy = MagicMock(return_value=(True, "added"))
        with patch.object(wd, "_media_entries",
                          return_value=[{"app": self.stream.app, "name": self.stream.name,
                                         "clients": 0}]), \
                patch("app.utils.GlobalUtils.g_zlm", fake_zlm), \
                patch("app.utils.GlobalUtils.GlobalUtils.addStreamProxy", proxy):
            ok, message = wd._ensure_proxy(self.stream)
        self.assertTrue(ok)
        self.assertEqual(message, "proxy restored")
        fake_zlm.delStreamProxy.assert_called_once_with(app=self.stream.app, name=self.stream.name)
        proxy.assert_called_once()

    def test_live_viewed_but_dead_proxy_is_rebuilt(self):
        # ``clients>0`` alone must not block recovery: ZLM reports readers on
        # a proxy whose media info is already gone, and both the preview and
        # the analysis pipeline would stay black until an operator intervenes.
        from app.analysis import watchdog as wd

        fake_zlm = MagicMock()
        fake_zlm.getMediaInfo.return_value = {}
        proxy = MagicMock(return_value=(True, "added"))
        with patch.object(wd, "_media_entries",
                          return_value=[{"app": self.stream.app, "name": self.stream.name,
                                         "clients": 2}]), \
                patch("app.utils.GlobalUtils.g_zlm", fake_zlm), \
                patch("app.utils.GlobalUtils.GlobalUtils.addStreamProxy", proxy):
            ok, message = wd._ensure_proxy(self.stream)
        self.assertTrue(ok)
        self.assertEqual(message, "proxy restored")
        fake_zlm.delStreamProxy.assert_called_once()
        proxy.assert_called_once()

    def test_repeated_proxy_repairs_back_off(self):
        from app.analysis import watchdog as wd

        record = {}
        for _ in range(5):
            wd._note_proxy_repair(record)
        self.assertTrue(wd._proxy_repair_blocked(record, time.monotonic()))
        self.assertEqual(record["action"], "proxy_backoff")
        self.assertFalse(wd._proxy_repair_blocked(record, time.monotonic() + 400))
        self.assertEqual(record["proxy_repair_blocked_until"], 0.0)


class YoloPostprocessTests(TestCase):
    def test_yolo26_end2end_xyxy_output(self):
        from app.analysis.engines.yolo_postprocess import decode_outputs

        outputs = [np.zeros((1, 300, 6), dtype=np.float32)]
        outputs[0][0, 0] = [100, 200, 300, 400, 0.9, 0]
        outputs[0][0, 1] = [10, 10, 20, 20, 0.1, 0]
        results = decode_outputs(
            outputs, "yolo26", "detect", ["human"], (640, 640),
            0.4, 0.5, (1280, 720), strict=True,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["label"], "human")
        self.assertEqual(results[0]["box"], [200, 225, 600, 450])

    def test_regular_two_class_output_is_not_treated_as_end2end(self):
        from app.analysis.engines.yolo_postprocess import decode_outputs

        outputs = [np.zeros((1, 6, 8400), dtype=np.float32)]
        outputs[0][0, :4, 0] = [320, 320, 100, 100]
        outputs[0][0, 4, 0] = 0.9
        results = decode_outputs(
            outputs, "yolo8", "detect", ["fire", "smoke"], (640, 640),
            0.4, 0.5, (1280, 720), strict=True,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["label"], "fire")
