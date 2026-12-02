from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase

from .classification import category_matches, classify_pod, rule_text
from .config import load_config
from .exceptions import AppError
from .metrics import (
    aggregate_cpu_usage_expr,
    collection_step_for,
    cpu_usage_expr,
    detail_step_for,
    memory_usage_expr,
    usage_percent,
)
from .models import Cluster, DashboardSetting, PodRecord, ResourceCategory
from .services import parse_time_range

MINIMAL_CONFIG = """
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
  RESYNC_SECONDS: 120
  RECONNECT_SECONDS: 5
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


class TempConfigMixin:
    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.config_path = Path(self.tempdir.name) / "config.yaml"
        self.config_path.write_text(MINIMAL_CONFIG, encoding="utf-8")
        patcher = patch.dict(
            os.environ, {"CI_DASHBOARD_CONFIG": str(self.config_path)}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class AuthMixin:
    def setUp(self):
        super().setUp()
        self.cluster, _ = Cluster.objects.get_or_create(
            name="default",
            defaults={"auth_mode": "in_cluster"},
        )
        self.user = User.objects.create_superuser("tester", "", "pw")
        self.client.force_login(self.user)


class ClassificationTests(SimpleTestCase):
    @staticmethod
    def _categories():
        return [
            ResourceCategory(
                key="A",
                name="资源紧张",
                cpu_threshold_pct=95.0,
                memory_threshold_pct=95.0,
                operator=ResourceCategory.OPERATOR_GTE,
                logic=ResourceCategory.LOGIC_ANY,
                priority=10,
            ),
            ResourceCategory(
                key="B",
                name="资源浪费",
                cpu_threshold_pct=60.0,
                memory_threshold_pct=60.0,
                operator=ResourceCategory.OPERATOR_LT,
                logic=ResourceCategory.LOGIC_ALL,
                priority=20,
            ),
            ResourceCategory(
                key="C",
                name="普通",
                priority=999,
                is_fallback=True,
            ),
        ]

    def test_default_style_rules(self):
        categories = self._categories()
        self.assertEqual(classify_pod(95.0, 10.0, categories).key, "A")
        self.assertEqual(classify_pod(10.0, 95.0, categories).key, "A")
        self.assertEqual(classify_pod(59.99, 59.99, categories).key, "B")
        self.assertEqual(classify_pod(0.0, 0.0, categories).key, "B")
        self.assertEqual(classify_pod(60.0, 59.99, categories).key, "C")
        self.assertEqual(classify_pod(94.99, 20.0, categories).key, "C")

    def test_missing_ratio_behavior(self):
        categories = self._categories()
        self.assertEqual(classify_pod(96.0, None, categories).key, "A")
        self.assertEqual(classify_pod(None, 10.0, categories).key, "C")
        self.assertEqual(classify_pod(None, None, categories).key, "C")

    def test_priority_first_match_wins(self):
        custom = ResourceCategory(
            key="custom",
            name="高 CPU",
            cpu_threshold_pct=80.0,
            operator=ResourceCategory.OPERATOR_GTE,
            logic=ResourceCategory.LOGIC_ANY,
            priority=1,
        )
        categories = [custom] + self._categories()
        self.assertEqual(classify_pod(90.0, 10.0, categories).key, "custom")

    def test_category_match_and_rule_text(self):
        custom = ResourceCategory(
            key="custom",
            name="CPU only",
            cpu_threshold_pct=80.0,
            operator=ResourceCategory.OPERATOR_GTE,
            logic=ResourceCategory.LOGIC_ANY,
            priority=1,
        )
        self.assertTrue(category_matches(custom, 81.0, None))
        self.assertFalse(category_matches(custom, 79.0, 100.0))
        self.assertEqual(rule_text(custom), "CPU ≥ 80%")

    def test_usage_percent_handles_missing_or_zero_limit(self):
        self.assertIsNone(usage_percent(1.0, None))
        self.assertIsNone(usage_percent(1.0, 0))
        self.assertAlmostEqual(usage_percent(0.5, 1.0), 50.0)


class CategoryApiTests(AuthMixin, TestCase):
    def test_default_categories_are_listed(self):
        response = self.client.get("/api/categories")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]["categories"]
        self.assertEqual([item["key"] for item in data], ["A", "B", "C"])

    def test_create_update_delete_category(self):
        create = self.client.post(
            "/api/categories",
            data=json.dumps(
                {
                    "name": "自定义高 CPU",
                    "cpu_threshold_pct": 80,
                    "memory_threshold_pct": None,
                    "operator": "gte",
                    "logic": "any",
                    "priority": 5,
                    "color": "#22c55e",
                    "is_fallback": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create.status_code, 200, create.content)
        category = create.json()["data"]["category"]
        self.assertEqual(category["name"], "自定义高 CPU")
        self.assertEqual(category["rule_text"], "CPU ≥ 80%")

        update = self.client.put(
            f"/api/categories/{category['id']}",
            data=json.dumps(
                {
                    "name": "自定义高 CPU 更新",
                    "cpu_threshold_pct": 90,
                    "priority": 6,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(update.status_code, 200, update.content)
        self.assertEqual(update.json()["data"]["category"]["name"], "自定义高 CPU 更新")

        delete = self.client.delete(f"/api/categories/{category['id']}")
        self.assertEqual(delete.status_code, 200, delete.content)
        self.assertFalse(
            ResourceCategory.objects.filter(pk=category["id"]).exists()
        )

    def test_category_requires_threshold_unless_fallback(self):
        response = self.client.post(
            "/api/categories",
            data=json.dumps({"name": "无条件普通分类"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

        fallback = self.client.post(
            "/api/categories",
            data=json.dumps(
                {
                    "name": "兜底分类",
                    "priority": 999,
                    "color": "#64748b",
                    "is_fallback": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(fallback.status_code, 400)
        self.assertEqual(
            ResourceCategory.objects.filter(is_fallback=True).count(), 1
        )

class ClusterRuntimeTests(TempConfigMixin, TestCase):
    def test_cluster_config_overrides_url_matcher_and_watch_scope(self):
        from .cluster_runtime import cluster_prometheus_config

        cluster = Cluster.objects.create(
            name="runtime-cluster",
            prometheus_url="https://prometheus.example/cluster",
            prometheus_cluster_label="cluster",
            prometheus_cluster_value="prod",
            prometheus_username="prom-user",
            namespaces=["ci-a", "ci-b"],
            label_selector="env=ci",
            pipeline_label="ci-pipeline",
        )
        cluster.set_prometheus_password("prom-pass")
        cluster.save(update_fields=["prometheus_password_encrypted"])
        config = cluster_prometheus_config(load_config(), cluster)
        self.assertEqual(config.prometheus_url, "https://prometheus.example/cluster")
        self.assertEqual(config.prometheus_extra_matcher, 'cluster="prod"')
        self.assertEqual(config.prometheus_username, "prom-user")
        self.assertEqual(config.prometheus_password, "prom-pass")
        self.assertEqual(config.k8s_namespaces, ("ci-a", "ci-b"))
        self.assertEqual(config.k8s_label_selector, "env=ci")
        self.assertEqual(config.k8s_pipeline_label, "ci-pipeline")


class CategoryPageTests(AuthMixin, TestCase):
    def setUp(self):
        super().setUp()
        from datetime import timedelta
        from django.utils import timezone

        now = timezone.now()
        self.start = int((now - timedelta(hours=1)).timestamp())
        self.end = int(now.timestamp())
        PodRecord.objects.create(
            cluster=self.cluster,
            uid="cat-page-uid",
            namespace="ci-build",
            name="cat-page-pod",
            pipeline="pipeline-alpha",
            build_id="build-123",
            created_at=now - timedelta(minutes=20),
            last_seen_at=now,
            status=PodRecord.STATUS_RUNNING,
            cpu_request_cores=0.5,
            memory_request_bytes=512 * 1024**2,
            cpu_limit_cores=1.0,
            memory_limit_bytes=1024**3,
            cpu_peak_cores=0.97,
            memory_peak_bytes=400 * 1024**2,
            collection_status=PodRecord.COLLECTION_RUNNING,
        )

    def test_category_page_renders_and_searches_pipeline(self):
        response = self.client.get(
            f"/category/A?start={self.start}&end={self.end}"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertContains(response, "cat-page-pod")
        self.assertContains(response, "pipeline-alpha")
        self.assertContains(response, "build-123")
        self.assertContains(response, "CPU request")

        response = self.client.get(
            f"/category/A?start={self.start}&end={self.end}&search=ALPHA"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cat-page-pod")

        response = self.client.get(
            f"/category/A?start={self.start}&end={self.end}&search=no-such-pipe"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "cat-page-pod")


class MetricsTests(TempConfigMixin, SimpleTestCase):
    def test_exact_usage_queries_filter_pause_container(self):
        config = load_config()
        cpu = cpu_usage_expr(config, "ci-build", "pod-1")
        memory = memory_usage_expr(config, "ci-build", "pod-1")
        self.assertIn('namespace="ci-build"', cpu)
        self.assertIn('pod="pod-1"', cpu)
        self.assertIn('container!="POD"', cpu)
        self.assertIn('container!=""', cpu)
        self.assertIn("[2m]", cpu)
        self.assertIn("container_memory_working_set_bytes", memory)

    def test_aggregate_query_uses_namespace_scope(self):
        config = load_config()
        expr = aggregate_cpu_usage_expr(config, ["ci-build", "ci-test"])
        self.assertIn("namespace=~", expr)
        self.assertIn("build", expr)
        self.assertIn("test", expr)
        self.assertIn("pod!=\"\"", expr)

    def test_steps_are_bounded(self):
        config = load_config()
        self.assertEqual(detail_step_for(config, 3600), 15)
        self.assertEqual(collection_step_for(config, 3600), 30)
        self.assertLessEqual(collection_step_for(config, 86400), 1200)

    def test_time_range_validation(self):
        config = load_config()
        tr = parse_time_range(1_700_000_000, 1_700_003_600, config)
        self.assertEqual(tr.duration, 3600)
        with self.assertRaises(AppError):
            parse_time_range(1_700_000_000, 1_700_000_000 + 25 * 3600, config)


class PageApiTests(AuthMixin, TestCase):
    def test_dashboard_page_renders_watch_dashboard(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "K8S CI Pod 资源分析")
        self.assertContains(response, "数据保留设置")
        self.assertContains(response, "资源分类规则")
        self.assertContains(response, 'name="csrf-token"')
        self.assertNotContains(response, "全部集群")

    def test_cluster_page_renders(self):
        response = self.client.get("/cluster")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "集群 Pod 调度水位")
        self.assertContains(response, "采样周期（分钟）")
        self.assertNotContains(response, "告警设置")

    def test_detail_page_renders_pod_name(self):
        response = self.client.get("/pod/build-123?uid=abc")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "__POD_NAME__")

    @patch("pods.views.get_pod_summary")
    def test_summary_api_envelope(self, summary):
        summary.return_value = {
            "counts": {"A": 0, "B": 0, "C": 0, "total": 0},
            "categories": {"A": [], "B": [], "C": []},
            "range": {"start": 1, "end": 2},
            "warnings": [],
        }
        response = self.client.get("/api/pod_summary?start=1&end=2")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        summary.assert_called_once()
        args, kwargs = summary.call_args
        self.assertEqual(args, ("1", "2"))
        self.assertEqual(kwargs["clusters"], [self.cluster])
        self.assertEqual(kwargs["cluster_id"], self.cluster.id)

    @patch("pods.views.get_pod_detail")
    def test_detail_api_forwards_namespace_and_uid(self, detail):
        detail.return_value = {"pod": {"pod_name": "p"}}
        response = self.client.get(
            "/api/pod_detail?pod_name=p&start=1&end=2&namespace=ci-build&uid=uid-1"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        detail.assert_called_once()
        args, kwargs = detail.call_args
        self.assertEqual(args, ("p", "1", "2", "ci-build", "uid-1"))
        self.assertEqual(kwargs["clusters"], [self.cluster])
        self.assertEqual(kwargs["cluster_id"], self.cluster.id)

    @patch("pods.views.get_pod_summary")
    def test_api_error_envelope(self, summary):
        summary.side_effect = AppError(
            "Prometheus 不可用", code="prometheus_unavailable", status=502
        )
        response = self.client.get("/api/pod_summary?start=1&end=2")
        self.assertEqual(response.status_code, 502)
        payload = response.json()
        self.assertFalse(payload["success"])
        self.assertEqual(payload["error"]["code"], "prometheus_unavailable")


class SettingsApiTests(AuthMixin, TempConfigMixin, TestCase):
    def test_default_retention_is_30_days(self):
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["retention_days"], 30)

    def test_retention_can_be_updated_from_web(self):
        response = self.client.post(
            "/api/settings",
            data='{"retention_days": 7}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["retention_days"], 7)
        self.assertEqual(DashboardSetting.current_retention_days(), 7)

    def test_invalid_retention_is_rejected(self):
        response = self.client.post(
            "/api/settings",
            data='{"retention_days": 0}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])
