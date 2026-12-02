from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from .capacity_llm import (
    HIGH_THRESHOLD_PCT,
    _build_prompt,
    _call_llm,
    _endpoint,
    build_analysis_dataset,
    get_llm_settings,
    run_capacity_llm_analysis,
    update_llm_settings,
)
from .config import load_config
from .exceptions import AppError
from .models import (
    CapacityAnalysis,
    Cluster,
    LLMSetting,
    WatermarkSnapshot,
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
CAPACITY:
  HISTORY_DAYS: 7
  TARGET_HEADROOM_PCT: 25
  NODE_CPU_CORES: 4
  NODE_MEMORY_GIB: 8
  NODE_MAX_PODS: 30
  AZ_COUNT: 3
  ALLOCATABLE_RATIO: 0.9
LLM:
  DEFAULT_PROVIDER: "deepseek"
  MAX_TOKENS: 1000
  ALLOW_PRIVATE: true
  DEEPSEEK:
    BASE_URL: "https://api.deepseek.com"
    MODEL: "test-model"
    TIMEOUT_SECONDS: 20
  QWEN:
    BASE_URL: "https://qwen.example/v1"
    MODEL: "qwen-test"
    TIMEOUT_SECONDS: 60
METRICS:
  CPU_USAGE: container_cpu_usage_seconds_total
  MEMORY_USAGE: container_memory_working_set_bytes
"""


def local_epoch(day: date, hour: int) -> float:
    return datetime.combine(
        day,
        time(hour, 0),
        tzinfo=ZoneInfo(settings.TIME_ZONE),
    ).timestamp()


class CapacityLLMTests(TestCase):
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
        self.cluster = Cluster.objects.create(name="cluster-a")
        self.user = User.objects.create_superuser("tester", "", "pw")
        self.client.force_login(self.user)

    def _snapshot(self, day: date, cpu_high: float, memory_high: float):
        cpu_points = [
            [local_epoch(day, 10), cpu_high],
            [local_epoch(day, 20), 40.0],
        ]
        memory_points = [
            [local_epoch(day, 10), memory_high],
            [local_epoch(day, 20), 20.0],
        ]
        WatermarkSnapshot.objects.create(
            cluster=self.cluster,
            date=day,
            payload={
                "date": day.isoformat(),
                "range": {"step_seconds": 300},
                "series": {
                    "all": {
                        "cpu": cpu_points,
                        "memory": memory_points,
                    }
                },
                "summary": {
                    "all": {
                        "cpu": {"peak": cpu_high, "avg": (cpu_high + 40) / 2},
                        "memory": {
                            "peak": memory_high,
                            "avg": (memory_high + 20) / 2,
                        },
                    }
                },
            },
        )

    def test_dataset_compresses_snapshots_and_computes_signals(self):
        self._snapshot(date(2026, 11, 30), 98.0, 70.0)
        self._snapshot(date(2026, 12, 1), 97.0, 60.0)
        data = build_analysis_dataset(self.cluster, load_config())
        self.assertEqual(data["available_days"], 2)
        self.assertEqual(data["analyzed_days"], 2)
        self.assertEqual(data["days"][0]["weekday"], "周一")
        self.assertEqual(data["days"][1]["weekday"], "周二")
        self.assertEqual(data["days"][0]["cpu_peak"], 98.0)
        self.assertEqual(data["days"][0]["cpu_high_hours"], [10])
        self.assertGreater(data["computed"]["cpu_high_ratio_pct"], 0)
        self.assertEqual(
            data["computed"]["hourly_cpu_high_ratios"][10], 1.0
        )
        self.assertEqual(
            data["computed"]["weekday_cpu_high_ratios"][0], 1.0
        )
        self.assertEqual(HIGH_THRESHOLD_PCT, 95.0)

    def test_prompt_contains_required_rules(self):
        self._snapshot(date(2026, 11, 30), 98.0, 70.0)
        dataset = build_analysis_dataset(self.cluster, load_config())
        messages = _build_prompt(
            dataset,
            {"current_nodes": 3},
            load_config(),
        )
        user_prompt = messages[1]["content"]
        self.assertIn("每日固定时段", user_prompt)
        self.assertIn("每周固定日期", user_prompt)
        self.assertIn("10%", user_prompt)
        self.assertIn('"threshold_pct":95.0', user_prompt)

    @patch("pods.capacity_llm.requests.post")
    def test_openai_compatible_response_is_parsed(self, post):
        post.return_value = Mock(
            status_code=200,
            json=lambda: {
                "choices": [{"message": {"content": "建议周一扩容 2 个节点。"}}]
            },
        )
        result = _call_llm(
            "https://8.8.8.8/v1",
            "sk-test",
            "test-model",
            20,
            [{"role": "user", "content": "分析"}],
            load_config(),
        )
        self.assertEqual(result, "建议周一扩容 2 个节点。")
        self.assertEqual(
            post.call_args.args[0], "https://8.8.8.8/v1/chat/completions"
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"], "Bearer sk-test"
        )
        self.assertEqual(post.call_args.kwargs["json"]["model"], "test-model")
        self.assertEqual(post.call_args.kwargs["timeout"], 20)
        self.assertEqual(_endpoint("https://8.8.8.8/v1"), "https://8.8.8.8/v1/chat/completions")
        self.assertEqual(
            _endpoint("https://8.8.8.8/v1/chat/completions"),
            "https://8.8.8.8/v1/chat/completions",
        )

    def test_llm_settings_are_encrypted_and_masked(self):
        settings = update_llm_settings(
            {
                "base_url": "https://8.8.8.8/v1",
                "api_key": "sk-test-secret-1234",
            },
            load_config(),
        )
        self.assertEqual(
            settings.get_provider_config("deepseek")["base_url"],
            "https://8.8.8.8/v1",
        )
        stored = LLMSetting.get_solo()
        self.assertEqual(stored.get_api_key("deepseek"), "sk-test-secret-1234")
        public = get_llm_settings(load_config())
        deepseek = public["providers"]["deepseek"]
        self.assertTrue(deepseek["has_api_key"])
        self.assertEqual(deepseek["api_key_hint"], "sk-…1234")
        self.assertNotIn("secret", deepseek["api_key_hint"])
        private = get_llm_settings(load_config(), include_secret=True)
        self.assertEqual(
            private["providers"]["deepseek"]["api_key"],
            "sk-test-secret-1234",
        )

        with self.assertRaises(AppError):
            update_llm_settings(
                {"base_url": "not-a-url", "api_key": "x"},
                load_config(),
            )

    def test_deepseek_and_qwen_settings_are_independent(self):
        update_llm_settings(
            {
                "provider": "deepseek",
                "base_url": "https://deepseek.example/v1",
                "api_key": "sk-deepseek",
                "model": "deepseek-test",
                "timeout_seconds": 30,
            },
            load_config(),
        )
        update_llm_settings(
            {
                "provider": "qwen",
                "base_url": "https://qwen.example/v1",
                "api_key": "sk-qwen-secret-1234",
                "model": "qwen-test",
                "timeout_seconds": 60,
            },
            load_config(),
        )
        public = get_llm_settings(load_config())
        self.assertEqual(public["active_provider"], "qwen")
        self.assertEqual(
            public["providers"]["deepseek"]["model"], "deepseek-test"
        )
        self.assertEqual(public["providers"]["qwen"]["model"], "qwen-test")
        self.assertEqual(
            public["providers"]["qwen"]["api_key_hint"], "sk-…1234"
        )
        stored = LLMSetting.get_solo()
        self.assertEqual(stored.get_api_key("deepseek"), "sk-deepseek")
        self.assertEqual(stored.get_api_key("qwen"), "sk-qwen-secret-1234")

    @patch("pods.capacity_llm._call_llm", return_value="建议扩容 2 个节点。")
    @patch("pods.capacity_llm._capacity_context", return_value={"current_nodes": 3})
    def test_run_analysis_persists_result(self, _context, _call):
        self._snapshot(date(2026, 11, 30), 98.0, 70.0)
        analysis = run_capacity_llm_analysis(
            self.cluster,
            base_url="https://8.8.8.8/v1",
            api_key="sk-test-secret-1234",
            config=load_config(),
        )
        self.assertEqual(analysis["status"], CapacityAnalysis.STATUS_SUCCESS)
        self.assertIn("建议扩容", analysis["result"])
        self.assertEqual(analysis["snapshot_count"], 1)
        self.assertEqual(analysis["provider"], "deepseek")
        self.assertEqual(analysis["model"], "test-model")
        self.assertFalse(analysis["cached"])
        self.assertEqual(
            CapacityAnalysis.objects.filter(cluster=self.cluster).count(), 1
        )

    @patch("pods.capacity_llm._call_llm", return_value="当日缓存结果。")
    @patch("pods.capacity_llm._capacity_context", return_value={"current_nodes": 3})
    def test_same_day_analysis_uses_redis_cache(self, _context, call_llm):
        self._snapshot(date(2026, 11, 30), 98.0, 70.0)
        first = run_capacity_llm_analysis(
            self.cluster,
            base_url="https://8.8.8.8/v1",
            api_key="sk-test-secret-1234",
            config=load_config(),
        )
        second = run_capacity_llm_analysis(
            self.cluster,
            base_url="https://8.8.8.8/v1",
            api_key="sk-test-secret-1234",
            config=load_config(),
        )
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["result"], "当日缓存结果。")
        self.assertEqual(call_llm.call_count, 1)
        self.assertEqual(CapacityAnalysis.objects.count(), 1)

    @patch("pods.capacity_llm._call_llm", return_value="千问分析结果。")
    @patch("pods.capacity_llm._capacity_context", return_value={"current_nodes": 3})
    def test_run_analysis_uses_selected_provider(self, _context, call_llm):
        self._snapshot(date(2026, 11, 30), 98.0, 70.0)
        analysis = run_capacity_llm_analysis(
            self.cluster,
            provider="qwen",
            base_url="https://qwen.example/v1",
            api_key="sk-qwen-secret-1234",
            model="qwen-test",
            timeout_seconds=60,
            config=load_config(),
        )
        self.assertEqual(analysis["provider"], "qwen")
        self.assertEqual(analysis["model"], "qwen-test")
        self.assertEqual(analysis["result"], "千问分析结果。")
        args, _kwargs = call_llm.call_args
        self.assertEqual(args[0], "https://qwen.example/v1")
        self.assertEqual(args[2], "qwen-test")
        self.assertEqual(args[3], 60)

    @patch(
        "pods.capacity_llm._call_llm",
        side_effect=AppError("模型不可用", code="llm_request_failed", status=502),
    )
    @patch("pods.capacity_llm._capacity_context", return_value={"current_nodes": 3})
    def test_run_analysis_persists_error(self, _context, _call):
        self._snapshot(date(2026, 11, 30), 98.0, 70.0)
        with self.assertRaises(AppError):
            run_capacity_llm_analysis(
                self.cluster,
                base_url="https://8.8.8.8/v1",
                api_key="sk-test-secret-1234",
                config=load_config(),
            )
        analysis = CapacityAnalysis.objects.get(cluster=self.cluster)
        self.assertEqual(analysis.status, CapacityAnalysis.STATUS_ERROR)
        self.assertIn("模型不可用", analysis.error)

    def test_llm_settings_api(self):
        response = self.client.get("/api/capacity_llm_settings")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertFalse(data["providers"]["deepseek"]["has_api_key"])
        self.assertEqual(data["providers"]["deepseek"]["model"], "test-model")

        update_llm_settings(
            {"base_url": "https://8.8.8.8/v1", "api_key": "sk-test-secret-1234"},
            load_config(),
        )
        response = self.client.get("/api/capacity_llm_settings")
        data = response.json()["data"]
        deepseek = data["providers"]["deepseek"]
        self.assertTrue(deepseek["has_api_key"])
        self.assertEqual(deepseek["model"], "test-model")
        self.assertEqual(deepseek["api_key"], "sk-test-secret-1234")

    @patch("pods.views.run_capacity_llm_analysis")
    def test_analysis_api_returns_result(self, run):
        run.return_value = {
            "id": 1,
            "cluster_id": self.cluster.id,
            "status": CapacityAnalysis.STATUS_SUCCESS,
            "provider": "deepseek",
            "provider_label": "DeepSeek",
            "model": "test-model",
            "snapshot_count": 3,
            "result": "建议每周一扩容。",
            "error": "",
            "created_at": timezone.now().isoformat(),
            "created_at_display": "2026-12-02 10:00:00",
            "cached": False,
        }
        response = self.client.post(
            f"/api/capacity_llm_analysis?cluster_id={self.cluster.id}",
            data=json.dumps(
                {"base_url": "https://8.8.8.8/v1", "api_key": "sk-test"}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()["data"]
        self.assertEqual(data["cluster_id"], self.cluster.id)
        self.assertIn("建议每周一", data["result"])

    def test_capacity_page_shows_latest_analysis(self):
        CapacityAnalysis.objects.create(
            cluster=self.cluster,
            status=CapacityAnalysis.STATUS_SUCCESS,
            provider="qwen",
            model="qwen-test",
            snapshot_count=5,
            result="大模型建议：周一 10:00 扩容。",
        )
        response = self.client.get(
            "/capacity", {"cluster_id": self.cluster.id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "大模型容量分析")
        self.assertContains(response, "千问 / qwen-test")
        self.assertContains(response, "大模型建议：周一 10:00 扩容。")
        self.assertNotContains(response, "每日水位快照")

    def test_home_capacity_modal_markup(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="capacity-llm-link"')
        self.assertContains(response, 'id="capacity-llm-modal"')
