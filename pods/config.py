"""Configuration loader for the dashboard and background agent."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from django.conf import settings

from .exceptions import ConfigError

_K8S_LABEL_KEY_RE = re.compile(r"^[a-zA-Z0-9./_-]+$")
_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_DURATION_RE = re.compile(r"^(?:\d+(?:ms|s|m|h|d|w|y))+$")
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)

DEFAULT_CONFIG_PATH = "config.yaml"


@dataclass(frozen=True)
class DashboardConfig:
    prometheus_url: str
    prometheus_timeout_seconds: float
    prometheus_verify_ssl: bool
    prometheus_username: str
    prometheus_password: str
    prometheus_extra_matcher: str

    cache_ttl_seconds: int
    detail_cache_ttl_seconds: int
    max_range_hours: int
    default_retention_days: int

    cpu_rate_window: str
    detail_max_points: int
    detail_step_min_seconds: int
    detail_step_max_seconds: int

    cpu_usage_metric: str
    memory_usage_metric: str

    # Kubernetes watch / collection agent.
    k8s_in_cluster: bool
    k8s_kubeconfig: str
    k8s_namespaces: tuple[str, ...]
    k8s_label_selector: str
    k8s_pipeline_label: str
    k8s_build_id_label: str
    k8s_resync_seconds: int
    k8s_reconnect_seconds: int
    running_sample_interval_seconds: int
    collection_delay_seconds: int
    collection_end_pad_seconds: int
    collection_retry_seconds: int
    collection_max_attempts: int
    collection_batch_size: int
    collection_metrics_step_seconds: int
    collection_metrics_max_points: int
    cleanup_interval_seconds: int

    watermark_step_seconds: int
    watermark_alert_interval_seconds: int
    watermark_alert_timeout_seconds: int
    watermark_snapshot_enabled: bool
    watermark_snapshot_check_interval_seconds: int
    watermark_snapshot_backfill_days: int

    # Capacity planning assumptions used by the private-network capacity page.
    capacity_history_days: int
    capacity_target_headroom_pct: float
    capacity_node_cpu_cores: float
    capacity_node_memory_gib: float
    capacity_node_max_pods: int
    capacity_az_count: int
    capacity_allocatable_ratio: float

    llm_default_provider: str
    llm_deepseek_base_url: str
    llm_deepseek_model: str
    llm_deepseek_timeout_seconds: int
    llm_qwen_base_url: str
    llm_qwen_model: str
    llm_qwen_timeout_seconds: int
    llm_max_tokens: int
    llm_allow_private: bool

    agent_lease_seconds: int
    agent_heartbeat_interval_seconds: int
    agent_leader_retry_seconds: int

    webhook_allowed_hosts: tuple[str, ...]
    webhook_allow_private: bool

    watermark_recording_enabled: bool
    watermark_recording_cpu_all: str
    watermark_recording_memory_all: str
    watermark_recording_cpu_running: str
    watermark_recording_memory_running: str
    watermark_recording_fallback: bool

    config_path: str

    def fingerprint(self) -> str:
        """A cache-busting signature for query-affecting settings."""
        payload = {
            "prometheus_url": self.prometheus_url,
            "prometheus_extra_matcher": self.prometheus_extra_matcher,
            "cpu_rate_window": self.cpu_rate_window,
            "detail_max_points": self.detail_max_points,
            "detail_step_min": self.detail_step_min_seconds,
            "detail_step_max": self.detail_step_max_seconds,
            "metrics": [
                self.cpu_usage_metric,
                self.memory_usage_metric,
            ],
            "k8s_pipeline_label": self.k8s_pipeline_label,
            "k8s_build_id_label": self.k8s_build_id_label,
            "watermark_step_seconds": self.watermark_step_seconds,
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _config_path() -> Path:
    raw_path = os.environ.get("CI_DASHBOARD_CONFIG", DEFAULT_CONFIG_PATH)
    path = Path(raw_path)
    if not path.is_absolute():
        path = Path(settings.BASE_DIR) / path
    return path


def _as_mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"配置项 {name} 必须是对象（key: value）。")
    return value


def _as_str(value: Any, name: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(f"配置项 {name} 必须是字符串。")
    return value


def _as_int(value: Any, name: str, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"配置项 {name} 必须是整数。") from exc


def _as_float(value: Any, name: str, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"配置项 {name} 必须是数字。") from exc


def _as_bool(value: Any, name: str, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(f"配置项 {name} 必须是 true/false。")


def _as_list(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [item.strip() for item in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value]
    else:
        raise ConfigError(f"配置项 {name} 必须是字符串列表或逗号分隔字符串。")
    return tuple(item for item in items if item)


def _require_duration(value: str, name: str) -> str:
    if not _DURATION_RE.fullmatch(value):
        raise ConfigError(
            f"配置项 {name} 不是合法的 Prometheus duration，例如 30s、2m、5m。"
        )
    return value


def _require_metric(value: str, name: str) -> str:
    if not _METRIC_NAME_RE.fullmatch(value):
        raise ConfigError(f"配置项 {name} 不是合法的 Prometheus 指标名。")
    return value


def load_config() -> DashboardConfig:
    path = _config_path()
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(
            f"未找到配置文件：{path}",
            detail="请创建 config.yaml，并至少配置 PROMETHEUS_URL。",
        ) from exc
    except OSError as exc:
        raise ConfigError(f"读取配置文件失败：{path}", detail=str(exc)) from exc

    try:
        raw = yaml.safe_load(raw_text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"config.yaml 格式错误：{path}", detail=str(exc)) from exc
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml 顶层必须是 key: value 对象。")

    prom_url = os.environ.get("PROMETHEUS_URL") or _as_str(
        raw.get("PROMETHEUS_URL"), "PROMETHEUS_URL"
    )
    prom_url = prom_url.strip().rstrip("/")
    if not prom_url or not _URL_RE.match(prom_url):
        raise ConfigError(
            "PROMETHEUS_URL 未配置或格式不正确。",
            detail="示例：http://prometheus.monitoring.svc:9090",
        )
    parsed = urlparse(prom_url)
    if not parsed.netloc:
        raise ConfigError("PROMETHEUS_URL 缺少主机名。")

    timeout = _as_float(
        raw.get("PROMETHEUS_TIMEOUT_SECONDS"), "PROMETHEUS_TIMEOUT_SECONDS", 30
    )
    if not 1 <= timeout <= 300:
        raise ConfigError("PROMETHEUS_TIMEOUT_SECONDS 必须在 1~300 之间。")

    verify_ssl = _as_bool(
        raw.get("PROMETHEUS_VERIFY_SSL"), "PROMETHEUS_VERIFY_SSL", True
    )
    if os.environ.get("PROMETHEUS_VERIFY_SSL") is not None:
        verify_ssl = _as_bool(
            os.environ.get("PROMETHEUS_VERIFY_SSL"),
            "PROMETHEUS_VERIFY_SSL",
            verify_ssl,
        )

    username = os.environ.get("PROMETHEUS_USERNAME")
    if username is None:
        username = _as_str(raw.get("PROMETHEUS_USERNAME"), "PROMETHEUS_USERNAME", "")
    password = os.environ.get("PROMETHEUS_PASSWORD")
    if password is None:
        password = _as_str(raw.get("PROMETHEUS_PASSWORD"), "PROMETHEUS_PASSWORD", "")

    cache_ttl = _as_int(raw.get("CACHE_TTL_SECONDS"), "CACHE_TTL_SECONDS", 30)
    if not 1 <= cache_ttl <= 3600:
        raise ConfigError("CACHE_TTL_SECONDS 必须在 1~3600 之间。")

    max_range_hours = _as_int(raw.get("MAX_RANGE_HOURS"), "MAX_RANGE_HOURS", 8760)
    if not 1 <= max_range_hours <= 8760:
        raise ConfigError("MAX_RANGE_HOURS 必须在 1~8760 之间。")

    default_retention_days = _as_int(
        raw.get("DEFAULT_RETENTION_DAYS"), "DEFAULT_RETENTION_DAYS", 30
    )
    if not 1 <= default_retention_days <= 3650:
        raise ConfigError("DEFAULT_RETENTION_DAYS 必须在 1~3650 之间。")

    query_cfg = _as_mapping(raw.get("QUERY"), "QUERY")
    cpu_rate_window = _require_duration(
        _as_str(query_cfg.get("CPU_RATE_WINDOW"), "QUERY.CPU_RATE_WINDOW", "2m").strip(),
        "QUERY.CPU_RATE_WINDOW",
    )
    detail_max_points = _as_int(
        query_cfg.get("DETAIL_MAX_POINTS"), "QUERY.DETAIL_MAX_POINTS", 1200
    )
    detail_step_min = _as_int(
        query_cfg.get("DETAIL_STEP_MIN_SECONDS"),
        "QUERY.DETAIL_STEP_MIN_SECONDS",
        15,
    )
    detail_step_max = _as_int(
        query_cfg.get("DETAIL_STEP_MAX_SECONDS"),
        "QUERY.DETAIL_STEP_MAX_SECONDS",
        300,
    )
    detail_cache_ttl = _as_int(
        query_cfg.get("DETAIL_CACHE_TTL_SECONDS"),
        "QUERY.DETAIL_CACHE_TTL_SECONDS",
        600,
    )
    if not 100 <= detail_max_points <= 10000:
        raise ConfigError("QUERY.DETAIL_MAX_POINTS 必须在 100~10000 之间。")
    if detail_step_min < 5:
        raise ConfigError("QUERY.DETAIL_STEP_MIN_SECONDS 不能小于 5。")
    if detail_step_max < detail_step_min:
        raise ConfigError("QUERY.DETAIL_STEP_MAX_SECONDS 不能小于 MIN_SECONDS。")
    if not 60 <= detail_cache_ttl <= 86400:
        raise ConfigError("QUERY.DETAIL_CACHE_TTL_SECONDS 必须在 60~86400 之间。")

    metrics_cfg = _as_mapping(raw.get("METRICS"), "METRICS")
    cpu_usage_metric = _require_metric(
        _as_str(
            metrics_cfg.get("CPU_USAGE"),
            "METRICS.CPU_USAGE",
            "container_cpu_usage_seconds_total",
        ),
        "METRICS.CPU_USAGE",
    )
    memory_usage_metric = _require_metric(
        _as_str(
            metrics_cfg.get("MEMORY_USAGE"),
            "METRICS.MEMORY_USAGE",
            "container_memory_working_set_bytes",
        ),
        "METRICS.MEMORY_USAGE",
    )
    k8s_cfg = _as_mapping(raw.get("K8S_WATCH"), "K8S_WATCH")
    k8s_in_cluster = _as_bool(
        k8s_cfg.get("IN_CLUSTER"), "K8S_WATCH.IN_CLUSTER", True
    )
    kubeconfig = os.environ.get("KUBECONFIG") or _as_str(
        k8s_cfg.get("KUBECONFIG"), "K8S_WATCH.KUBECONFIG", ""
    )
    namespaces = _as_list(k8s_cfg.get("NAMESPACES"), "K8S_WATCH.NAMESPACES")
    label_selector = _as_str(
        k8s_cfg.get("LABEL_SELECTOR"), "K8S_WATCH.LABEL_SELECTOR", ""
    ).strip()
    pipeline_label = _as_str(
        k8s_cfg.get("PIPELINE_LABEL"), "K8S_WATCH.PIPELINE_LABEL", "pipeline"
    ).strip()
    if pipeline_label and not _K8S_LABEL_KEY_RE.fullmatch(pipeline_label):
        raise ConfigError(
            "K8S_WATCH.PIPELINE_LABEL 不是合法的 Kubernetes label key。"
        )
    build_id_label = _as_str(
        k8s_cfg.get("BUILD_ID_LABEL"),
        "K8S_WATCH.BUILD_ID_LABEL",
        "build_id",
    ).strip()
    if build_id_label and not _K8S_LABEL_KEY_RE.fullmatch(build_id_label):
        raise ConfigError(
            "K8S_WATCH.BUILD_ID_LABEL 不是合法的 Kubernetes label key。"
        )

    resync_seconds = _as_int(
        k8s_cfg.get("RESYNC_SECONDS"), "K8S_WATCH.RESYNC_SECONDS", 120
    )
    reconnect_seconds = _as_int(
        k8s_cfg.get("RECONNECT_SECONDS"), "K8S_WATCH.RECONNECT_SECONDS", 5
    )
    sample_interval = _as_int(
        k8s_cfg.get("SAMPLE_INTERVAL_SECONDS"),
        "K8S_WATCH.SAMPLE_INTERVAL_SECONDS",
        60,
    )
    collection_delay = _as_int(
        k8s_cfg.get("COLLECTION_DELAY_SECONDS"),
        "K8S_WATCH.COLLECTION_DELAY_SECONDS",
        30,
    )
    collection_end_pad = _as_int(
        k8s_cfg.get("COLLECTION_END_PAD_SECONDS"),
        "K8S_WATCH.COLLECTION_END_PAD_SECONDS",
        120,
    )
    collection_retry = _as_int(
        k8s_cfg.get("COLLECTION_RETRY_SECONDS"),
        "K8S_WATCH.COLLECTION_RETRY_SECONDS",
        60,
    )
    collection_max_attempts = _as_int(
        k8s_cfg.get("COLLECTION_MAX_ATTEMPTS"),
        "K8S_WATCH.COLLECTION_MAX_ATTEMPTS",
        20,
    )
    collection_batch_size = _as_int(
        k8s_cfg.get("COLLECTION_BATCH_SIZE"),
        "K8S_WATCH.COLLECTION_BATCH_SIZE",
        10,
    )
    metrics_step = _as_int(
        k8s_cfg.get("METRICS_STEP_SECONDS"),
        "K8S_WATCH.METRICS_STEP_SECONDS",
        30,
    )
    metrics_max_points = _as_int(
        k8s_cfg.get("METRICS_MAX_POINTS"),
        "K8S_WATCH.METRICS_MAX_POINTS",
        1200,
    )
    cleanup_interval = _as_int(
        k8s_cfg.get("CLEANUP_INTERVAL_SECONDS"),
        "K8S_WATCH.CLEANUP_INTERVAL_SECONDS",
        3600,
    )

    watermark_cfg = _as_mapping(raw.get("CLUSTER_WATERMARK"), "CLUSTER_WATERMARK")
    watermark_step = _as_int(
        watermark_cfg.get("STEP_SECONDS"),
        "CLUSTER_WATERMARK.STEP_SECONDS",
        300,
    )
    watermark_alert_interval = _as_int(
        watermark_cfg.get("ALERT_INTERVAL_SECONDS"),
        "CLUSTER_WATERMARK.ALERT_INTERVAL_SECONDS",
        300,
    )
    watermark_alert_timeout = _as_int(
        watermark_cfg.get("ALERT_TIMEOUT_SECONDS"),
        "CLUSTER_WATERMARK.ALERT_TIMEOUT_SECONDS",
        10,
    )
    watermark_snapshot_enabled = _as_bool(
        watermark_cfg.get("DAILY_SNAPSHOT"),
        "CLUSTER_WATERMARK.DAILY_SNAPSHOT",
        True,
    )
    watermark_snapshot_interval = _as_int(
        watermark_cfg.get("SNAPSHOT_CHECK_INTERVAL_SECONDS"),
        "CLUSTER_WATERMARK.SNAPSHOT_CHECK_INTERVAL_SECONDS",
        60,
    )
    watermark_snapshot_backfill_days = _as_int(
        watermark_cfg.get("SNAPSHOT_BACKFILL_DAYS"),
        "CLUSTER_WATERMARK.SNAPSHOT_BACKFILL_DAYS",
        2,
    )
    capacity_cfg = _as_mapping(raw.get("CAPACITY"), "CAPACITY")
    capacity_history_days = _as_int(
        capacity_cfg.get("HISTORY_DAYS"), "CAPACITY.HISTORY_DAYS", 7
    )
    capacity_target_headroom_pct = _as_float(
        capacity_cfg.get("TARGET_HEADROOM_PCT"),
        "CAPACITY.TARGET_HEADROOM_PCT",
        25.0,
    )
    capacity_node_cpu_cores = _as_float(
        capacity_cfg.get("NODE_CPU_CORES"), "CAPACITY.NODE_CPU_CORES", 4.0
    )
    capacity_node_memory_gib = _as_float(
        capacity_cfg.get("NODE_MEMORY_GIB"), "CAPACITY.NODE_MEMORY_GIB", 8.0
    )
    capacity_node_max_pods = _as_int(
        capacity_cfg.get("NODE_MAX_PODS"), "CAPACITY.NODE_MAX_PODS", 30
    )
    capacity_az_count = _as_int(
        capacity_cfg.get("AZ_COUNT"), "CAPACITY.AZ_COUNT", 3
    )
    capacity_allocatable_ratio = _as_float(
        capacity_cfg.get("ALLOCATABLE_RATIO"),
        "CAPACITY.ALLOCATABLE_RATIO",
        0.9,
    )
    llm_cfg = _as_mapping(raw.get("LLM"), "LLM")
    llm_default_provider = (
        os.environ.get("LLM_PROVIDER")
        or _as_str(
            llm_cfg.get("DEFAULT_PROVIDER"),
            "LLM.DEFAULT_PROVIDER",
            "deepseek",
        )
    ).strip().lower()
    deepseek_cfg = _as_mapping(
        llm_cfg.get("DEEPSEEK"), "LLM.DEEPSEEK"
    )
    qwen_cfg = _as_mapping(llm_cfg.get("QWEN"), "LLM.QWEN")
    llm_deepseek_base_url = (
        os.environ.get("LLM_BASE_URL")
        or _as_str(
            deepseek_cfg.get("BASE_URL"),
            "LLM.DEEPSEEK.BASE_URL",
            "https://api.deepseek.com",
        )
    ).strip()
    llm_deepseek_model = (
        os.environ.get("LLM_MODEL")
        or _as_str(
            deepseek_cfg.get("MODEL"),
            "LLM.DEEPSEEK.MODEL",
            "deepseek-chat",
        )
    ).strip()
    llm_deepseek_timeout = _as_int(
        os.environ.get("LLM_TIMEOUT")
        or deepseek_cfg.get("TIMEOUT_SECONDS"),
        "LLM.DEEPSEEK.TIMEOUT_SECONDS",
        30,
    )
    llm_qwen_base_url = (
        os.environ.get("QWEN_BASE_URL")
        or _as_str(
            qwen_cfg.get("BASE_URL"),
            "LLM.QWEN.BASE_URL",
            "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1",
        )
    ).strip()
    llm_qwen_model = (
        os.environ.get("QWEN_MODEL")
        or _as_str(
            qwen_cfg.get("MODEL"),
            "LLM.QWEN.MODEL",
            "qwen3.6-flash",
        )
    ).strip()
    llm_qwen_timeout = _as_int(
        os.environ.get("QWEN_TIMEOUT")
        or qwen_cfg.get("TIMEOUT_SECONDS"),
        "LLM.QWEN.TIMEOUT_SECONDS",
        60,
    )
    llm_max_tokens = _as_int(
        llm_cfg.get("MAX_TOKENS"), "LLM.MAX_TOKENS", 2000
    )
    llm_allow_private = _as_bool(
        llm_cfg.get("ALLOW_PRIVATE"), "LLM.ALLOW_PRIVATE", True
    )
    if llm_default_provider not in {"deepseek", "qwen"}:
        raise ConfigError("LLM.DEFAULT_PROVIDER 必须是 deepseek 或 qwen。")
    if not llm_deepseek_base_url:
        raise ConfigError("LLM.DEEPSEEK.BASE_URL 不能为空。")
    if not llm_qwen_base_url:
        raise ConfigError("LLM.QWEN.BASE_URL 不能为空。")
    if not llm_deepseek_model:
        raise ConfigError("LLM.DEEPSEEK.MODEL 不能为空。")
    if not llm_qwen_model:
        raise ConfigError("LLM.QWEN.MODEL 不能为空。")
    recording_cfg = _as_mapping(
        watermark_cfg.get("RECORDING_RULES"), "CLUSTER_WATERMARK.RECORDING_RULES"
    )
    recording_enabled = _as_bool(
        recording_cfg.get("ENABLED"),
        "CLUSTER_WATERMARK.RECORDING_RULES.ENABLED",
        False,
    )
    recording_cpu_all = _require_metric(
        _as_str(
            recording_cfg.get("CPU_ALL"),
            "CLUSTER_WATERMARK.RECORDING_RULES.CPU_ALL",
            "ci:cluster_pod_requests:cpu_ratio_all",
        ),
        "CLUSTER_WATERMARK.RECORDING_RULES.CPU_ALL",
    )
    recording_memory_all = _require_metric(
        _as_str(
            recording_cfg.get("MEMORY_ALL"),
            "CLUSTER_WATERMARK.RECORDING_RULES.MEMORY_ALL",
            "ci:cluster_pod_requests:memory_ratio_all",
        ),
        "CLUSTER_WATERMARK.RECORDING_RULES.MEMORY_ALL",
    )
    recording_cpu_running = _require_metric(
        _as_str(
            recording_cfg.get("CPU_RUNNING"),
            "CLUSTER_WATERMARK.RECORDING_RULES.CPU_RUNNING",
            "ci:cluster_pod_requests:cpu_ratio_running",
        ),
        "CLUSTER_WATERMARK.RECORDING_RULES.CPU_RUNNING",
    )
    recording_memory_running = _require_metric(
        _as_str(
            recording_cfg.get("MEMORY_RUNNING"),
            "CLUSTER_WATERMARK.RECORDING_RULES.MEMORY_RUNNING",
            "ci:cluster_pod_requests:memory_ratio_running",
        ),
        "CLUSTER_WATERMARK.RECORDING_RULES.MEMORY_RUNNING",
    )
    recording_fallback = _as_bool(
        recording_cfg.get("FALLBACK_TO_RAW_KSM"),
        "CLUSTER_WATERMARK.RECORDING_RULES.FALLBACK_TO_RAW_KSM",
        True,
    )

    agent_cfg = _as_mapping(raw.get("AGENT"), "AGENT")
    lease_seconds = _as_int(
        agent_cfg.get("LEADER_LEASE_SECONDS"), "AGENT.LEADER_LEASE_SECONDS", 60
    )
    heartbeat_seconds = _as_int(
        agent_cfg.get("HEARTBEAT_INTERVAL_SECONDS"),
        "AGENT.HEARTBEAT_INTERVAL_SECONDS",
        15,
    )
    leader_retry_seconds = _as_int(
        agent_cfg.get("LEADER_RETRY_SECONDS"), "AGENT.LEADER_RETRY_SECONDS", 15
    )

    security_cfg = _as_mapping(raw.get("SECURITY"), "SECURITY")
    allowed_hosts_raw = os.environ.get("WEBHOOK_ALLOWED_HOSTS")
    if allowed_hosts_raw is None:
        allowed_hosts = _as_list(
            security_cfg.get("WEBHOOK_ALLOWED_HOSTS"),
            "SECURITY.WEBHOOK_ALLOWED_HOSTS",
        )
    else:
        allowed_hosts = _as_list(allowed_hosts_raw, "WEBHOOK_ALLOWED_HOSTS")
    allow_private = _as_bool(
        os.environ.get("WEBHOOK_ALLOW_PRIVATE")
        if os.environ.get("WEBHOOK_ALLOW_PRIVATE") is not None
        else security_cfg.get("WEBHOOK_ALLOW_PRIVATE"),
        "SECURITY.WEBHOOK_ALLOW_PRIVATE",
        False,
    )

    if resync_seconds < 15:
        raise ConfigError("K8S_WATCH.RESYNC_SECONDS 不能小于 15。")
    if reconnect_seconds < 1:
        raise ConfigError("K8S_WATCH.RECONNECT_SECONDS 不能小于 1。")
    if sample_interval < 10:
        raise ConfigError("K8S_WATCH.SAMPLE_INTERVAL_SECONDS 不能小于 10。")
    if not 0 <= collection_delay <= 3600:
        raise ConfigError("K8S_WATCH.COLLECTION_DELAY_SECONDS 必须在 0~3600 之间。")
    if not 0 <= collection_end_pad <= 3600:
        raise ConfigError("K8S_WATCH.COLLECTION_END_PAD_SECONDS 必须在 0~3600 之间。")
    if not 5 <= collection_retry <= 86400:
        raise ConfigError("K8S_WATCH.COLLECTION_RETRY_SECONDS 必须在 5~86400 之间。")
    if not 1 <= collection_max_attempts <= 100:
        raise ConfigError("K8S_WATCH.COLLECTION_MAX_ATTEMPTS 必须在 1~100 之间。")
    if not 1 <= collection_batch_size <= 100:
        raise ConfigError("K8S_WATCH.COLLECTION_BATCH_SIZE 必须在 1~100 之间。")
    if not 5 <= metrics_step <= 3600:
        raise ConfigError("K8S_WATCH.METRICS_STEP_SECONDS 必须在 5~3600 之间。")
    if not 100 <= metrics_max_points <= 20000:
        raise ConfigError("K8S_WATCH.METRICS_MAX_POINTS 必须在 100~20000 之间。")
    if cleanup_interval < 60:
        raise ConfigError("K8S_WATCH.CLEANUP_INTERVAL_SECONDS 不能小于 60。")
    if not 60 <= watermark_step <= 3600:
        raise ConfigError("CLUSTER_WATERMARK.STEP_SECONDS 必须在 60~3600 之间。")
    if not 30 <= watermark_alert_interval <= 86400:
        raise ConfigError(
            "CLUSTER_WATERMARK.ALERT_INTERVAL_SECONDS 必须在 30~86400 之间。"
        )
    if not 1 <= watermark_alert_timeout <= 60:
        raise ConfigError(
            "CLUSTER_WATERMARK.ALERT_TIMEOUT_SECONDS 必须在 1~60 之间。"
        )
    if not 30 <= watermark_snapshot_interval <= 3600:
        raise ConfigError(
            "CLUSTER_WATERMARK.SNAPSHOT_CHECK_INTERVAL_SECONDS 必须在 30~3600 之间。"
        )
    if not 1 <= watermark_snapshot_backfill_days <= 30:
        raise ConfigError(
            "CLUSTER_WATERMARK.SNAPSHOT_BACKFILL_DAYS 必须在 1~30 之间。"
        )
    if not 1 <= capacity_history_days <= 90:
        raise ConfigError("CAPACITY.HISTORY_DAYS 必须在 1~90 之间。")
    if not 5 <= capacity_target_headroom_pct <= 50:
        raise ConfigError("CAPACITY.TARGET_HEADROOM_PCT 必须在 5~50 之间。")
    if not 0.5 <= capacity_node_cpu_cores <= 128:
        raise ConfigError("CAPACITY.NODE_CPU_CORES 必须在 0.5~128 之间。")
    if not 1 <= capacity_node_memory_gib <= 2048:
        raise ConfigError("CAPACITY.NODE_MEMORY_GIB 必须在 1~2048 之间。")
    if not 1 <= capacity_node_max_pods <= 500:
        raise ConfigError("CAPACITY.NODE_MAX_PODS 必须在 1~500 之间。")
    if not 1 <= capacity_az_count <= 10:
        raise ConfigError("CAPACITY.AZ_COUNT 必须在 1~10 之间。")
    if not 0.5 <= capacity_allocatable_ratio <= 1.0:
        raise ConfigError("CAPACITY.ALLOCATABLE_RATIO 必须在 0.5~1.0 之间。")
    if not 5 <= llm_deepseek_timeout <= 300:
        raise ConfigError("LLM.DEEPSEEK.TIMEOUT_SECONDS 必须在 5~300 之间。")
    if not 5 <= llm_qwen_timeout <= 300:
        raise ConfigError("LLM.QWEN.TIMEOUT_SECONDS 必须在 5~300 之间。")
    if not 256 <= llm_max_tokens <= 8192:
        raise ConfigError("LLM.MAX_TOKENS 必须在 256~8192 之间。")
    if not 30 <= lease_seconds <= 600:
        raise ConfigError("AGENT.LEADER_LEASE_SECONDS 必须在 30~600 之间。")
    if not 5 <= heartbeat_seconds < lease_seconds:
        raise ConfigError(
            "AGENT.HEARTBEAT_INTERVAL_SECONDS 必须 >=5 且小于 LEADER_LEASE_SECONDS。"
        )
    if not 5 <= leader_retry_seconds <= 300:
        raise ConfigError("AGENT.LEADER_RETRY_SECONDS 必须在 5~300 之间。")

    return DashboardConfig(
        prometheus_url=prom_url,
        prometheus_timeout_seconds=timeout,
        prometheus_verify_ssl=verify_ssl,
        prometheus_username=username.strip(),
        prometheus_password=password,
        prometheus_extra_matcher="",
        cache_ttl_seconds=cache_ttl,
        detail_cache_ttl_seconds=detail_cache_ttl,
        max_range_hours=max_range_hours,
        default_retention_days=default_retention_days,
        cpu_rate_window=cpu_rate_window,
        detail_max_points=detail_max_points,
        detail_step_min_seconds=detail_step_min,
        detail_step_max_seconds=detail_step_max,
        cpu_usage_metric=cpu_usage_metric,
        memory_usage_metric=memory_usage_metric,
        k8s_in_cluster=k8s_in_cluster,
        k8s_kubeconfig=kubeconfig,
        k8s_namespaces=namespaces,
        k8s_label_selector=label_selector,
        k8s_pipeline_label=pipeline_label,
        k8s_build_id_label=build_id_label,
        k8s_resync_seconds=resync_seconds,
        k8s_reconnect_seconds=reconnect_seconds,
        running_sample_interval_seconds=sample_interval,
        collection_delay_seconds=collection_delay,
        collection_end_pad_seconds=collection_end_pad,
        collection_retry_seconds=collection_retry,
        collection_max_attempts=collection_max_attempts,
        collection_batch_size=collection_batch_size,
        collection_metrics_step_seconds=metrics_step,
        collection_metrics_max_points=metrics_max_points,
        cleanup_interval_seconds=cleanup_interval,
        watermark_step_seconds=watermark_step,
        watermark_alert_interval_seconds=watermark_alert_interval,
        watermark_alert_timeout_seconds=watermark_alert_timeout,
        watermark_snapshot_enabled=watermark_snapshot_enabled,
        watermark_snapshot_check_interval_seconds=watermark_snapshot_interval,
        watermark_snapshot_backfill_days=watermark_snapshot_backfill_days,
        capacity_history_days=capacity_history_days,
        capacity_target_headroom_pct=capacity_target_headroom_pct,
        capacity_node_cpu_cores=capacity_node_cpu_cores,
        capacity_node_memory_gib=capacity_node_memory_gib,
        capacity_node_max_pods=capacity_node_max_pods,
        capacity_az_count=capacity_az_count,
        capacity_allocatable_ratio=capacity_allocatable_ratio,
        llm_default_provider=llm_default_provider,
        llm_deepseek_base_url=llm_deepseek_base_url,
        llm_deepseek_model=llm_deepseek_model,
        llm_deepseek_timeout_seconds=llm_deepseek_timeout,
        llm_qwen_base_url=llm_qwen_base_url,
        llm_qwen_model=llm_qwen_model,
        llm_qwen_timeout_seconds=llm_qwen_timeout,
        llm_max_tokens=llm_max_tokens,
        llm_allow_private=llm_allow_private,
        agent_lease_seconds=lease_seconds,
        agent_heartbeat_interval_seconds=heartbeat_seconds,
        agent_leader_retry_seconds=leader_retry_seconds,
        webhook_allowed_hosts=allowed_hosts,
        webhook_allow_private=allow_private,
        watermark_recording_enabled=recording_enabled,
        watermark_recording_cpu_all=recording_cpu_all,
        watermark_recording_memory_all=recording_memory_all,
        watermark_recording_cpu_running=recording_cpu_running,
        watermark_recording_memory_running=recording_memory_running,
        watermark_recording_fallback=recording_fallback,
        config_path=str(path),
    )
