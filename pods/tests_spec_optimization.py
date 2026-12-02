from __future__ import annotations

import json
import os
import tempfile
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from .exceptions import AppError
from .models import Cluster, PodRecord
from .spec_optimization import (
    get_pipeline_rule,
    get_pipeline_spec_report,
    update_pipeline_rule,
)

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

GI = 1024**3


class SpecOptimizationTests(TestCase):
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
        self.user = User.objects.create_superuser("tester", "", "pw")
        self.client.force_login(self.user)

    def record(
        self,
        *,
        uid: str,
        pipeline: str,
        cpu_request: float | None,
        cpu_peak: float | None,
        memory_request: int | None,
        memory_peak: int | None,
        cluster: Cluster | None = None,
        status: str = PodRecord.STATUS_FINISHED,
    ) -> PodRecord:
        created = self.now - timedelta(minutes=25)
        finished = (
            self.now - timedelta(minutes=5)
            if status == PodRecord.STATUS_FINISHED
            else None
        )
        return PodRecord.objects.create(
            cluster=cluster or self.cluster,
            uid=uid,
            namespace="ci-build",
            name=f"pod-{uid}",
            pipeline=pipeline,
            build_id=f"build-{uid}",
            created_at=created,
            started_at=created,
            finished_at=finished,
            last_seen_at=finished or self.now,
            phase=(
                "Succeeded"
                if status == PodRecord.STATUS_FINISHED
                else "Running"
            ),
            status=status,
            cpu_request_cores=cpu_request,
            memory_request_bytes=memory_request,
            cpu_peak_cores=cpu_peak,
            memory_peak_bytes=memory_peak,
            collection_status=(
                PodRecord.COLLECTION_COLLECTED
                if status == PodRecord.STATUS_FINISHED
                else PodRecord.COLLECTION_RUNNING
            ),
        )

    def _range(self):
        return (
            (self.now - timedelta(hours=1)).timestamp(),
            (self.now + timedelta(minutes=1)).timestamp(),
        )

    def test_rule_defaults_and_validation(self):
        rule = get_pipeline_rule(self.user)
        self.assertEqual(rule["cpu_max_pct"], 80.0)
        self.assertEqual(rule["cpu_min_pct"], 30.0)
        self.assertEqual(rule["cpu_suggested_pct"], 60.0)
        self.assertEqual(rule["memory_max_pct"], 80.0)
        self.assertEqual(rule["memory_min_pct"], 30.0)
        self.assertEqual(rule["memory_suggested_pct"], 60.0)

        updated = update_pipeline_rule(
            {
                "cpu_max_pct": 85,
                "cpu_min_pct": 35,
                "cpu_suggested_pct": 65,
                "memory_max_pct": 90,
                "memory_min_pct": 40,
                "memory_suggested_pct": 70,
            },
            self.user,
        )
        self.assertEqual(updated["cpu_max_pct"], 85.0)
        self.assertEqual(updated["memory_suggested_pct"], 70.0)

        for payload in (
            {
                "cpu_max_pct": 30,
                "cpu_min_pct": 30,
                "cpu_suggested_pct": 60,
                "memory_max_pct": 80,
                "memory_min_pct": 30,
                "memory_suggested_pct": 60,
            },
            {
                "cpu_max_pct": 80,
                "cpu_min_pct": 30,
                "cpu_suggested_pct": 0,
                "memory_max_pct": 80,
                "memory_min_pct": 30,
                "memory_suggested_pct": 60,
            },
        ):
            with self.assertRaises(AppError):
                update_pipeline_rule(payload, self.user)

    def test_rule_is_per_user(self):
        other = User.objects.create_user("other", password="pw")
        update_pipeline_rule(
            {
                "cpu_max_pct": 90,
                "cpu_min_pct": 20,
                "cpu_suggested_pct": 50,
                "memory_max_pct": 90,
                "memory_min_pct": 20,
                "memory_suggested_pct": 50,
            },
            other,
        )
        self.assertEqual(get_pipeline_rule(self.user)["cpu_max_pct"], 80.0)
        self.assertEqual(get_pipeline_rule(other)["cpu_max_pct"], 90.0)

    def test_report_high_and_low_triggers_and_conversion(self):
        self.record(
            uid="a",
            pipeline="pipe-a",
            cpu_request=2.0,
            cpu_peak=1.8,
            memory_request=4 * GI,
            memory_peak=1 * GI,
        )
        self.record(
            uid="b",
            pipeline="pipe-a",
            cpu_request=1.0,
            cpu_peak=0.5,
            memory_request=2 * GI,
            memory_peak=1 * GI,
        )
        self.record(
            uid="c",
            pipeline="pipe-b",
            cpu_request=None,
            cpu_peak=1.0,
            memory_request=1 * GI,
            memory_peak=None,
        )
        start, end = self._range()
        data = get_pipeline_spec_report(
            start,
            end,
            [self.cluster],
            user=self.user,
        )
        rows = {row["pipeline"]: row for row in data["pipelines"]}
        row_a = rows["pipe-a"]
        self.assertEqual(row_a["pod_count"], 2)
        self.assertEqual(row_a["adjusted_pods"], 1)
        self.assertEqual(row_a["missing_pods"], 0)
        self.assertEqual(row_a["cpu_high_pods"], 1)
        self.assertEqual(row_a["cpu_low_pods"], 0)
        self.assertEqual(row_a["cpu_adjusted_pods"], 1)
        self.assertAlmostEqual(row_a["cpu_request_total"], 3.0)
        self.assertAlmostEqual(row_a["cpu_suggested_total"], 4.0)
        self.assertAlmostEqual(row_a["cpu_release"], 0.0)
        self.assertAlmostEqual(row_a["cpu_increase"], 1.0)
        self.assertEqual(row_a["memory_high_pods"], 0)
        self.assertEqual(row_a["memory_low_pods"], 1)
        self.assertEqual(row_a["memory_adjusted_pods"], 1)
        self.assertEqual(row_a["memory_request_total"], 6 * GI)
        expected_memory_suggested = int(round(GI / 0.6)) + 2 * GI
        self.assertEqual(
            row_a["memory_suggested_total"], expected_memory_suggested
        )
        self.assertEqual(
            row_a["memory_release"],
            6 * GI - expected_memory_suggested,
        )
        self.assertEqual(row_a["cpu_peak_pct_max"], 90.0)
        self.assertEqual(row_a["memory_peak_pct_max"], 50.0)

        row_b = rows["pipe-b"]
        self.assertEqual(row_b["pod_count"], 1)
        self.assertEqual(row_b["missing_pods"], 1)
        self.assertEqual(row_b["adjusted_pods"], 0)
        self.assertIsNone(row_b["cpu_request_total"])
        self.assertEqual(row_b["memory_request_total"], 1 * GI)

        self.assertEqual(data["summary"]["pods"], 3)
        self.assertEqual(data["summary"]["adjusted_pods"], 1)
        self.assertEqual(data["summary"]["missing_pods"], 1)

        pod_rows = {pod["pod_name"]: pod for pod in data["pod_rows"]}
        self.assertEqual(len(pod_rows), 3)
        self.assertEqual(pod_rows["pod-a"]["cpu_direction"], "high")
        self.assertEqual(pod_rows["pod-a"]["memory_direction"], "low")
        self.assertAlmostEqual(
            pod_rows["pod-a"]["cpu_suggested_request"], 3.0
        )
        self.assertAlmostEqual(
            pod_rows["pod-a"]["memory_suggested_request"], round(GI / 0.6)
        )
        self.assertIsNone(pod_rows["pod-b"]["cpu_suggested_request"])
        self.assertIsNone(pod_rows["pod-b"]["memory_suggested_request"])
        self.assertEqual(
            pod_rows["pod-c"]["missing"], ["CPU", "MEM"]
        )

    def test_report_excludes_running_and_inaccessible_cluster(self):
        other = Cluster.objects.create(name="cluster-b")
        self.record(
            uid="finished",
            pipeline="pipe-finished",
            cpu_request=1.0,
            cpu_peak=0.9,
            memory_request=1 * GI,
            memory_peak=0.2 * GI,
        )
        self.record(
            uid="running",
            pipeline="pipe-running",
            cpu_request=1.0,
            cpu_peak=0.9,
            memory_request=1 * GI,
            memory_peak=0.2 * GI,
            status=PodRecord.STATUS_RUNNING,
        )
        self.record(
            uid="other-cluster",
            pipeline="pipe-other",
            cpu_request=1.0,
            cpu_peak=0.9,
            memory_request=1 * GI,
            memory_peak=0.2 * GI,
            cluster=other,
        )
        start, end = self._range()
        data = get_pipeline_spec_report(
            start,
            end,
            [self.cluster],
            user=self.user,
        )
        self.assertEqual(
            [row["pipeline"] for row in data["pipelines"]],
            ["pipe-finished"],
        )

    def test_page_and_home_nav_render(self):
        self.record(
            uid="page",
            pipeline="pipe-page",
            cpu_request=2.0,
            cpu_peak=1.8,
            memory_request=2 * GI,
            memory_peak=0.4 * GI,
        )
        self.record(
            uid="page2",
            pipeline="pipe-page",
            cpu_request=1.0,
            cpu_peak=0.9,
            memory_request=1 * GI,
            memory_peak=0.9 * GI,
        )
        start, end = self._range()
        response = self.client.get(
            "/pipeline-specs", {"start": start, "end": end}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "流水线规格优化清单")
        self.assertContains(response, "pipe-page")
        self.assertContains(response, "Pod名")
        self.assertContains(response, "pod-page")
        self.assertContains(response, "pod-page2")
        self.assertContains(response, "峰值 ÷ (建议值% / 100)")

        self.assertNotContains(response, "查看 P95/P99")

        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, "生成流水线规格优化清单")
        self.assertContains(home, "pipeline-spec-modal")

    def test_excel_export(self):
        self.record(
            uid="excel",
            pipeline="pipe-excel",
            cpu_request=2.0,
            cpu_peak=1.8,
            memory_request=4 * GI,
            memory_peak=1 * GI,
        )
        start, end = self._range()
        response = self.client.get(
            "/pipeline-specs/export", {"start": start, "end": end}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            response["Content-Type"],
        )
        self.assertIn(".xlsx", response["Content-Disposition"])

        workbook = load_workbook(BytesIO(response.content))
        self.assertEqual(workbook.sheetnames, ["优化清单", "规则与汇总"])
        sheet = workbook["优化清单"]
        self.assertEqual(sheet["A1"].value, "流水线")
        self.assertEqual(sheet["C1"].value, "Pod名")
        self.assertEqual(sheet["A2"].value, "pipe-excel")
        self.assertEqual(sheet["C2"].value, "pod-excel")
        self.assertAlmostEqual(sheet["F2"].value, 1.8)
        self.assertAlmostEqual(sheet["G2"].value, 2.0)
        self.assertAlmostEqual(sheet["H2"].value, 3.0)
        self.assertAlmostEqual(sheet["I2"].value, 1.0)
        self.assertEqual(sheet["J2"].value, 90.0)
        self.assertAlmostEqual(sheet["K2"].value, 1.0)
        self.assertAlmostEqual(sheet["L2"].value, 4.0)
        self.assertAlmostEqual(sheet["M2"].value, 1.6667)
        self.assertAlmostEqual(sheet["N2"].value, -2.3333)
        self.assertEqual(sheet["O2"].value, 25.0)
        self.assertEqual(sheet["P2"].value, "高")
        self.assertEqual(sheet["Q2"].value, "低")
        self.assertEqual(sheet["S2"].value, "需调整")

        summary = workbook["规则与汇总"]
        values = {
            row[0].value: row[1].value
            for row in summary.iter_rows(min_row=2, max_row=summary.max_row)
        }
        self.assertEqual(
            values["建议公式"], "建议 request = 峰值 ÷ (建议值% / 100)"
        )
        self.assertEqual(values["CPU 建议值 %"], 60.0)

    def test_rule_api(self):
        response = self.client.get("/api/pipeline_optimization_rule")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["cpu_max_pct"], 80.0)

        payload = {
            "cpu_max_pct": 82,
            "cpu_min_pct": 32,
            "cpu_suggested_pct": 62,
            "memory_max_pct": 84,
            "memory_min_pct": 34,
            "memory_suggested_pct": 64,
        }
        response = self.client.post(
            "/api/pipeline_optimization_rule",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            get_pipeline_rule(self.user)["memory_suggested_pct"],
            64.0,
        )

        invalid = dict(payload, cpu_max_pct=10, cpu_min_pct=20)
        response = self.client.post(
            "/api/pipeline_optimization_rule",
            data=json.dumps(invalid),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
