from __future__ import annotations

import os
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from .capacity import _pod_count_expr, get_capacity_recommendation
from .config import load_config
from .models import Cluster, PodRecord
from .pipeline_report import get_pipeline_detail, get_pipeline_report
from .recommendations import recommend_pod

CONFIG = """
PROMETHEUS_URL: "http://prometheus.example:9090"
CACHE_TTL_SECONDS: 30
DEFAULT_RETENTION_DAYS: 30
MAX_RANGE_HOURS: 24
QUERY:
  CPU_RATE_WINDOW: "2m"
  DETAIL_MAX_POINTS: 1200
  DETAIL_STEP_MIN_SECONDS: 15
  DETAIL_STEP_MAX_SECONDS: 300
K8S_WATCH:
  IN_CLUSTER: false
  NAMESPACES:
    - "ci-build"
  LABEL_SELECTOR: "env=ci-build"
  PIPELINE_LABEL: "pipeline"
  SAMPLE_INTERVAL_SECONDS: 60
  COLLECTION_DELAY_SECONDS: 30
  COLLECTION_END_PAD_SECONDS: 120
  COLLECTION_RETRY_SECONDS: 60
  COLLECTION_MAX_ATTEMPTS: 20
  COLLECTION_BATCH_SIZE: 10
  METRICS_STEP_SECONDS: 30
  METRICS_MAX_POINTS: 1200
  CLEANUP_INTERVAL_SECONDS: 3600
CAPACITY:
  HISTORY_DAYS: 7
  TARGET_HEADROOM_PCT: 25
  NODE_CPU_CORES: 4
  NODE_MEMORY_GIB: 8
  NODE_MAX_PODS: 30
  AZ_COUNT: 3
  ALLOCATABLE_RATIO: 0.9
METRICS:
  CPU_USAGE: container_cpu_usage_seconds_total
  MEMORY_USAGE: container_memory_working_set_bytes
"""


