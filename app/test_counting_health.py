from datetime import datetime, timedelta
from unittest import TestCase

from django.test import TestCase as DatabaseTestCase

from app.models import BizAlgorithmModel, CountBucketModel


class CountingPeriodTests(TestCase):
    def test_period_start_boundaries(self):
        from app.services.counting_service import period_start

        now = datetime(2026, 11, 25, 7, 30)
        self.assertEqual(period_start("day", now=now), datetime(2026, 11, 25, 0, 0))
        self.assertEqual(period_start("hour", now=now), datetime(2026, 11, 25, 7, 0))
        self.assertEqual(period_start("shift", 8, now=now), datetime(2026, 11, 24, 8, 0))
        self.assertEqual(period_start("shift", 6, now=now), datetime(2026, 11, 25, 6, 0))
        self.assertEqual(period_start("none", now=now), datetime(1970, 1, 1))


class CountingReportTests(DatabaseTestCase):
    def setUp(self):
        self.day_rule = BizAlgorithmModel.objects.create(
            name="白天计数", post_process="LINE_COUNT", count_mode=1, count_period="day")
        self.hour_rule = BizAlgorithmModel.objects.create(
            name="小时计数", post_process="LINE_COUNT", count_mode=1, count_period="hour")
        end = datetime(2026, 11, 25, 12, 0)
        CountBucketModel.objects.create(
            stream_id=1, zone_id=10, biz_id=self.day_rule.id, direction="forward",
            label="person", bucket_start=end - timedelta(hours=3), count=4)
        CountBucketModel.objects.create(
            stream_id=1, zone_id=11, biz_id=self.hour_rule.id, direction="forward",
            label="person", bucket_start=end - timedelta(hours=1), count=7)
        self.end = end

    def test_default_report_uses_each_rule_period(self):
        from app.services.counting_service import traffic_report

        report = traffic_report(end=self.end)
        self.assertEqual(report["total_in"], 4)
        self.assertEqual([row["name"] for row in report["rules"]], ["白天计数"])

    def test_explicit_range_ignores_period_reset(self):
        from app.services.counting_service import traffic_report

        report = traffic_report(start=self.end - timedelta(days=1), end=self.end)
        self.assertEqual(report["total_in"], 11)

    def test_count_direction_filter(self):
        from app.services.counting_service import traffic_report

        self.day_rule.count_direction = "reverse"
        self.day_rule.save(update_fields=["count_direction"])
        report = traffic_report(end=self.end)
        self.assertEqual(report["total_in"], 0)
        self.assertEqual(report["total_out"], 0)


class StreamHealthAlertTests(TestCase):
    def setUp(self):
        from app.services import stream_health_alerts

        stream_health_alerts._STATE.clear()
        self.module = stream_health_alerts
        self.item = {
            "stream_id": 1, "name": "cam1", "zone_count": 2,
            "state": "stalled", "state_label": "断流", "reason": "无帧",
            "online": True, "analysis_fps": 0, "decode_fps": 0, "stalled_sec": 20,
        }

    def test_alerts_after_grace_and_recovers_once(self):
        self.assertEqual(self.module.evaluate([self.item], now=1000), [])
        events = self.module.evaluate([self.item], now=1070)
        self.assertEqual(events[0][0], "unhealthy")
        self.assertEqual(self.module.evaluate([self.item], now=1100), [])
        healthy = dict(self.item, state="ok")
        events = self.module.evaluate([healthy], now=1200)
        self.assertEqual(events[0][0], "recovered")
        self.assertEqual(self.module.evaluate([healthy], now=1300), [])

    def test_unconfigured_stream_does_not_alert(self):
        item = dict(self.item, zone_count=0)
        self.assertEqual(self.module.evaluate([item], now=1000), [])
        self.assertEqual(self.module.evaluate([item], now=1100), [])
