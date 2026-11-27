import json
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase

from app.services import top_metrics
from app.views.IndexView import api_openTopMetrics


class _FakeFile:
    def __init__(self, content):
        self._lines = content.splitlines(keepends=True)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def readlines(self):
        return self._lines


class TopMetricsTest(SimpleTestCase):
    def setUp(self):
        top_metrics.reset_state()

    def tearDown(self):
        top_metrics.reset_state()

    def test_proc_net_dev_skips_loopback_and_virtual(self):
        content = (
            "Inter-|   Receive |  Transmit\n"
            " face |bytes    packets\n"
            "    lo: 999999 1 0 0 0 0 0 0 999999 1 0 0 0 0 0 0\n"
            "enp1s0: 1000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0\n"
            "docker0: 5000 1 0 0 0 0 0 0 6000 1 0 0 0 0 0 0\n"
            "veth12ab: 7000 1 0 0 0 0 0 0 8000 1 0 0 0 0 0 0\n"
        )
        with patch("builtins.open", return_value=_FakeFile(content)):
            self.assertEqual(top_metrics._read_proc_net_dev(), (1000, 2000))

    def test_proc_net_dev_keeps_delta_when_only_virtual_nics(self):
        content = (
            "a\nb\n"
            "lo: 1 1 0 0 0 0 0 0 1 1 0 0 0 0 0 0\n"
            "docker0: 50 1 0 0 0 0 0 0 60 1 0 0 0 0 0 0\n"
        )
        with patch("builtins.open", return_value=_FakeFile(content)):
            self.assertEqual(top_metrics._read_proc_net_dev(), (50, 60))

    def test_network_rates_use_deltas(self):
        samples = iter([(1000, 2000), (3048, 4048)])
        with patch.object(top_metrics, "read_network_bytes", side_effect=lambda: next(samples)):
            first = top_metrics._net_rates(100.0)
            self.assertIsNone(first["rx_bps"])
            second = top_metrics._net_rates(102.0)
        self.assertAlmostEqual(second["rx_bps"], 1024.0)
        self.assertAlmostEqual(second["tx_bps"], 1024.0)

    def test_counter_reset_is_clamped_to_zero(self):
        self.assertEqual(top_metrics._rate(5, 100, 2.0), 0)
        self.assertIsNone(top_metrics._rate(5, 100, 0))

    def test_build_prefers_inference_throughput(self):
        analysis = {
            "running_streams": [
                {"decode_fps": 12.5, "analysis_fps": 2.0},
                {"decode_fps": "7.5", "analysis_fps": 3},
            ],
            "generated_at": 100.0,
            "inference_scheduler": {
                "executions": {"batch_frames": 100, "batch_forwards": 20},
            },
            "inference_config": {"workers": 15, "workers_effective": 4},
            "inference_workers_alive": 2,
            "inference_request_backlog": 1,
            "inference_response_backlog": 2,
            "engine_instances": [{}, {}],
        }
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), \
                patch.object(top_metrics, "read_network_bytes", return_value=(1000, 1000)):
            first = top_metrics._build(100.0)
            self.assertIsNone(first["inference"]["img_per_sec"])
            self.assertEqual(first["inference"]["source"], "inference")
            analysis["inference_scheduler"]["executions"].update(
                batch_frames=300, batch_forwards=40)
            analysis["generated_at"] = 102.0
            second = top_metrics._build(102.0)
        self.assertEqual(second["decode"]["fps"], 20.0)
        self.assertEqual(second["inference"]["img_per_sec"], 100.0)
        self.assertEqual(second["inference"]["forward_per_sec"], 10.0)
        self.assertEqual(second["inference"]["backlog"], 3)
        self.assertEqual(second["inference"]["models"], 2)
        self.assertEqual(second["inference"]["workers"], 15)
        self.assertEqual(second["inference"]["workers_effective"], 4)

    def test_same_snapshot_keeps_previous_rate(self):
        analysis = {
            "running_streams": [],
            "generated_at": 100.0,
            "inference_scheduler": {
                "executions": {"batch_frames": 100, "batch_forwards": 20},
            },
            "inference_config": {"workers": 2},
        }
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), \
                patch.object(top_metrics, "read_network_bytes", return_value=(1, 1)):
            top_metrics._build(100.0)
            analysis["inference_scheduler"]["executions"].update(
                batch_frames=300, batch_forwards=40)
            analysis["generated_at"] = 102.0
            top_metrics._build(102.0)
            # 状态聚合 2 秒缓存：同一份快照再次到达时不能把速率刷成 0。
            cached = top_metrics._build(103.5)
        self.assertEqual(cached["inference"]["img_per_sec"], 100.0)

    def test_executions_counter_wins_over_batch_frames(self):
        analysis = {
            "running_streams": [],
            "generated_at": 10.0,
            "inference_scheduler": {
                "executions": {
                    "executions": 1000,
                    "batch_frames": 3,
                    "batch_forwards": 1,
                },
            },
            "inference_config": {"workers": 2},
        }
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), \
                patch.object(top_metrics, "read_network_bytes", return_value=(1, 1)):
            first = top_metrics._build(10.0)
            self.assertEqual(first["inference"]["frames_key"], "executions")
            self.assertIsNone(first["inference"]["img_per_sec"])
            analysis["inference_scheduler"]["executions"]["executions"] = 1100
            analysis["generated_at"] = 12.0
            second = top_metrics._build(12.0)
        self.assertEqual(second["inference"]["img_per_sec"], 50.0)

    def test_build_falls_back_to_analysis_fps_without_pool(self):
        analysis = {
            "running_streams": [{"decode_fps": 10, "analysis_fps": 2.5}],
            "inference_scheduler": {},
            "inference_config": {"workers": 0},
        }
        with patch("app.views.ControlView.build_analysis_status_data", return_value=analysis), \
                patch.object(top_metrics, "read_network_bytes", return_value=None):
            data = top_metrics._build(100.0)
        self.assertEqual(data["inference"]["source"], "analysis")
        self.assertEqual(data["inference"]["img_per_sec"], 2.5)
        self.assertFalse(data["net"]["available"])

    def test_view_requires_auth(self):
        request = RequestFactory().get("/index/openTopMetrics")
        response = api_openTopMetrics(request)
        payload = json.loads(response.content)
        self.assertEqual(payload["code"], 0)

    def test_view_returns_metrics_for_logged_in_user(self):
        request = RequestFactory().get("/index/openTopMetrics")
        request.session = {"user": {"id": 1, "username": "tester"}}
        with patch("app.services.top_metrics.collect", return_value={"net": {}}):
            response = api_openTopMetrics(request)
        payload = json.loads(response.content)
        self.assertEqual(payload["code"], 1000)
        self.assertEqual(payload["data"], {"net": {}})