class OptimizationTestBase(TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        config_path = Path(self.tempdir.name) / "config.yaml"
        config_path.write_text(CONFIG, encoding="utf-8")
        patcher = patch.dict(
            os.environ, {"CI_DASHBOARD_CONFIG": str(config_path)}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = timezone.now()
        self.cluster = Cluster.objects.create(name="cluster-a")
        Cluster.objects.update(is_default=False)
        self.cluster.is_default = True
        self.cluster.save(update_fields=["is_default"])

    def record(
        self,
        *,
        uid: str,
        pipeline: str,
        cpu_request: float,
        cpu_limit: float,
        memory_request: int,
        memory_limit: int,
        cpu_p95: float | None,
        cpu_p99: float | None,
        cpu_peak: float | None,
        memory_p95: int | None,
        memory_p99: int | None,
        memory_peak: int | None,
        sample_count: int = 30,
        status: str = PodRecord.STATUS_FINISHED,
        collection_status: str = PodRecord.COLLECTION_COLLECTED,
        build_id: str | None = None,
        termination_reason: str = "",
        exit_code: int | None = None,
        restart_count: int | None = None,
        oom_killed: bool | None = None,
        evicted: bool | None = None,
        pending_seconds: float | None = None,
        last_termination_reason: str = "",
    ) -> PodRecord:
        finished = self.now - timedelta(minutes=5)
        created = self.now - timedelta(minutes=25)
        return PodRecord.objects.create(
            cluster=self.cluster,
            uid=uid,
            namespace="ci-build",
            name=f"pod-{uid}",
            pipeline=pipeline,
            build_id=build_id or f"build-{uid}",
            created_at=created,
            started_at=created,
            finished_at=finished if status == PodRecord.STATUS_FINISHED else None,
            last_seen_at=finished,
            status=status,
            phase="Succeeded" if status == PodRecord.STATUS_FINISHED else "Running",
            cpu_request_cores=cpu_request,
            cpu_limit_cores=cpu_limit,
            memory_request_bytes=memory_request,
            memory_limit_bytes=memory_limit,
            cpu_p95_cores=cpu_p95,
            cpu_p99_cores=cpu_p99,
            cpu_peak_cores=cpu_peak,
            memory_p95_bytes=memory_p95,
            memory_p99_bytes=memory_p99,
            memory_peak_bytes=memory_peak,
            cpu_sample_count=sample_count,
            memory_sample_count=sample_count,
            collection_status=collection_status,
            collected_at=self.now if collection_status == PodRecord.COLLECTION_COLLECTED else None,
            termination_reason=termination_reason,
            exit_code=exit_code,
            restart_count=restart_count,
            oom_killed=oom_killed,
            evicted=evicted,
            pending_seconds=pending_seconds,
            last_termination_reason=last_termination_reason,
        )


class RecommendationTests(OptimizationTestBase):
    def test_recommends_lower_requests_and_higher_limits(self):
        pod = self.record(
            uid="over",
            pipeline="pipe-a",
            cpu_request=2.0,
            cpu_limit=4.0,
            memory_request=4 * 1024**3,
            memory_limit=8 * 1024**3,
            cpu_p95=0.5,
            cpu_p99=0.8,
            cpu_peak=0.9,
            memory_p95=1024**3,
            memory_p99=int(1.5 * 1024**3),
            memory_peak=int(1.6 * 1024**3),
            sample_count=30,
        )
        data = recommend_pod(pod)
        self.assertTrue(data["available"])
        self.assertEqual(data["confidence"], "high")
        self.assertAlmostEqual(data["cpu"]["recommended_request"], 0.6)
        self.assertAlmostEqual(data["cpu"]["recommended_limit"], 1.2)
        self.assertGreater(data["cpu"]["releasable_request"], 1.0)
        risk_codes = {risk["code"] for risk in data["cpu"]["risks"]}
        self.assertIn("request_above_p95", risk_codes)
        self.assertNotIn("limit_below_peak", risk_codes)
        self.assertGreater(data["memory"]["releasable_request"], 0)
        self.assertAlmostEqual(
            data["memory"]["recommended_request"], 1280 * 1024**2
        )
        self.assertEqual(data["memory"]["recommended_limit"], 2 * 1024**3)

    def test_flags_underprovisioned_pod(self):
        pod = self.record(
            uid="under",
            pipeline="pipe-b",
            cpu_request=0.1,
            cpu_limit=0.2,
            memory_request=128 * 1024**2,
            memory_limit=256 * 1024**2,
            cpu_p95=0.5,
            cpu_p99=0.7,
            cpu_peak=0.8,
            memory_p95=512 * 1024**2,
            memory_p99=700 * 1024**2,
            memory_peak=768 * 1024**2,
            sample_count=30,
        )
        data = recommend_pod(pod)
        risk_codes = {risk["code"] for risk in data["risks"]}
        self.assertIn("request_below_p95", risk_codes)
        self.assertIn("limit_below_peak", risk_codes)
        self.assertGreater(data["cpu"]["recommended_request"], 0.5)
        self.assertGreater(data["cpu"]["recommended_limit"], 0.8)
        self.assertIsNotNone(data["memory"]["recommended_limit"])

    def test_missing_data_has_no_recommendation(self):
        pod = self.record(
            uid="empty",
            pipeline="pipe-empty",
            cpu_request=1.0,
            cpu_limit=1.0,
            memory_request=1024**3,
            memory_limit=1024**3,
            cpu_p95=None,
            cpu_p99=None,
            cpu_peak=None,
            memory_p95=None,
            memory_p99=None,
            memory_peak=None,
            sample_count=0,
            collection_status=PodRecord.COLLECTION_PENDING,
        )
        data = recommend_pod(pod)
        self.assertFalse(data["available"])
        self.assertEqual(data["confidence"], "none")
        self.assertIn("缺少", data["reason"])

    def test_lifecycle_risks_detect_oom_eviction_restarts_and_pending(self):
        pod = self.record(
            uid="lifecycle-risk",
            pipeline="pipe-life",
            cpu_request=1.0,
            cpu_limit=2.0,
            memory_request=1024**3,
            memory_limit=2 * 1024**3,
            cpu_p95=0.5,
            cpu_p99=0.8,
            cpu_peak=0.9,
            memory_p95=1024**3,
            memory_p99=int(1.5 * 1024**3),
            memory_peak=int(1.6 * 1024**3),
            sample_count=30,
            termination_reason="OOMKilled",
            exit_code=137,
            restart_count=4,
            oom_killed=True,
            evicted=True,
            pending_seconds=600,
        )
        data = recommend_pod(pod)
        by_code = {risk["code"]: risk for risk in data["risks"]}
        for code in (
            "oom_killed",
            "evicted",
            "high_restart_count",
            "long_pending",
        ):
            self.assertIn(code, by_code)
        self.assertEqual(by_code["oom_killed"]["level"], "danger")
        self.assertEqual(by_code["evicted"]["level"], "danger")
        self.assertEqual(by_code["high_restart_count"]["level"], "warn")
        self.assertEqual(by_code["long_pending"]["level"], "warn")

    def test_unknown_lifecycle_does_not_fabricate_risks(self):
        pod = self.record(
            uid="lifecycle-unknown",
            pipeline="pipe-old",
            cpu_request=1.0,
            cpu_limit=2.0,
            memory_request=1024**3,
            memory_limit=2 * 1024**3,
            cpu_p95=0.5,
            cpu_p99=0.8,
            cpu_peak=0.9,
            memory_p95=1024**3,
            memory_p99=int(1.5 * 1024**3),
            memory_peak=int(1.6 * 1024**3),
            sample_count=30,
        )
        data = recommend_pod(pod)
        codes = {risk["code"] for risk in data["risks"]}
        for code in (
            "oom_killed",
            "evicted",
            "high_restart_count",
            "long_pending",
        ):
            self.assertNotIn(code, codes)

    def test_zero_restart_and_short_pending_are_not_risks(self):
        pod = self.record(
            uid="lifecycle-healthy",
            pipeline="pipe-healthy",
            cpu_request=1.0,
            cpu_limit=2.0,
            memory_request=1024**3,
            memory_limit=2 * 1024**3,
            cpu_p95=0.5,
            cpu_p99=0.8,
            cpu_peak=0.9,
            memory_p95=1024**3,
            memory_p99=int(1.5 * 1024**3),
            memory_peak=int(1.6 * 1024**3),
            sample_count=30,
            termination_reason="Completed",
            exit_code=0,
            restart_count=0,
            oom_killed=False,
            evicted=False,
            pending_seconds=60,
        )
        data = recommend_pod(pod)
        codes = {risk["code"] for risk in data["risks"]}
        for code in (
            "oom_killed",
            "evicted",
            "high_restart_count",
            "long_pending",
        ):
            self.assertNotIn(code, codes)


class PipelineReportTests(OptimizationTestBase):
    def setUp(self):
        super().setUp()
        self.record(
            uid="a1",
            pipeline="pipe-a",
            cpu_request=2.0,
            cpu_limit=4.0,
            memory_request=4 * 1024**3,
            memory_limit=8 * 1024**3,
            cpu_p95=0.5,
            cpu_p99=0.8,
            cpu_peak=0.9,
            memory_p95=1024**3,
            memory_p99=int(1.5 * 1024**3),
            memory_peak=int(1.6 * 1024**3),
            build_id="build-1",
        )
        self.record(
            uid="a2",
            pipeline="pipe-a",
            cpu_request=2.0,
            cpu_limit=4.0,
            memory_request=4 * 1024**3,
            memory_limit=8 * 1024**3,
            cpu_p95=0.6,
            cpu_p99=0.9,
            cpu_peak=1.0,
            memory_p95=int(1.2 * 1024**3),
            memory_p99=int(1.6 * 1024**3),
            memory_peak=int(1.8 * 1024**3),
            build_id="build-2",
        )
        self.record(
            uid="b1",
            pipeline="pipe-b",
            cpu_request=0.1,
            cpu_limit=0.2,
            memory_request=128 * 1024**2,
            memory_limit=256 * 1024**2,
            cpu_p95=0.5,
            cpu_p99=0.7,
            cpu_peak=0.8,
            memory_p95=512 * 1024**2,
            memory_p99=700 * 1024**2,
            memory_peak=768 * 1024**2,
        )

    def _range(self):
        return (
            (self.now - timedelta(hours=1)).timestamp(),
            (self.now + timedelta(minutes=1)).timestamp(),
        )

    def test_report_aggregates_by_pipeline_and_sorts_by_waste(self):
        start, end = self._range()
        data = get_pipeline_report(start, end, [self.cluster])
        self.assertEqual(data["summary"]["pipelines"], 2)
        self.assertEqual(data["summary"]["pods"], 3)
        self.assertEqual(data["pipelines"][0]["pipeline"], "pipe-a")
        self.assertEqual(data["pipelines"][0]["pod_count"], 2)
        self.assertEqual(data["pipelines"][0]["build_count"], 2)
        self.assertGreater(data["summary"]["cpu_release_cores"], 0)
        self.assertGreater(data["summary"]["memory_release_bytes"], 0)

    def test_report_search_and_cluster_filter(self):
        start, end = self._range()
        searched = get_pipeline_report(start, end, [self.cluster], search="PIPE-B")
        self.assertEqual(len(searched["pipelines"]), 1)
        self.assertEqual(searched["pipelines"][0]["pipeline"], "pipe-b")

        other = Cluster.objects.create(name="cluster-other")
        filtered = get_pipeline_report(
            start, end, [self.cluster, other], cluster_id=other.id
        )
        self.assertEqual(filtered["pipelines"], [])

    def test_pipeline_detail_lists_pod_recommendations(self):
        start, end = self._range()
        data = get_pipeline_detail("pipe-a", start, end, [self.cluster])
        self.assertEqual(data["pipeline"], "pipe-a")
        self.assertEqual(data["summary"]["pod_count"], 2)
        self.assertEqual(len(data["pods"]), 2)
        self.assertTrue(all(pod["available"] for pod in data["pods"]))
        self.assertTrue(all(pod["cpu"]["recommended_request"] > 0 for pod in data["pods"]))

    def test_pipeline_report_counts_lifecycle_risks(self):
        start, end = self._range()
        self.record(
            uid="life",
            pipeline="pipe-life",
            cpu_request=1.0,
            cpu_limit=2.0,
            memory_request=1024**3,
            memory_limit=2 * 1024**3,
            cpu_p95=0.5,
            cpu_p99=0.8,
            cpu_peak=0.9,
            memory_p95=1024**3,
            memory_p99=int(1.5 * 1024**3),
            memory_peak=int(1.6 * 1024**3),
            sample_count=30,
            termination_reason="OOMKilled",
            exit_code=137,
            restart_count=4,
            oom_killed=True,
            evicted=True,
            pending_seconds=600,
            last_termination_reason="OOMKilled",
        )
        report = get_pipeline_report(
            start, end, [self.cluster], search="pipe-life"
        )
        row = report["pipelines"][0]
        self.assertEqual(row["pipeline"], "pipe-life")
        self.assertEqual(row["oom_killed_pods"], 1)
        self.assertEqual(row["evicted_pods"], 1)
        self.assertEqual(row["restarted_pods"], 1)
        self.assertEqual(row["long_pending_pods"], 1)
        self.assertEqual(row["risk_counts"]["oom_killed"], 1)
        self.assertEqual(row["risk_counts"]["evicted"], 1)
        self.assertEqual(row["risk_counts"]["high_restart_count"], 1)
        self.assertEqual(row["risk_counts"]["long_pending"], 1)
        self.assertEqual(report["summary"]["oom_killed_pods"], 1)
        self.assertEqual(report["summary"]["evicted_pods"], 1)
        self.assertEqual(report["summary"]["restarted_pods"], 1)
        self.assertEqual(report["summary"]["long_pending_pods"], 1)
        top_codes = {item["code"] for item in row["top_risks"]}
        self.assertTrue(top_codes & {"oom_killed", "evicted"})

        detail = get_pipeline_detail(
            "pipe-life", start, end, [self.cluster]
        )
        pod = detail["pods"][0]
        self.assertEqual(pod["termination_reason"], "OOMKilled")
        self.assertEqual(pod["exit_code"], 137)
        self.assertEqual(pod["restart_count"], 4)
        self.assertTrue(pod["oom_killed"])
        self.assertTrue(pod["evicted"])
        self.assertEqual(pod["pending_seconds"], 600)
        self.assertTrue(pod["high_restart"])
        self.assertTrue(pod["long_pending"])
        self.assertEqual(detail["summary"]["oom_killed_pods"], 1)

    def test_pages_render(self):
        user = User.objects.create_superuser("tester", "", "pw")
        self.client.force_login(user)
        start, end = self._range()
        response = self.client.get(
            "/pipelines", {"start": start, "end": end}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "流水线资源优化")
        self.assertContains(response, "pipe-a")
        self.assertContains(response, "OOM / Evicted / 重启 / 长 Pending")

        response = self.client.get(
            "/pipeline",
            {
                "pipeline": "pipe-a",
                "cluster_id": self.cluster.id,
                "start": start,
                "end": end,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "单条流水线 Pod 规格建议")
        # Records created before lifecycle fields existed must render as
        # unknown rather than as a healthy 0-restart Pod.
        self.assertContains(response, "重启未知")
        self.assertContains(response, "Pending 未知")


class CapacityTests(OptimizationTestBase):
    def test_pod_count_is_cluster_scoped(self):
        config = replace(
            load_config(),
            prometheus_extra_matcher='cluster="prod"',
        )
        expression = _pod_count_expr(config)
        self.assertIn('cluster="prod"', expression)
        self.assertIn('phase=~"Pending|Running"', expression)

    def _current(self):
        return {
            "cpu_requests": 6.0,
            "memory_requests": 12 * 1024**3,
            "cpu_allocatable": 12.0,
            "memory_allocatable": 24 * 1024**3,
            "nodes": 3,
            "pods": 20,
            "metric_style": "new",
        }

    def _rows(self):
        return [
            {
                "date": "2026-11-29",
                "cpu_peak": 80.0,
                "cpu_avg": 55.0,
                "memory_peak": 70.0,
                "memory_avg": 45.0,
                "data_source": "database",
            },
            {
                "date": "2026-11-30",
                "cpu_peak": 75.0,
                "cpu_avg": 60.0,
                "memory_peak": 68.0,
                "memory_avg": 50.0,
                "data_source": "database",
            },
            {
                "date": "2026-12-01",
                "cpu_peak": 78.0,
                "cpu_avg": 58.0,
                "memory_peak": 69.0,
                "memory_avg": 49.0,
                "data_source": "database",
            },
        ]

    @patch("pods.capacity._snapshot_rows")
    @patch("pods.capacity._current_capacity")
    def test_recommends_node_count(self, current, snapshots):
        current.return_value = self._current()
        snapshots.return_value = self._rows()
        data = get_capacity_recommendation(self.cluster, history_days=7)
        self.assertEqual(data["recommendation"]["current_nodes"], 3)
        self.assertEqual(data["recommendation"]["recommended_nodes"], 6)
        self.assertEqual(data["recommendation"]["delta"], 3)
        self.assertIn("扩容 3", data["recommendation"]["action"])
        self.assertEqual(data["observed"]["cpu_peak_pct"], 80.0)
        self.assertEqual(data["recommendation"]["confidence"], "medium")

    @patch("pods.capacity._snapshot_rows")
    @patch("pods.capacity._current_capacity")
    def test_missing_requests_falls_back_to_historical_ratios(self, current, snapshots):
        current.return_value = {
            **self._current(),
            "cpu_requests": None,
            "memory_requests": None,
            "pods": None,
        }
        snapshots.return_value = self._rows()
        data = get_capacity_recommendation(self.cluster, history_days=7)
        self.assertTrue(
            any("未查询到当前 Pod requests" in warning for warning in data["warnings"])
        )
        self.assertGreaterEqual(data["recommendation"]["recommended_nodes"], 3)

    @patch("pods.capacity._snapshot_rows")
    @patch("pods.capacity._current_capacity")
    def test_capacity_page_renders(self, current, snapshots):
        current.return_value = self._current()
        snapshots.return_value = self._rows()
        user = User.objects.create_superuser("tester", "", "pw")
        self.client.force_login(user)
        response = self.client.get("/capacity", {"cluster": self.cluster.id})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "大模型容量分析")
        self.assertContains(response, "尚未生成")
        self.assertNotContains(response, "每日水位快照")
