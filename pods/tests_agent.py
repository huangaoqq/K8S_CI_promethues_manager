from __future__ import annotations

import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from kubernetes.client import (
    V1Container,
    V1ContainerState,
    V1ContainerStateRunning,
    V1ContainerStateTerminated,
    V1ContainerStateWaiting,
    V1ContainerStatus,
    V1ObjectMeta,
    V1Pod,
    V1PodCondition,
    V1PodSpec,
    V1PodStatus,
    V1ResourceRequirements,
)

from .collector import (
    cleanup_retention,
    collect_finished_pod,
    process_due_collections,
    sample_running_pods,
)
from .config import load_config
from .k8s_watcher import _reconcile_namespace, apply_pod_event, parse_pod_object
from .models import (
    CapacityAnalysis,
    Cluster,
    PodRecord,
    WatermarkSample,
    WatermarkSnapshot,
)
from .prometheus import PrometheusClient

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


class AgentTests(TestCase):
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
        self.config = load_config()
        self.now = timezone.now()
        self.cluster = Cluster.objects.create(name="test-cluster")

    def _pod(
        self,
        *,
        phase="Running",
        created=None,
        reason=None,
        conditions=None,
        container_statuses=None,
    ):
        created = created or (self.now - timedelta(minutes=5))
        return V1Pod(
            metadata=V1ObjectMeta(
                name="build-1",
                namespace="ci-build",
                uid="uid-1",
                creation_timestamp=created,
                labels={
                    "env": "ci-build",
                    "pipeline": "pipe-1",
                    "build_id": "build-42",
                },
            ),
            spec=V1PodSpec(
                containers=[
                    V1Container(
                        name="build",
                        image="runner:1",
                        resources=V1ResourceRequirements(
                            requests={"cpu": "250m", "memory": "256Mi"},
                            limits={"cpu": "500m", "memory": "512Mi"},
                        ),
                    )
                ],
                node_name="node-1",
            ),
            status=V1PodStatus(
                phase=phase,
                reason=reason,
                start_time=created,
                conditions=conditions,
                container_statuses=container_statuses,
            ),
        )

    def _container_status(
        self,
        *,
        restart_count=0,
        state=None,
        last_state=None,
    ):
        return V1ContainerStatus(
            name="build",
            image="runner:1",
            image_id="",
            ready=True,
            restart_count=restart_count,
            started=True,
            state=state,
            last_state=last_state,
        )

    def test_parse_pod_extracts_limits_and_pipeline(self):
        parsed = parse_pod_object(self._pod(), self.config)
        self.assertEqual(parsed["uid"], "uid-1")
        self.assertEqual(parsed["pipeline"], "pipe-1")
        self.assertEqual(parsed["build_id"], "build-42")
        self.assertEqual(parsed["cpu_request_cores"], 0.25)
        self.assertEqual(parsed["memory_request_bytes"], 256 * 1024**2)
        self.assertEqual(parsed["cpu_limit_cores"], 0.5)
        self.assertEqual(parsed["memory_limit_bytes"], 512 * 1024**2)
        self.assertEqual(parsed["node_name"], "node-1")

    def test_partial_container_limits_do_not_form_a_pod_limit(self):
        pod = self._pod()
        pod.spec.containers.append(
            V1Container(
                name="sidecar",
                image="sidecar:1",
                resources=V1ResourceRequirements(),
            )
        )
        parsed = parse_pod_object(pod, self.config)
        self.assertIsNone(parsed["cpu_request_cores"])
        self.assertIsNone(parsed["memory_request_bytes"])
        self.assertIsNone(parsed["cpu_limit_cores"])
        self.assertIsNone(parsed["memory_limit_bytes"])

    def test_running_then_finished_event_schedules_collection(self):
        record = apply_pod_event(self._pod(), self.config, self.cluster, event_type="ADDED")
        self.assertEqual(record.status, PodRecord.STATUS_RUNNING)
        self.assertEqual(record.collection_status, PodRecord.COLLECTION_RUNNING)

        record = apply_pod_event(
            self._pod(phase="Succeeded"),
            self.config,
            self.cluster,
            event_type="MODIFIED",
        )
        record.refresh_from_db()
        self.assertEqual(record.status, PodRecord.STATUS_FINISHED)
        self.assertIsNotNone(record.finished_at)
        self.assertEqual(record.collection_status, PodRecord.COLLECTION_PENDING)
        self.assertIsNotNone(record.next_collection_at)

    def test_parse_oom_killed_lifecycle(self):
        container = self._container_status(
            restart_count=2,
            state=V1ContainerState(
                terminated=V1ContainerStateTerminated(
                    exit_code=137,
                    reason="OOMKilled",
                    message="OOMKilled: memory limit exceeded",
                    finished_at=self.now,
                )
            ),
            last_state=V1ContainerState(
                terminated=V1ContainerStateTerminated(
                    exit_code=137,
                    reason="OOMKilled",
                    finished_at=self.now,
                )
            ),
        )
        parsed = parse_pod_object(
            self._pod(phase="Failed", container_statuses=[container]),
            self.config,
        )
        self.assertTrue(parsed["oom_killed"])
        self.assertFalse(parsed["evicted"])
        self.assertEqual(parsed["termination_reason"], "OOMKilled")
        self.assertEqual(parsed["last_termination_reason"], "OOMKilled")
        self.assertEqual(parsed["exit_code"], 137)
        self.assertEqual(parsed["restart_count"], 2)
        self.assertIn("memory limit", parsed["termination_message"])
        self.assertEqual(parsed["container_status_summary"][0]["reason"], "OOMKilled")

    def test_parse_evicted_lifecycle(self):
        parsed = parse_pod_object(
            self._pod(phase="Failed", reason="Evicted"),
            self.config,
        )
        self.assertTrue(parsed["evicted"])
        self.assertEqual(parsed["termination_reason"], "Evicted")
        self.assertFalse(parsed["oom_killed"])

    def test_parse_crash_loop_backoff_and_last_state(self):
        container = self._container_status(
            restart_count=5,
            state=V1ContainerState(
                waiting=V1ContainerStateWaiting(
                    reason="CrashLoopBackOff",
                    message="back-off 5m0s restarting failed container",
                )
            ),
            last_state=V1ContainerState(
                terminated=V1ContainerStateTerminated(
                    exit_code=137,
                    reason="OOMKilled",
                    finished_at=self.now,
                )
            ),
        )
        parsed = parse_pod_object(
            self._pod(phase="Running", container_statuses=[container]),
            self.config,
        )
        self.assertEqual(parsed["termination_reason"], "CrashLoopBackOff")
        self.assertEqual(parsed["last_termination_reason"], "OOMKilled")
        self.assertEqual(parsed["exit_code"], 137)
        self.assertEqual(parsed["restart_count"], 5)
        self.assertTrue(parsed["oom_killed"])
        self.assertEqual(parsed["container_status_summary"][0]["state"], "waiting")

    def test_parse_completed_lifecycle(self):
        container = self._container_status(
            restart_count=0,
            state=V1ContainerState(
                terminated=V1ContainerStateTerminated(
                    exit_code=0,
                    reason="Completed",
                    finished_at=self.now,
                )
            ),
        )
        parsed = parse_pod_object(
            self._pod(phase="Succeeded", container_statuses=[container]),
            self.config,
        )
        self.assertEqual(parsed["termination_reason"], "Completed")
        self.assertEqual(parsed["exit_code"], 0)
        self.assertEqual(parsed["restart_count"], 0)
        self.assertFalse(parsed["oom_killed"])
        self.assertFalse(parsed["evicted"])

    def test_pending_seconds_uses_pod_scheduled_condition(self):
        created = self.now - timedelta(minutes=10)
        scheduled = created + timedelta(seconds=45)
        pod = self._pod(
            phase="Running",
            created=created,
            conditions=[
                V1PodCondition(
                    type="PodScheduled",
                    status="True",
                    last_transition_time=scheduled,
                )
            ],
        )
        parsed = parse_pod_object(pod, self.config, now=self.now)
        self.assertEqual(parsed["scheduled_at"], scheduled)
        self.assertAlmostEqual(parsed["pending_seconds"], 45.0, places=3)

    def test_unscheduled_terminal_pod_uses_terminal_time_for_pending(self):
        created = self.now - timedelta(minutes=10)
        finished = created + timedelta(seconds=120)
        container = self._container_status(
            state=V1ContainerState(
                terminated=V1ContainerStateTerminated(
                    exit_code=1,
                    reason="Error",
                    finished_at=finished,
                )
            )
        )
        parsed = parse_pod_object(
            self._pod(
                phase="Failed",
                created=created,
                container_statuses=[container],
            ),
            self.config,
            now=self.now,
        )
        self.assertIsNone(parsed["scheduled_at"])
        self.assertAlmostEqual(parsed["pending_seconds"], 120.0, places=3)

    def test_terminal_lifecycle_is_not_cleared_by_stale_running_event(self):
        container = self._container_status(
            restart_count=2,
            state=V1ContainerState(
                terminated=V1ContainerStateTerminated(
                    exit_code=137,
                    reason="OOMKilled",
                    message="memory limit exceeded",
                    finished_at=self.now,
                )
            ),
        )
        apply_pod_event(
            self._pod(phase="Failed", container_statuses=[container]),
            self.config,
            self.cluster,
            event_type="MODIFIED",
        )
        record = apply_pod_event(
            self._pod(phase="Running"),
            self.config,
            self.cluster,
            event_type="MODIFIED",
        )
        record.refresh_from_db()
        self.assertEqual(record.status, PodRecord.STATUS_FINISHED)
        self.assertEqual(record.termination_reason, "OOMKilled")
        self.assertEqual(record.exit_code, 137)
        self.assertEqual(record.restart_count, 2)
        self.assertTrue(record.oom_killed)
        self.assertIn("memory limit", record.termination_message)

    def test_running_events_keep_highest_restart_count(self):
        first = apply_pod_event(
            self._pod(
                phase="Running",
                container_statuses=[self._container_status(restart_count=0)],
            ),
            self.config,
            self.cluster,
            event_type="ADDED",
        )
        self.assertEqual(first.restart_count, 0)
        second = apply_pod_event(
            self._pod(
                phase="Running",
                container_statuses=[
                    self._container_status(
                        restart_count=3,
                        state=V1ContainerState(
                            running=V1ContainerStateRunning(started_at=self.now)
                        ),
                    )
                ],
            ),
            self.config,
            self.cluster,
            event_type="MODIFIED",
        )
        self.assertEqual(second.restart_count, 3)
        third = apply_pod_event(
            self._pod(
                phase="Running",
                container_statuses=[self._container_status(restart_count=1)],
            ),
            self.config,
            self.cluster,
            event_type="MODIFIED",
        )
        self.assertEqual(third.restart_count, 3)

    def test_reconcile_finalizes_missing_running_pod(self):
        PodRecord.objects.create(
            cluster=self.cluster,
            uid="missing-uid",
            namespace="ci-build",
            name="disappeared",
            created_at=self.now - timedelta(minutes=10),
            last_seen_at=self.now - timedelta(minutes=6),
            status=PodRecord.STATUS_RUNNING,
            collection_status=PodRecord.COLLECTION_RUNNING,
        )
        _reconcile_namespace("ci-build", self.config, self.cluster, set())
        record = PodRecord.objects.get(uid="missing-uid")
        self.assertEqual(record.status, PodRecord.STATUS_FINISHED)
        self.assertEqual(record.collection_status, PodRecord.COLLECTION_PENDING)
        # A Pod that disappeared during a watch gap must stay "unknown"; do
        # not infer OOM/Evicted from missing status data.
        self.assertEqual(record.termination_reason, "")
        self.assertIsNone(record.oom_killed)
        self.assertIsNone(record.evicted)

    def test_collection_stores_peaks_and_percentiles_only(self):
        record = PodRecord.objects.create(
            cluster=self.cluster,
            uid="uid-c",
            namespace="ci-build",
            name="collect-me",
            created_at=self.now - timedelta(minutes=10),
            finished_at=self.now,
            last_seen_at=self.now,
            status=PodRecord.STATUS_FINISHED,
            cpu_limit_cores=1.0,
            memory_limit_bytes=1024**3,
            collection_status=PodRecord.COLLECTION_PENDING,
            next_collection_at=self.now,
        )
        start = record.created_at.timestamp()
        end = record.finished_at.timestamp()

        def fake_query_range(_client, expression, _start, _end, _step):
            if "container_cpu_usage_seconds_total" in expression:
                return [
                    {
                        "metric": {"namespace": "ci-build", "pod": "collect-me"},
                        "values": [[start, "0.3"], [end, "0.97"]],
                    }
                ]
            return [
                {
                    "metric": {"namespace": "ci-build", "pod": "collect-me"},
                    "values": [[start, str(256 * 1024**2)], [end, str(512 * 1024**2)]],
                }
            ]

        with patch.object(PrometheusClient, "query_range", autospec=True) as query:
            query.side_effect = fake_query_range
            collect_finished_pod(record, self.config)

        record.refresh_from_db()
        self.assertEqual(record.collection_status, PodRecord.COLLECTION_COLLECTED)
        self.assertEqual(record.cpu_peak_cores, 0.97)
        self.assertEqual(record.cpu_peak_pct, 97.0)
        self.assertAlmostEqual(record.cpu_p95_cores, 0.9365, places=4)
        self.assertAlmostEqual(record.cpu_p99_cores, 0.9633, places=4)
        self.assertGreater(record.memory_p95_bytes, 256 * 1024**2)
        self.assertGreater(record.memory_p99_bytes, record.memory_p95_bytes)
        self.assertEqual(record.cpu_sample_count, 2)
        self.assertEqual(record.memory_sample_count, 2)
        self.assertAlmostEqual(record.pending_seconds, 600.0, places=0)
        self.assertEqual(record.category, "A")
        # Full timeline curves are intentionally not persisted in the DB.

    def test_failed_collection_is_rescheduled(self):
        record = PodRecord.objects.create(
            cluster=self.cluster,
            uid="uid-retry",
            namespace="ci-build",
            name="retry-me",
            created_at=self.now - timedelta(minutes=10),
            finished_at=self.now,
            last_seen_at=self.now,
            status=PodRecord.STATUS_FINISHED,
            collection_status=PodRecord.COLLECTION_PENDING,
            next_collection_at=self.now - timedelta(seconds=1),
        )
        with patch("pods.collector.collect_finished_pod", side_effect=RuntimeError("no samples")):
            collected = process_due_collections(self.config, limit=1)
        self.assertEqual(collected, 0)
        record.refresh_from_db()
        self.assertEqual(record.collection_status, PodRecord.COLLECTION_ERROR)
        self.assertEqual(record.collection_attempts, 1)
        self.assertIsNotNone(record.next_collection_at)
        self.assertIn("no samples", record.collection_error)

    def test_running_sampler_updates_current_peaks(self):
        record = PodRecord.objects.create(
            cluster=self.cluster,
            uid="uid-r",
            namespace="ci-build",
            name="running",
            created_at=self.now - timedelta(minutes=5),
            last_seen_at=self.now,
            status=PodRecord.STATUS_RUNNING,
            cpu_limit_cores=1.0,
            memory_limit_bytes=1024**3,
            cpu_peak_cores=0.1,
            memory_peak_bytes=128 * 1024**2,
            collection_status=PodRecord.COLLECTION_RUNNING,
        )

        def fake_query(_client, expression, _at):
            if "container_cpu_usage_seconds_total" in expression:
                return [
                    {
                        "metric": {"namespace": "ci-build", "pod": "running"},
                        "value": [self.now.timestamp(), "0.6"],
                    }
                ]
            return [
                {
                    "metric": {"namespace": "ci-build", "pod": "running"},
                    "value": [self.now.timestamp(), str(512 * 1024**2)],
                }
            ]

        with patch.object(PrometheusClient, "query", autospec=True) as query:
            query.side_effect = fake_query
            changed = sample_running_pods(self.config)
        self.assertEqual(changed, 1)
        record.refresh_from_db()
        self.assertEqual(record.cpu_peak_cores, 0.6)
        self.assertEqual(record.memory_peak_bytes, 512 * 1024**2)
        self.assertEqual(record.cpu_peak_pct, 60.0)

    def test_retention_cleanup_removes_only_old_finished_records(self):
        old = PodRecord.objects.create(
            cluster=self.cluster,
            uid="uid-old",
            namespace="ci-build",
            name="old",
            created_at=self.now - timedelta(days=45),
            finished_at=self.now - timedelta(days=40),
            last_seen_at=self.now - timedelta(days=40),
            status=PodRecord.STATUS_FINISHED,
            collection_status=PodRecord.COLLECTION_COLLECTED,
        )
        recent = PodRecord.objects.create(
            cluster=self.cluster,
            uid="uid-recent",
            namespace="ci-build",
            name="recent",
            created_at=self.now - timedelta(days=2),
            finished_at=self.now - timedelta(days=1),
            last_seen_at=self.now - timedelta(days=1),
            status=PodRecord.STATUS_FINISHED,
            collection_status=PodRecord.COLLECTION_COLLECTED,
        )
        running = PodRecord.objects.create(
            cluster=self.cluster,
            uid="uid-running",
            namespace="ci-build",
            name="long-running",
            created_at=self.now - timedelta(days=45),
            last_seen_at=self.now,
            status=PodRecord.STATUS_RUNNING,
            collection_status=PodRecord.COLLECTION_RUNNING,
        )
        count = cleanup_retention(self.config, retention_days=30)
        self.assertEqual(count, 1)
        self.assertFalse(PodRecord.objects.filter(pk=old.pk).exists())
        self.assertTrue(PodRecord.objects.filter(pk=recent.pk).exists())
        self.assertTrue(PodRecord.objects.filter(pk=running.pk).exists())

    def test_retention_cleanup_covers_watermarks_samples_and_analyses(self):
        other = Cluster.objects.create(name="other-cluster")
        today = timezone.localdate()
        old_date = today - timedelta(days=21)
        recent_date = today - timedelta(days=1)
        old_snapshot = WatermarkSnapshot.objects.create(
            cluster=self.cluster,
            date=old_date,
            payload={"summary": {"all": {}}},
        )
        recent_snapshot = WatermarkSnapshot.objects.create(
            cluster=other,
            date=recent_date,
            payload={"summary": {"all": {}}},
        )
        old_sample = WatermarkSample.objects.create(
            cluster=self.cluster,
            sampled_at=self.now - timedelta(days=21),
            cpu_pct=80.0,
        )
        recent_sample = WatermarkSample.objects.create(
            cluster=other,
            sampled_at=self.now - timedelta(days=1),
            cpu_pct=50.0,
        )
        old_analysis = CapacityAnalysis.objects.create(
            cluster=self.cluster,
            status=CapacityAnalysis.STATUS_SUCCESS,
            result="old",
        )
        recent_analysis = CapacityAnalysis.objects.create(
            cluster=other,
            status=CapacityAnalysis.STATUS_SUCCESS,
            result="recent",
        )
        CapacityAnalysis.objects.filter(pk=old_analysis.pk).update(
            created_at=self.now - timedelta(days=21)
        )

        cleanup_retention(self.config, retention_days=20)

        self.assertFalse(
            WatermarkSnapshot.objects.filter(pk=old_snapshot.pk).exists()
        )
        self.assertTrue(
            WatermarkSnapshot.objects.filter(pk=recent_snapshot.pk).exists()
        )
        self.assertFalse(
            WatermarkSample.objects.filter(pk=old_sample.pk).exists()
        )
        self.assertTrue(
            WatermarkSample.objects.filter(pk=recent_sample.pk).exists()
        )
        self.assertFalse(
            CapacityAnalysis.objects.filter(pk=old_analysis.pk).exists()
        )
        self.assertTrue(
            CapacityAnalysis.objects.filter(pk=recent_analysis.pk).exists()
        )
