from __future__ import annotations

import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from .metrics import usage_percent
from .models import Cluster, PodRecord, ResourceCategory
from .services import get_category_detail, get_pod_detail, get_pod_summary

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
METRICS:
  CPU_USAGE: container_cpu_usage_seconds_total
  MEMORY_USAGE: container_memory_working_set_bytes
"""


class ServiceReadTests(TestCase):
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

        cache.clear()
        self.now = timezone.now()
        self.created = self.now - timedelta(minutes=30)
        self.cluster = Cluster.objects.create(name="test-cluster")

        self.finished_a = self._record(
            uid="uid-a",
            name="build-a",
            pipeline="pipe-a",
            status=PodRecord.STATUS_FINISHED,
            cpu_limit=1.0,
            mem_limit=1024**3,
            cpu_peak=0.97,
            mem_peak=0.4 * 1024**3,
            finished_at=self.now - timedelta(minutes=10),
            collection_status=PodRecord.COLLECTION_COLLECTED,
        )
        self.finished_b = self._record(
            uid="uid-b",
            name="build-b",
            pipeline="pipe-b",
            status=PodRecord.STATUS_FINISHED,
            cpu_limit=2.0,
            mem_limit=2 * 1024**3,
            cpu_peak=0.3,
            mem_peak=0.4 * 1024**3,
            finished_at=self.now - timedelta(minutes=5),
            collection_status=PodRecord.COLLECTION_COLLECTED,
        )
        self.running_c = self._record(
            uid="uid-c",
            name="build-c",
            pipeline="pipe-c",
            status=PodRecord.STATUS_RUNNING,
            cpu_limit=2.0,
            mem_limit=2 * 1024**3,
            cpu_peak=1.5,
            mem_peak=1.0 * 1024**3,
            finished_at=None,
            collection_status=PodRecord.COLLECTION_RUNNING,
        )

    def _record(
        self,
        *,
        uid,
        name,
        pipeline,
        status,
        cpu_limit,
        mem_limit,
        cpu_peak,
        mem_peak,
        finished_at,
        collection_status,
    ):
        cpu_pct = usage_percent(cpu_peak, cpu_limit)
        mem_pct = usage_percent(mem_peak, mem_limit)
        return PodRecord.objects.create(
            cluster=self.cluster,
            uid=uid,
            namespace="ci-build",
            name=name,
            pipeline=pipeline,
            build_id=f"build-{name}",
            created_at=self.created,
            started_at=self.created,
            finished_at=finished_at,
            last_seen_at=finished_at or self.now,
            phase="Succeeded" if finished_at else "Running",
            status=status,
            cpu_request_cores=cpu_limit * 0.5,
            memory_request_bytes=int(mem_limit * 0.6),
            cpu_limit_cores=cpu_limit,
            memory_limit_bytes=mem_limit,
            cpu_peak_cores=cpu_peak,
            memory_peak_bytes=int(mem_peak),
            cpu_peak_pct=round(cpu_pct, 2) if cpu_pct is not None else None,
            memory_peak_pct=round(mem_pct, 2) if mem_pct is not None else None,
            last_sampled_at=self.now,
            category="unused",
            collection_status=collection_status,
            collected_at=self.now if collection_status == PodRecord.COLLECTION_COLLECTED else None,
        )

    def test_summary_reads_db_and_classifies(self):
        data = get_pod_summary(
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster],
        )
        self.assertEqual(
            data["counts"],
            {"total": 3, "A": 1, "B": 1, "C": 1, "__uncategorized__": 0},
        )
        groups = {item["key"]: item for item in data["categories"]}
        self.assertEqual(groups["A"]["pods"][0]["pod_name"], "build-a")
        self.assertEqual(groups["B"]["pods"][0]["pod_name"], "build-b")
        self.assertEqual(groups["C"]["pods"][0]["pod_name"], "build-c")
        self.assertEqual(groups["A"]["pods"][0]["uid"], "uid-a")
        self.assertEqual(groups["A"]["pods"][0]["status"], "finished")
        self.assertEqual(groups["A"]["pods"][0]["build_id"], "build-build-a")
        self.assertEqual(groups["A"]["pods"][0]["cpu_request_cores"], 0.5)
        self.assertEqual(groups["C"]["pods"][0]["status"], "running")
        self.assertEqual(groups["A"]["rule_text"], "CPU ≥ 95% 或 Memory ≥ 95%")

    def test_custom_category_is_applied_at_read_time(self):
        ResourceCategory.objects.create(
            key="custom-hot",
            name="自定义高 CPU",
            cpu_threshold_pct=90.0,
            memory_threshold_pct=None,
            operator=ResourceCategory.OPERATOR_GTE,
            logic=ResourceCategory.LOGIC_ANY,
            priority=1,
            color="#22c55e",
        )
        data = get_pod_summary(
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster],
        )
        groups = {item["key"]: item for item in data["categories"]}
        self.assertEqual(groups["custom-hot"]["count"], 1)
        self.assertEqual(groups["custom-hot"]["pods"][0]["pod_name"], "build-a")
        self.assertEqual(groups["A"]["count"], 0)

    def test_summary_filters_by_accessible_cluster(self):
        other = Cluster.objects.create(name="other-cluster")
        PodRecord.objects.create(
            cluster=other,
            uid="uid-other",
            namespace="ci-build",
            name="build-other",
            created_at=self.created,
            last_seen_at=self.now,
            status=PodRecord.STATUS_RUNNING,
            collection_status=PodRecord.COLLECTION_RUNNING,
        )
        all_data = get_pod_summary(
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster, other],
        )
        # Without cluster_id, the first/default accessible cluster is used.
        self.assertEqual(all_data["counts"]["total"], 3)
        self.assertEqual(all_data["selected_cluster_id"], self.cluster.id)
        self.assertEqual(
            {item["cluster_name"] for cat in all_data["categories"] for item in cat["pods"]},
            {self.cluster.name},
        )
        filtered = get_pod_summary(
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster, other],
            cluster_id=other.id,
        )
        self.assertEqual(filtered["counts"]["total"], 1)

    def test_summary_prefers_default_cluster_flag(self):
        other = Cluster.objects.create(name="other-cluster", is_default=True)
        data = get_pod_summary(
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster, other],
        )
        self.assertEqual(data["selected_cluster_id"], other.id)
        self.assertEqual(data["counts"]["total"], 0)
        default_flags = {
            item["name"]: item["is_default"] for item in data["clusters"]
        }
        self.assertTrue(default_flags[other.name])
        self.assertFalse(default_flags[self.cluster.name])

    def test_category_detail_and_fuzzy_pipeline_search(self):
        data = get_category_detail(
            "A",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster],
        )
        self.assertEqual(data["category"]["key"], "A")
        self.assertEqual(data["stats"]["total"], 1)
        self.assertEqual(data["pods"][0]["pipeline"], "pipe-a")
        self.assertEqual(data["pods"][0]["build_id"], "build-build-a")

        matched = get_category_detail(
            "A",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster],
            search="PIPE-A",
        )
        self.assertEqual(len(matched["pods"]), 1)

        by_build = get_category_detail(
            "A",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster],
            search="build-build",
        )
        self.assertEqual(len(by_build["pods"]), 1)

        empty = get_category_detail(
            "A",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            clusters=[self.cluster],
            search="does-not-exist",
        )
        self.assertEqual(empty["pods"], [])
        self.assertEqual(empty["stats"]["total"], 0)

    @patch("pods.services.PrometheusClient.query_range", autospec=True)
    def test_finished_detail_queries_prometheus_and_caches(self, query_range):
        start = self.created.timestamp()
        end = self.finished_a.finished_at.timestamp()
        cpu_points = [[start, 0.2], [start + 60, 0.97], [end, 0.5]]
        memory_points = [
            [start, 0.2 * 1024**3],
            [end, 0.4 * 1024**3],
        ]

        def fake_query(_client, expression, _start, _end, _step):
            points = (
                cpu_points
                if "container_cpu_usage_seconds_total" in expression
                else memory_points
            )
            return [
                {
                    "metric": {},
                    "values": [[str(point[0]), str(point[1])] for point in points],
                }
            ]

        query_range.side_effect = fake_query
        data = get_pod_detail(
            "build-a",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            "ci-build",
            "uid-a",
            clusters=[self.cluster],
        )
        self.assertEqual(data["pod"]["source"], "prometheus-history")
        self.assertEqual(len(data["cpu"]["usage"]), 3)
        self.assertEqual(data["cpu"]["peak_pct"], 97.0)
        self.assertEqual(data["memory"]["peak_pct"], 40.0)
        self.assertEqual(data["cpu"]["request"], 0.5)
        self.assertEqual(data["memory"]["request"], int(1024**3 * 0.6))
        self.assertEqual(data["pod"]["build_id"], "build-build-a")

        # The second identical view uses the detail cache, not Prometheus.
        get_pod_detail(
            "build-a",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            "ci-build",
            "uid-a",
            clusters=[self.cluster],
        )
        self.assertEqual(query_range.call_count, 2)

    @patch("pods.services.PrometheusClient.query_range", autospec=True)
    def test_finished_detail_without_prometheus_history_warns(self, query_range):
        query_range.return_value = []
        data = get_pod_detail(
            "build-b",
            (self.now - timedelta(hours=1)).timestamp(),
            self.now.timestamp(),
            "ci-build",
            "uid-b",
            clusters=[self.cluster],
        )
        self.assertEqual(data["pod"]["source"], "prometheus-history")
        self.assertEqual(data["cpu"]["usage"], [])
        self.assertTrue(
            any("保留期" in warning for warning in data["warnings"])
        )
        # Peaks persisted by the Agent remain visible without Prometheus.
        self.assertEqual(data["cpu"]["peak_pct"], 15.0)
        self.assertEqual(data["memory"]["peak_pct"], 20.0)

    @patch("pods.services._query_detail_series")
    def test_detail_exposes_lifecycle_fields_and_unknown(self, query_detail):
        query_detail.return_value = ([], [], 30, None)
        start = self.created.timestamp()
        end = self.now.timestamp()
        data = get_pod_detail(
            "build-a",
            start,
            end,
            "ci-build",
            "uid-a",
            clusters=[self.cluster],
        )
        pod = data["pod"]
        self.assertEqual(pod["termination_reason"], "")
        self.assertIsNone(pod["restart_count"])
        self.assertIsNone(pod["oom_killed"])
        self.assertIsNone(pod["evicted"])
        self.assertIsNone(pod["pending_seconds"])

        self.finished_a.scheduled_at = self.created + timedelta(seconds=42)
        self.finished_a.pending_seconds = 42.0
        self.finished_a.termination_reason = "OOMKilled"
        self.finished_a.termination_message = "memory limit exceeded"
        self.finished_a.exit_code = 137
        self.finished_a.restart_count = 3
        self.finished_a.oom_killed = True
        self.finished_a.evicted = False
        self.finished_a.last_termination_reason = "OOMKilled"
        self.finished_a.save()

        data = get_pod_detail(
            "build-a",
            start,
            end,
            "ci-build",
            "uid-a",
            clusters=[self.cluster],
        )
        pod = data["pod"]
        self.assertEqual(pod["termination_reason"], "OOMKilled")
        self.assertEqual(pod["exit_code"], 137)
        self.assertEqual(pod["restart_count"], 3)
        self.assertTrue(pod["oom_killed"])
        self.assertFalse(pod["evicted"])
        self.assertAlmostEqual(pod["pending_seconds"], 42.0)
        self.assertEqual(pod["last_termination_reason"], "OOMKilled")
        self.assertIsNotNone(pod["scheduled_at"])

    @patch("pods.services._query_detail_series")
    def test_running_detail_uses_live_query(self, query_detail):
        start = self.created.timestamp()
        end = self.now.timestamp()
        query_detail.return_value = (
            [[start, 0.5], [start + 60, 1.2]],
            [[start, 0.3 * 1024**3], [start + 60, 0.6 * 1024**3]],
            30,
            None,
        )
        data = get_pod_detail(
            "build-c",
            start,
            end,
            "ci-build",
            "uid-c",
            clusters=[self.cluster],
        )
        self.assertEqual(data["pod"]["source"], "prometheus-live")
        self.assertEqual(data["live_refresh_seconds"], 30)
        self.assertEqual(len(data["cpu"]["usage"]), 2)
        query_detail.assert_called_once()
