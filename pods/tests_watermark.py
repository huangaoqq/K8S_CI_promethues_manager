from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from .config import load_config
from .exceptions import AppError, UpstreamDataError
from .models import AlertSetting, Cluster, WatermarkSample, WatermarkSnapshot
from .webhook_security import validate_webhook_url
from .watermark import (
    ALL_PHASE_SELECTOR,
    _build_watermark_payload,
    _primary_requests_expr,
    check_cluster_alert,
    ensure_watermark_snapshots,
    get_alert_settings,
    get_cluster_watermark,
    get_watermark_sample_settings,
    sample_due_watermark_snapshots,
    update_alert_settings,
    update_watermark_sample_settings,
    watermark_date_range,
)


def local_dt(day: date, hour: int = 10, minute: int = 0) -> datetime:
    return datetime.combine(
        day,
        time(hour, minute),
        tzinfo=ZoneInfo(settings.TIME_ZONE),
    )


class WatermarkTests(TestCase):
    def setUp(self):
        self.cluster, _ = Cluster.objects.get_or_create(
            name="default",
            defaults={"auth_mode": "in_cluster"},
        )
        self.user = User.objects.create_superuser("tester", "", "pw")
        self.client.force_login(self.user)

    def test_date_range_is_24_hours(self):
        date_value, start, end, _now = watermark_date_range("2026-12-01")
        self.assertEqual(date_value, "2026-12-01")
        self.assertEqual(int(end - start), 86400)

    def test_invalid_date(self):
        with self.assertRaises(AppError):
            watermark_date_range("2026-13-01")

    def test_day_watermark_reads_periodic_samples(self):
        day = date(2026, 11, 30)
        WatermarkSample.objects.create(
            cluster=self.cluster,
            sampled_at=local_dt(day, 10, 0),
            cpu_pct=50.0,
            memory_pct=40.0,
            metric_style="new",
        )
        WatermarkSample.objects.create(
            cluster=self.cluster,
            sampled_at=local_dt(day, 10, 10),
            cpu_pct=80.0,
            memory_pct=60.0,
            metric_style="new",
        )
        self.cluster.watermark_cpu_threshold_pct = 70.0
        self.cluster.watermark_memory_threshold_pct = 75.0
        self.cluster.save(
            update_fields=[
                "watermark_cpu_threshold_pct",
                "watermark_memory_threshold_pct",
            ]
        )

        data = get_cluster_watermark(
            self.cluster,
            start_date_raw="2026-11-30",
            end_date_raw="2026-11-30",
        )
        self.assertEqual(data["mode"], "day")
        self.assertEqual(data["date"], "2026-11-30")
        self.assertEqual(data["sample_count"], 2)
        self.assertEqual(data["summary"]["cpu"]["peak"], 80.0)
        self.assertEqual(data["summary"]["cpu"]["avg"], 65.0)
        self.assertEqual(data["summary"]["memory"]["peak"], 60.0)
        self.assertEqual(data["summary"]["memory"]["avg"], 50.0)
        self.assertEqual(len(data["series"]["cpu"]), 2)
        self.assertEqual(len(data["series"]["memory"]), 2)
        self.assertNotIn("running", data["series"])
        self.assertEqual(data["thresholds"]["cpu"], 70.0)
        self.assertEqual(data["thresholds"]["memory"], 75.0)
        # Chart thresholds are independent from backend alert thresholds.
        self.assertEqual(
            AlertSetting.get_for_cluster(self.cluster).cpu_threshold_pct,
            80.0,
        )
        self.assertEqual(data["sample_interval_seconds"], 600)
        self.assertEqual(data["data_source"], "database")

    def test_day_watermark_empty_returns_warning(self):
        data = get_cluster_watermark(
            self.cluster,
            start_date_raw="2026-11-28",
            end_date_raw="2026-11-28",
        )
        self.assertEqual(data["mode"], "day")
        self.assertEqual(data["sample_count"], 0)
        self.assertEqual(data["series"], {"cpu": [], "memory": []})
        self.assertTrue(
            any("暂无周期采样" in warning for warning in data["warnings"])
        )

    def test_range_watermark_builds_daily_max_and_avg(self):
        day_28 = date(2026, 11, 28)
        day_29 = date(2026, 11, 29)
        day_30 = date(2026, 11, 30)
        WatermarkSnapshot.objects.create(
            cluster=self.cluster,
            date=day_28,
            payload={
                "summary": {
                    "all": {
                        "cpu": {"peak": 77.0, "avg": 66.0},
                        "memory": {"peak": 67.0, "avg": 56.0},
                    }
                }
            },
        )
        for day, cpu, memory in (
            (day_29, 60.0, 50.0),
            (day_29, 90.0, 70.0),
            (day_30, 50.0, 40.0),
            (day_30, 60.0, 55.0),
        ):
            WatermarkSample.objects.create(
                cluster=self.cluster,
                sampled_at=local_dt(day, 10, 0)
                + timedelta(minutes=len(WatermarkSample.objects.all())),
                cpu_pct=cpu,
                memory_pct=memory,
                metric_style="new",
            )

        data = get_cluster_watermark(
            self.cluster,
            start_date_raw="2026-11-28",
            end_date_raw="2026-11-30",
        )
        self.assertEqual(data["mode"], "range")
        self.assertEqual(len(data["days"]), 3)
        self.assertEqual(data["days"][0]["data_source"], "daily-snapshot")
        self.assertEqual(data["days"][0]["cpu_max"], 77.0)
        self.assertEqual(data["days"][1]["cpu_max"], 90.0)
        self.assertEqual(data["days"][1]["cpu_avg"], 75.0)
        self.assertEqual(data["days"][2]["memory_max"], 55.0)
        self.assertEqual(
            [point[1] for point in data["series_max"]["cpu"]],
            [77.0, 90.0, 60.0],
        )
        self.assertEqual(
            [point[1] for point in data["series_avg"]["cpu"]],
            [66.0, 75.0, 55.0],
        )
        self.assertEqual(data["summary"]["daily_max"]["cpu"]["peak"], 90.0)
        self.assertEqual(data["summary"]["daily_avg"]["cpu"]["avg"], 65.33)
        self.assertTrue(
            any("旧版每日快照" in warning for warning in data["warnings"])
        )

    def test_range_rejects_reversed_future_and_too_large_ranges(self):
        with self.assertRaises(AppError):
            get_cluster_watermark(
                self.cluster,
                start_date_raw="2026-11-30",
                end_date_raw="2026-11-29",
            )
        future = (timezone.localdate() + timedelta(days=1)).isoformat()
        with self.assertRaises(AppError):
            get_cluster_watermark(
                self.cluster,
                start_date_raw=future,
                end_date_raw=future,
            )
        with self.assertRaises(AppError):
            get_cluster_watermark(
                self.cluster,
                start_date_raw="2026-01-01",
                end_date_raw="2026-06-01",
            )

    def _payload(self, date_value="2026-11-30"):
        return {
            "date": date_value,
            "range": {"start": 1, "end": 2, "duration_seconds": 1, "step_seconds": 300},
            "series": {
                "all": {"cpu": [[1, 50.0]], "memory": [[1, 40.0]]},
            },
            "summary": {
                "all": {"cpu": {"peak": 50.0}, "memory": {"peak": 40.0}},
            },
            "metric_style": "new",
            "warnings": [],
            "generated_at": 1,
        }

    @patch("pods.watermark._build_watermark_payload")
    def test_ensure_snapshots_creates_missing_days(self, build):
        build.return_value = self._payload("2026-11-28")
        created = ensure_watermark_snapshots(load_config(), backfill_days=1)
        self.assertEqual(created[self.cluster.id], 1)
        self.assertTrue(
            WatermarkSnapshot.objects.filter(cluster=self.cluster).exists()
        )

    @patch("pods.watermark._query_watermark_series")
    def test_daily_payload_contains_only_all_pod_scope(self, query):
        query.return_value = (
            [[1_700_000_000, 72.5]],
            [[1_700_000_000, 55.0]],
            "new",
        )
        _, start, end, now_ts = watermark_date_range("2026-11-30")
        payload = _build_watermark_payload(
            self.cluster,
            "2026-11-30",
            start,
            end,
            now_ts,
        )
        self.assertIn("all", payload["series"])
        self.assertNotIn("running", payload["series"])
        self.assertNotIn("running", payload["summary"])
        self.assertEqual(payload["summary"]["all"]["cpu"]["peak"], 72.5)

    @patch("pods.watermark._query_watermark_series")
    def test_empty_daily_payload_raises(self, query):
        query.return_value = ([], [], "new")
        _, start, end, now_ts = watermark_date_range("2026-11-30")
        with self.assertRaises(UpstreamDataError):
            _build_watermark_payload(
                self.cluster,
                "2026-11-30",
                start,
                end,
                now_ts,
            )

    def test_watermark_queries_cover_pending_and_running(self):
        expression = _primary_requests_expr("cpu", ALL_PHASE_SELECTOR)
        self.assertIn('phase=~"Pending|Running"', expression)
        self.assertIn("kube_node_status_allocatable", expression)

    def test_recording_rules_are_preferred(self):
        from .watermark import _query_watermark_series

        config = replace(
            load_config(),
            watermark_recording_enabled=True,
            watermark_recording_fallback=False,
        )
        calls = []

        def fake_query(_client, expression, _start, _end, _step):
            calls.append(expression)
            return [[1_700_000_000, 50.0]]

        with patch("pods.watermark._query_range_expr", side_effect=fake_query):
            result = _query_watermark_series(object(), config, 0, 1, 300)
        self.assertEqual(
            calls,
            [
                config.watermark_recording_cpu_all,
                config.watermark_recording_memory_all,
            ],
        )
        self.assertEqual(result[2], "recording")

    def test_recording_rules_fall_back_to_raw_ksm(self):
        from .watermark import _query_watermark_series

        config = replace(
            load_config(),
            watermark_recording_enabled=True,
            watermark_recording_fallback=True,
        )
        calls = []

        def fake_query(_client, expression, _start, _end, _step):
            calls.append(expression)
            if expression.startswith("ci:"):
                return []
            return [[1_700_000_000, 60.0]]

        with patch("pods.watermark._query_range_expr", side_effect=fake_query):
            result = _query_watermark_series(object(), config, 0, 1, 300)
        self.assertTrue(any("kube_pod_container_resource_requests" in expr for expr in calls))
        self.assertEqual(result[2], "new")

    @patch("pods.watermark._query_current")
    def test_sample_due_respects_cluster_interval(self, current):
        current.return_value = (55.0, 45.0, "new")
        results = sample_due_watermark_snapshots(load_config())
        self.assertEqual(results[self.cluster.id], 1)
        self.assertEqual(WatermarkSample.objects.count(), 1)

        results = sample_due_watermark_snapshots(load_config())
        self.assertEqual(results[self.cluster.id], 0)
        self.assertEqual(WatermarkSample.objects.count(), 1)

        sample = WatermarkSample.objects.get()
        sample.sampled_at = timezone.now() - timedelta(seconds=700)
        sample.save(update_fields=["sampled_at"])
        results = sample_due_watermark_snapshots(load_config())
        self.assertEqual(results[self.cluster.id], 1)
        self.assertEqual(WatermarkSample.objects.count(), 2)

    def test_sample_interval_settings_validation(self):
        data = update_watermark_sample_settings(
            {
                "interval_seconds": 60,
                "cpu_threshold_pct": 70,
                "memory_threshold_pct": 80,
            },
            self.cluster,
        )
        self.assertEqual(data["interval_seconds"], 60)
        self.assertEqual(data["cpu_threshold_pct"], 70.0)
        self.assertEqual(data["memory_threshold_pct"], 80.0)
        self.cluster.refresh_from_db()
        self.assertEqual(self.cluster.watermark_sample_interval_seconds, 60)
        self.assertEqual(self.cluster.watermark_cpu_threshold_pct, 70.0)
        self.assertEqual(self.cluster.watermark_memory_threshold_pct, 80.0)

        data = update_watermark_sample_settings(
            {"interval_minutes": 5, "cpu_threshold_pct": None},
            self.cluster,
        )
        self.assertEqual(data["interval_seconds"], 300)
        self.assertIsNone(data["cpu_threshold_pct"])
        self.assertEqual(data["memory_threshold_pct"], 80.0)

        for payload in (
            {"interval_seconds": 30},
            {"interval_seconds": 86401},
            {"interval_seconds": 60, "cpu_threshold_pct": -1},
            {"interval_seconds": 60, "memory_threshold_pct": 1001},
            {},
        ):
            with self.assertRaises(AppError):
                update_watermark_sample_settings(payload, self.cluster)

    def test_alert_settings_are_isolated_per_cluster(self):
        other = Cluster.objects.create(name="other-cluster")
        update_alert_settings(
            {
                "enabled": False,
                "cpu_threshold_pct": 70,
                "webhook_url": "",
            },
            self.cluster,
        )
        update_alert_settings(
            {
                "enabled": False,
                "cpu_threshold_pct": 90,
                "webhook_url": "",
            },
            other,
        )
        self.assertEqual(
            get_alert_settings(self.cluster)["cpu_threshold_pct"],
            70.0,
        )
        self.assertEqual(
            get_alert_settings(other)["cpu_threshold_pct"],
            90.0,
        )

    def test_cluster_label_matcher_is_added_to_k8s_state_metrics(self):
        expression = _primary_requests_expr(
            "cpu",
            ALL_PHASE_SELECTOR,
            'cluster="prod"',
        )
        self.assertIn('cluster="prod"', expression)
        self.assertIn("kube_node_status_allocatable", expression)

    def test_webhook_ssrf_policy(self):
        ok, _ = validate_webhook_url("https://8.8.8.8/hook")
        self.assertTrue(ok)
        ok, reason = validate_webhook_url("http://127.0.0.1/hook")
        self.assertFalse(ok)
        self.assertIn("内网", reason)
        ok, reason = validate_webhook_url("http://10.0.0.1/hook")
        self.assertFalse(ok)
        ok, _ = validate_webhook_url(
            "http://10.0.0.1/hook", allowed_hosts=("10.0.0.1",)
        )
        self.assertTrue(ok)
        ok, _ = validate_webhook_url("ftp://8.8.8.8/hook")
        self.assertFalse(ok)
        ok, _ = validate_webhook_url("http://user:pass@8.8.8.8/hook")
        self.assertFalse(ok)

    def test_alert_settings_validation(self):
        updated = update_alert_settings(
            {
                "enabled": True,
                "cpu_threshold_pct": 80,
                "memory_threshold_pct": 90,
                "webhook_url": "https://8.8.8.8/hook",
                "content_type": "application/json",
                "repeat_interval_minutes": 15,
                "message_template": '{"cpu": {cpu}, "memory": {memory}}',
            },
            self.cluster,
        )
        self.assertTrue(updated["enabled"])
        self.assertEqual(updated["cpu_threshold_pct"], 80.0)

        with self.assertRaises(AppError):
            update_alert_settings(
                {
                    "enabled": True,
                    "cpu_threshold_pct": 80,
                    "webhook_url": "not-a-url",
                },
                self.cluster,
            )
        with self.assertRaises(AppError):
            update_alert_settings(
                {
                    "enabled": True,
                    "cpu_threshold_pct": 80,
                    "webhook_url": "http://127.0.0.1/hook",
                },
                self.cluster,
            )
        with self.assertRaises(AppError):
            update_alert_settings(
                {
                    "enabled": True,
                    "cpu_threshold_pct": 80,
                    "webhook_url": "https://8.8.8.8/hook",
                    "content_type": "application/json",
                    "message_template": "not json {cpu}",
                },
                self.cluster,
            )

    @patch("pods.watermark.requests.post")
    @patch("pods.watermark._query_current")
    def test_alert_crossing_and_dedup(self, current, post):
        post.return_value = Mock(status_code=200)
        update_alert_settings(
            {
                "enabled": True,
                "cpu_threshold_pct": 80,
                "memory_threshold_pct": 90,
                "webhook_url": "https://8.8.8.8/hook",
                "content_type": "application/json",
                "repeat_interval_minutes": 30,
                "message_template": '{"cpu": {cpu}, "memory": {memory}, "triggered": "{triggered}"}',
            },
            self.cluster,
        )
        current.return_value = (85.0, 50.0, "new")
        result = check_cluster_alert(self.cluster, load_config())
        self.assertTrue(result["sent"])
        self.assertEqual(result["triggered"], ["cpu"])
        post.assert_called_once()
        setting = AlertSetting.get_for_cluster(self.cluster)
        self.assertEqual(setting.last_state, "alarm")
        self.assertIsNotNone(setting.last_alert_at)

        result = check_cluster_alert(self.cluster, load_config())
        self.assertFalse(result["sent"])
        self.assertEqual(post.call_count, 1)

        current.return_value = (20.0, 20.0, "new")
        result = check_cluster_alert(self.cluster, load_config())
        self.assertEqual(result["state"], "normal")
        self.assertEqual(
            AlertSetting.get_for_cluster(self.cluster).last_state,
            "normal",
        )

    @patch("pods.views.get_cluster_watermark")
    def test_cluster_api(self, get_data):
        get_data.return_value = {
            "mode": "day",
            "date": "2026-11-30",
            "series": {"cpu": [], "memory": []},
        }
        response = self.client.get(
            "/api/cluster_watermark?start_date=2026-11-30&end_date=2026-11-30"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        _args, kwargs = get_data.call_args
        self.assertEqual(kwargs["start_date_raw"], "2026-11-30")
        self.assertEqual(kwargs["end_date_raw"], "2026-11-30")

    def test_alert_settings_api(self):
        response = self.client.get("/api/alert_settings")
        self.assertEqual(response.status_code, 200)
        self.assertIn("message_template", response.json()["data"])

        payload = {
            "enabled": True,
            "cpu_threshold_pct": 85,
            "memory_threshold_pct": 85,
            "webhook_url": "https://8.8.8.8/hook",
            "content_type": "application/json",
            "repeat_interval_minutes": 30,
            "message_template": '{"cpu": {cpu}, "memory": {memory}}',
        }
        response = self.client.post(
            "/api/alert_settings",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["data"]["enabled"])
        self.assertEqual(
            get_alert_settings(self.cluster)["cpu_threshold_pct"],
            85.0,
        )

    def test_watermark_sample_settings_api(self):
        response = self.client.get("/api/watermark_sample_settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["interval_seconds"], 600)

        response = self.client.post(
            "/api/watermark_sample_settings",
            data=json.dumps({"interval_seconds": 30}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            "/api/watermark_sample_settings",
            data=json.dumps(
                {
                    "interval_seconds": 300,
                    "cpu_threshold_pct": 75,
                    "memory_threshold_pct": 85,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.cluster.refresh_from_db()
        settings = get_watermark_sample_settings(self.cluster)
        self.assertEqual(settings["interval_seconds"], 300)
        self.assertEqual(settings["cpu_threshold_pct"], 75.0)
        self.assertEqual(settings["memory_threshold_pct"], 85.0)
