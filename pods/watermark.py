"""Cluster scheduling watermark and webhook alerting."""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import date, datetime, time, timedelta
from statistics import mean
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.db import IntegrityError
from django.utils import timezone

from .agent_health import get_agent_status
from .cluster_runtime import cluster_prometheus_config
from .config import DashboardConfig, load_config
from .exceptions import AppError, UpstreamDataError
from .metrics import finite_float, parse_matrix_points
from .models import (
    AlertSetting,
    Cluster,
    DEFAULT_ALERT_MESSAGE_TEMPLATE,
    WatermarkSample,
    WatermarkSnapshot,
)
from .prometheus import PrometheusClient
from .webhook_security import validate_webhook_url

logger = logging.getLogger(__name__)

_SNAPSHOT_FAILURE_COOLDOWN_SECONDS = 600
_snapshot_failures: dict[tuple[int, str], float] = {}
_SAMPLE_FAILURE_COOLDOWN_SECONDS = 60
_sample_failures: dict[int, float] = {}

ALL_PHASE_SELECTOR = 'phase=~"Pending|Running"'

WATERMARK_SAMPLE_MIN_SECONDS = 60
WATERMARK_SAMPLE_DEFAULT_SECONDS = 600
WATERMARK_SAMPLE_MAX_SECONDS = 86400
MAX_WATERMARK_RANGE_DAYS = 90


def _phase_filter(phase_selector: str) -> str:
    return f'(kube_pod_status_phase{{{phase_selector}}} == 1)'


def _with_matcher(metric: str, extra_matcher: str) -> str:
    if not extra_matcher:
        return metric
    return f"{metric}{{{extra_matcher}}}"


def _primary_requests_expr(
    resource: str,
    phase_selector: str,
    extra_matcher: str = "",
) -> str:
    request_metric = _with_matcher(
        "kube_pod_container_resource_requests",
        f'resource="{resource}"' + (f",{extra_matcher}" if extra_matcher else ""),
    )
    allocatable = _with_matcher(
        "kube_node_status_allocatable",
        f'resource="{resource}"' + (f",{extra_matcher}" if extra_matcher else ""),
    )
    return (
        f"(sum({request_metric} "
        f"and on (namespace, pod) {_phase_filter(phase_selector)}) "
        f"/ sum({allocatable})) * 100"
    )


def _fallback_requests_expr(
    resource: str,
    phase_selector: str,
    extra_matcher: str = "",
) -> str:
    if resource == "cpu":
        metric = "kube_pod_container_resource_requests_cpu_cores"
        allocatable = "kube_node_status_allocatable_cpu_cores"
    else:
        metric = "kube_pod_container_resource_requests_memory_bytes"
        allocatable = "kube_node_status_allocatable_memory_bytes"
    return (
        f"(sum({_with_matcher(metric, extra_matcher)} and on (namespace, pod) "
        f"{_phase_filter(phase_selector)}) / "
        f"sum({_with_matcher(allocatable, extra_matcher)})) * 100"
    )
def _local_timezone():
    try:
        return ZoneInfo(settings.TIME_ZONE)
    except Exception:
        return timezone.get_current_timezone()


def watermark_date_range(date_raw: str | None) -> tuple[str, float, float, float]:
    """Return date, UTC start/end epochs and the local-zone now epoch."""
    local_tz = _local_timezone()
    today = datetime.now(local_tz).date()
    if date_raw:
        try:
            selected = date.fromisoformat(str(date_raw))
        except ValueError as exc:
            raise AppError("date 必须是 YYYY-MM-DD 格式。", code="invalid_date") from exc
    else:
        selected = today
    start_dt = datetime.combine(selected, time.min, tzinfo=local_tz)
    end_dt = datetime.combine(selected + timedelta(days=1), time.min, tzinfo=local_tz)
    now_ts = timezone.now().timestamp()
    return selected.isoformat(), start_dt.timestamp(), end_dt.timestamp(), now_ts


def _query_range_expr(
    client: PrometheusClient,
    expression: str,
    start: float,
    end: float,
    step: int,
) -> list[list[float]]:
    return parse_matrix_points(
        client.query_range(expression, start, end, step),
        decimals=3,
    )


def _query_raw_watermark_series(
    client: PrometheusClient,
    config: DashboardConfig,
    start: float,
    end: float,
    step: int,
) -> tuple[list[list[float]], list[list[float]], str]:
    """Query raw KSM series for the all-Pod (Pending + Running) scope."""
    all_cpu = _query_range_expr(
        client,
        _primary_requests_expr("cpu", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher),
        start,
        end,
        step,
    )
    style = "new"
    if not all_cpu:
        all_cpu = _query_range_expr(
            client,
            _fallback_requests_expr("cpu", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher),
            start,
            end,
            step,
        )
        style = "legacy"
    all_memory = _query_range_expr(
        client,
        (
            _primary_requests_expr("memory", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher)
            if style == "new"
            else _fallback_requests_expr("memory", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher)
        ),
        start,
        end,
        step,
    )
    return all_cpu, all_memory, style


def _recording_metrics(config: DashboardConfig) -> dict[str, str]:
    return {
        "all_cpu": config.watermark_recording_cpu_all,
        "all_memory": config.watermark_recording_memory_all,
    }


def _query_watermark_series(
    client: PrometheusClient,
    config: DashboardConfig,
    start: float,
    end: float,
    step: int,
) -> tuple[list[list[float]], list[list[float]], str]:
    """Prefer recording rules, fall back to raw KSM when configured.

    Only the all-Pod scope (Pending + Running) is queried.
    """
    if not config.watermark_recording_enabled:
        return _query_raw_watermark_series(client, config, start, end, step)

    metrics = _recording_metrics(config)
    recorded = {
        key: _query_range_expr(
            client,
            _with_matcher(metric, config.prometheus_extra_matcher),
            start,
            end,
            step,
        )
        for key, metric in metrics.items()
    }
    used_recording = any(recorded.values())
    used_raw = False
    if config.watermark_recording_fallback and any(not points for points in recorded.values()):
        raw = _query_raw_watermark_series(client, config, start, end, step)
        raw_values = {
            "all_cpu": raw[0],
            "all_memory": raw[1],
        }
        for key, points in raw_values.items():
            if not recorded[key]:
                recorded[key] = points
                used_raw = used_raw or bool(points)
        if used_recording and used_raw:
            style = "recording+raw"
        elif used_recording:
            style = "recording"
        else:
            style = raw[2]
    else:
        style = "recording" if used_recording else "recording"

    return recorded["all_cpu"], recorded["all_memory"], style


def _query_current(
    client: PrometheusClient,
    config: DashboardConfig,
    at: float,
) -> tuple[float | None, float | None, str]:
    """Current all-Pod (Pending + Running) watermark used for alerts."""

    def first_value(result):
        for item in result or []:
            sample = item.get("value") if isinstance(item, dict) else None
            if isinstance(sample, list) and len(sample) >= 2:
                return finite_float(sample[1])
        return None

    if config.watermark_recording_enabled:
        cpu = first_value(
            client.query(
                _with_matcher(
                    config.watermark_recording_cpu_all,
                    config.prometheus_extra_matcher,
                ),
                at,
            )
        )
        memory = first_value(
            client.query(
                _with_matcher(
                    config.watermark_recording_memory_all,
                    config.prometheus_extra_matcher,
                ),
                at,
            )
        )
        used_recording = cpu is not None or memory is not None
        if config.watermark_recording_fallback and (cpu is None or memory is None):
            raw_cpu_result = client.query(
                _primary_requests_expr("cpu", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher), at
            )
            raw_style = "new"
            if not raw_cpu_result:
                raw_cpu_result = client.query(
                    _fallback_requests_expr("cpu", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher), at
                )
                raw_style = "legacy"
            raw_memory_result = client.query(
                (
                    _primary_requests_expr("memory", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher)
                    if raw_style == "new"
                    else _fallback_requests_expr("memory", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher)
                ),
                at,
            )
            if cpu is None:
                cpu = first_value(raw_cpu_result)
            if memory is None:
                memory = first_value(raw_memory_result)
            return cpu, memory, "recording+raw" if used_recording else raw_style
        return cpu, memory, "recording"

    cpu_result = client.query(
        _primary_requests_expr("cpu", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher), at
    )
    style = "new"
    if not cpu_result:
        cpu_result = client.query(
            _fallback_requests_expr("cpu", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher), at
        )
        style = "legacy"
    memory_result = client.query(
        (
            _primary_requests_expr("memory", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher)
            if style == "new"
            else _fallback_requests_expr("memory", ALL_PHASE_SELECTOR, config.prometheus_extra_matcher)
        ),
        at,
    )
    return first_value(cpu_result), first_value(memory_result), style


def _stats(points: list[list[float]]) -> dict:
    values = [float(point[1]) for point in points if len(point) >= 2]
    if not values:
        return {"peak": None, "avg": None, "latest": None, "points": 0}
    return {
        "peak": round(max(values), 2),
        "avg": round(mean(values), 2),
        "latest": round(values[-1], 2),
        "points": len(values),
    }


def _alert_payload(setting: AlertSetting) -> dict:
    return {
        "enabled": setting.enabled,
        "cpu_threshold_pct": setting.cpu_threshold_pct,
        "memory_threshold_pct": setting.memory_threshold_pct,
        "last_state": setting.last_state,
        "last_alert_at": setting.last_alert_at.isoformat() if setting.last_alert_at else None,
        "last_alert_metric": setting.last_alert_metric,
        "last_alert_value": setting.last_alert_value,
        "last_error": setting.last_error,
    }


def _local_today() -> date:
    return datetime.now(_local_timezone()).date()


def _build_watermark_payload(
    cluster: Cluster,
    date_value: str,
    start: float,
    end: float,
    now_ts: float,
    config: DashboardConfig | None = None,
) -> dict:
    """Query Prometheus and build the daily payload without saving it."""
    config = config or cluster_prometheus_config(load_config(), cluster)
    if start > now_ts:
        raise AppError("不能查询未来日期的水位。", code="invalid_date")
    query_end = min(end, now_ts)
    client = PrometheusClient(config)
    all_cpu, all_memory, style = _query_watermark_series(
        client,
        config,
        start,
        query_end,
        config.watermark_step_seconds,
    )
    if not all_cpu and not all_memory:
        raise UpstreamDataError(
            "未查询到集群调度水位指标。",
            detail=(
                "请确认 Prometheus 中存在 kube_pod_container_resource_requests "
                "和 kube_node_status_allocatable（或旧版 *_cpu_cores / *_memory_bytes）指标，"
                "并确认 Pod 状态指标 kube_pod_status_phase 可用。"
            ),
        )

    warnings: list[str] = []
    if not all_cpu:
        warnings.append("未查询到 CPU 全部 Pod 调度水位曲线。")
    if not all_memory:
        warnings.append("未查询到 Memory 全部 Pod 调度水位曲线。")
    return {
        "date": date_value,
        "range": {
            "start": int(start),
            "end": int(end),
            "duration_seconds": int(end - start),
            "step_seconds": config.watermark_step_seconds,
        },
        "series": {
            "all": {"cpu": all_cpu, "memory": all_memory},
        },
        "summary": {
            "all": {
                "cpu": _stats(all_cpu),
                "memory": _stats(all_memory),
            },
        },
        "metric_style": style,
        "warnings": warnings,
        "generated_at": int(now_ts),
    }


def save_watermark_snapshot(
    cluster: Cluster,
    date_value: str,
    payload: dict | None = None,
) -> WatermarkSnapshot:
    """Generate and persist one daily snapshot; idempotent per cluster/date."""
    selected = date.fromisoformat(date_value)
    snapshot = WatermarkSnapshot.objects.filter(
        cluster=cluster,
        date=selected,
    ).first()
    if snapshot is not None:
        return snapshot
    if payload is None:
        _, start, end, now_ts = watermark_date_range(date_value)
        payload = _build_watermark_payload(
            cluster,
            date_value,
            start,
            end,
            now_ts,
        )
    try:
        snapshot, _ = WatermarkSnapshot.objects.get_or_create(
            cluster=cluster,
            date=selected,
            defaults={"payload": payload},
        )
    except IntegrityError:
        snapshot = WatermarkSnapshot.objects.get(cluster=cluster, date=selected)
    return snapshot


def ensure_watermark_snapshots(
    config: DashboardConfig | None = None,
    backfill_days: int | None = None,
) -> dict[int, int]:
    """Ensure yesterday and recent days have snapshots for enabled clusters."""
    config = config or load_config()
    days = max(1, int(backfill_days or config.watermark_snapshot_backfill_days))
    today = _local_today()
    results: dict[int, int] = {}
    for cluster in Cluster.objects.filter(enabled=True).order_by("id"):
        created = 0
        for offset in range(1, days + 1):
            selected = today - timedelta(days=offset)
            date_value = selected.isoformat()
            if WatermarkSnapshot.objects.filter(
                cluster=cluster,
                date=selected,
            ).exists():
                continue
            failure_key = (cluster.id, date_value)
            last_failure = _snapshot_failures.get(failure_key)
            if (
                last_failure is not None
                and time.monotonic() - last_failure
                < _SNAPSHOT_FAILURE_COOLDOWN_SECONDS
            ):
                continue
            try:
                save_watermark_snapshot(cluster, date_value)
                _snapshot_failures.pop(failure_key, None)
                created += 1
                logger.info(
                    "Watermark snapshot created cluster=%s date=%s",
                    cluster.name,
                    date_value,
                )
            except Exception as exc:  # noqa: BLE001 - retry after cooldown
                _snapshot_failures[failure_key] = time.monotonic()
                logger.warning(
                    "Watermark snapshot failed cluster=%s date=%s: %s",
                    cluster.name,
                    date_value,
                    exc,
                )
        results[cluster.id] = created
    return results


def _sample_interval_seconds(cluster: Cluster) -> int:
    return max(
        WATERMARK_SAMPLE_MIN_SECONDS,
        int(
            cluster.watermark_sample_interval_seconds
            or WATERMARK_SAMPLE_DEFAULT_SECONDS
        ),
    )


def get_watermark_sample_settings(cluster: Cluster) -> dict:
    latest = (
        WatermarkSample.objects.filter(cluster=cluster)
        .order_by("-sampled_at")
        .only("sampled_at")
        .first()
    )
    interval = _sample_interval_seconds(cluster)
    return {
        "interval_seconds": interval,
        "interval_minutes": round(interval / 60.0, 2),
        "min_seconds": WATERMARK_SAMPLE_MIN_SECONDS,
        "max_seconds": WATERMARK_SAMPLE_MAX_SECONDS,
        "cpu_threshold_pct": cluster.watermark_cpu_threshold_pct,
        "memory_threshold_pct": cluster.watermark_memory_threshold_pct,
        "last_sampled_at": (
            latest.sampled_at.isoformat() if latest is not None else None
        ),
    }


def _optional_threshold(payload: dict, key: str, current):
    if key not in payload:
        return current
    raw = payload.get(key)
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise AppError(
            "图表阈值必须是数字。",
            code="invalid_watermark_threshold",
        ) from exc
    if not 0 <= value <= 1000:
        raise AppError(
            "图表阈值必须在 0~1000 之间。",
            code="invalid_watermark_threshold",
        )
    return round(value, 4)


def update_watermark_sample_settings(payload: dict, cluster: Cluster) -> dict:
    raw_seconds = payload.get("interval_seconds")
    raw_minutes = payload.get("interval_minutes")
    try:
        if raw_seconds is not None and raw_seconds != "":
            seconds = int(round(float(raw_seconds)))
        elif raw_minutes is not None and raw_minutes != "":
            seconds = int(round(float(raw_minutes) * 60))
        else:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise AppError(
            "采样周期必须是整数秒数或分钟数。",
            code="invalid_watermark_sample_interval",
        ) from exc
    if not WATERMARK_SAMPLE_MIN_SECONDS <= seconds <= WATERMARK_SAMPLE_MAX_SECONDS:
        raise AppError(
            f"采样周期必须在 {WATERMARK_SAMPLE_MIN_SECONDS}~"
            f"{WATERMARK_SAMPLE_MAX_SECONDS} 秒之间（最小 1 分钟）。",
            code="invalid_watermark_sample_interval",
        )
    cpu_threshold = _optional_threshold(
        payload, "cpu_threshold_pct", cluster.watermark_cpu_threshold_pct
    )
    memory_threshold = _optional_threshold(
        payload, "memory_threshold_pct", cluster.watermark_memory_threshold_pct
    )
    cluster.watermark_sample_interval_seconds = seconds
    cluster.watermark_cpu_threshold_pct = cpu_threshold
    cluster.watermark_memory_threshold_pct = memory_threshold
    cluster.save(
        update_fields=[
            "watermark_sample_interval_seconds",
            "watermark_cpu_threshold_pct",
            "watermark_memory_threshold_pct",
            "updated_at",
        ]
    )
    return get_watermark_sample_settings(cluster)


def sample_due_watermark_snapshots(
    config: DashboardConfig | None = None,
) -> dict[int, int]:
    """Store one all-Pod watermark point for each cluster whose period elapsed."""
    config = config or load_config()
    now = timezone.now()
    results: dict[int, int] = {}
    for cluster in Cluster.objects.filter(enabled=True).order_by("id"):
        interval = _sample_interval_seconds(cluster)
        latest = (
            WatermarkSample.objects.filter(cluster=cluster)
            .order_by("-sampled_at")
            .only("sampled_at")
            .first()
        )
        if latest is not None and (
            now - latest.sampled_at
        ).total_seconds() < interval:
            results[cluster.id] = 0
            continue
        last_failure = _sample_failures.get(cluster.id)
        if (
            last_failure is not None
            and time.monotonic() - last_failure
            < _SAMPLE_FAILURE_COOLDOWN_SECONDS
        ):
            results[cluster.id] = 0
            continue
        cluster_config = cluster_prometheus_config(config, cluster)
        client = PrometheusClient(cluster_config)
        try:
            cpu, memory, style = _query_current(
                client, cluster_config, now.timestamp()
            )
        except AppError as exc:
            _sample_failures[cluster.id] = time.monotonic()
            logger.warning(
                "Watermark sample failed cluster=%s: %s", cluster.name, exc.message
            )
            results[cluster.id] = 0
            continue
        except Exception:  # noqa: BLE001 - one cluster must not stop the rest
            _sample_failures[cluster.id] = time.monotonic()
            logger.exception("Watermark sample failed cluster=%s", cluster.name)
            results[cluster.id] = 0
            continue
        if cpu is None and memory is None:
            _sample_failures[cluster.id] = time.monotonic()
            logger.warning(
                "Watermark sample returned no data cluster=%s style=%s",
                cluster.name,
                style,
            )
            results[cluster.id] = 0
            continue
        WatermarkSample.objects.create(
            cluster=cluster,
            sampled_at=now,
            cpu_pct=round(cpu, 4) if cpu is not None else None,
            memory_pct=round(memory, 4) if memory is not None else None,
            metric_style=style[:32],
        )
        _sample_failures.pop(cluster.id, None)
        results[cluster.id] = 1
    return results


def _parse_iso_date(raw, label: str) -> date:
    try:
        return date.fromisoformat(str(raw))
    except (TypeError, ValueError) as exc:
        raise AppError(f"{label}必须是 YYYY-MM-DD 格式。", code="invalid_date") from exc


def _watermark_span(
    start_date_raw,
    end_date_raw,
    date_raw,
) -> tuple[date, date, datetime, datetime]:
    local_tz = _local_timezone()
    today = datetime.now(local_tz).date()
    if date_raw and not start_date_raw and not end_date_raw:
        start_date_raw = end_date_raw = date_raw
    start_raw = start_date_raw or end_date_raw
    end_raw = end_date_raw or start_date_raw
    if not start_raw and not end_raw:
        start_raw = end_raw = today.isoformat()
    start_date = _parse_iso_date(start_raw, "开始日期")
    end_date = _parse_iso_date(end_raw, "结束日期")
    if start_date > today or end_date > today:
        raise AppError("不能查询未来日期的水位。", code="invalid_date")
    if end_date < start_date:
        raise AppError("结束日期不能早于开始日期。", code="invalid_date")
    if (end_date - start_date).days + 1 > MAX_WATERMARK_RANGE_DAYS:
        raise AppError(
            f"水位日期范围最多支持 {MAX_WATERMARK_RANGE_DAYS} 天。",
            code="range_too_large",
        )
    start_dt = datetime.combine(start_date, time.min, tzinfo=local_tz)
    end_dt = datetime.combine(
        end_date + timedelta(days=1), time.min, tzinfo=local_tz
    )
    return start_date, end_date, start_dt, end_dt


def _sample_series(
    samples: list[WatermarkSample],
) -> tuple[list[list[float]], list[list[float]]]:
    cpu: list[list[float]] = []
    memory: list[list[float]] = []
    for sample in samples:
        ts = round(sample.sampled_at.timestamp(), 3)
        if sample.cpu_pct is not None:
            cpu.append([ts, round(sample.cpu_pct, 2)])
        if sample.memory_pct is not None:
            memory.append([ts, round(sample.memory_pct, 2)])
    return cpu, memory


def _watermark_envelope(cluster: Cluster, setting: AlertSetting) -> dict:
    interval = _sample_interval_seconds(cluster)
    return {
        "cluster": {
            "id": cluster.id,
            "name": cluster.name,
            "last_watch_at": (
                cluster.last_watch_at.isoformat()
                if cluster.last_watch_at
                else None
            ),
            "last_error": cluster.last_error,
        },
        "thresholds": {
            "cpu": cluster.watermark_cpu_threshold_pct,
            "memory": cluster.watermark_memory_threshold_pct,
        },
        "alert": _alert_payload(setting),
        "agent": get_agent_status(),
        "sample_interval_seconds": interval,
        "sample_interval_minutes": round(interval / 60.0, 2),
        "sample_settings": get_watermark_sample_settings(cluster),
        "generated_at": int(timezone.now().timestamp()),
        "data_source": "database",
    }


def _build_day_watermark_payload(
    cluster: Cluster,
    selected: date,
    start_dt: datetime,
    end_dt: datetime,
    now_ts: float,
) -> dict:
    samples = list(
        WatermarkSample.objects.filter(
            cluster=cluster,
            sampled_at__gte=start_dt,
            sampled_at__lt=end_dt,
        ).order_by("sampled_at")
    )
    cpu, memory = _sample_series(samples)
    range_end = (
        min(end_dt.timestamp(), now_ts)
        if selected == _local_today()
        else end_dt.timestamp()
    )
    warnings: list[str] = []
    if not samples:
        warnings.append(
            "该日期暂无周期采样数据。请确认 Agent 正在运行，且采样周期已到达。"
        )
        if WatermarkSnapshot.objects.filter(
            cluster=cluster, date=selected
        ).exists():
            warnings.append(
                "该日期只有旧版每日快照；单日曲线需要周期采样，"
                "可切换到日期范围查看日 Max / Avg。"
            )
    elif not cpu or not memory:
        warnings.append("该日期的采样数据缺少 CPU 或 Memory 指标。")
    last = samples[-1].sampled_at if samples else None
    return {
        "mode": "day",
        "date": selected.isoformat(),
        "start_date": selected.isoformat(),
        "end_date": selected.isoformat(),
        "range": {
            "start": int(start_dt.timestamp()),
            "end": int(range_end),
            "duration_seconds": int(max(0, range_end - start_dt.timestamp())),
        },
        "series": {"cpu": cpu, "memory": memory},
        "summary": {"cpu": _stats(cpu), "memory": _stats(memory)},
        "sample_count": len(samples),
        "last_sampled_at": last.isoformat() if last else None,
        "metric_style": samples[-1].metric_style if samples else "",
        "warnings": warnings,
    }


def _build_range_watermark_payload(
    cluster: Cluster,
    start_date: date,
    end_date: date,
    start_dt: datetime,
    end_dt: datetime,
    now_ts: float,
) -> dict:
    local_tz = _local_timezone()
    samples = list(
        WatermarkSample.objects.filter(
            cluster=cluster,
            sampled_at__gte=start_dt,
            sampled_at__lt=end_dt,
        ).order_by("sampled_at")
    )
    grouped: dict[date, list[WatermarkSample]] = {}
    for sample in samples:
        grouped.setdefault(
            sample.sampled_at.astimezone(local_tz).date(), []
        ).append(sample)
    snapshots = {
        snapshot.date: snapshot
        for snapshot in WatermarkSnapshot.objects.filter(
            cluster=cluster,
            date__gte=start_date,
            date__lte=end_date,
        )
    }

    rows: list[dict] = []
    series_max: dict[str, list[list[float]]] = {"cpu": [], "memory": []}
    series_avg: dict[str, list[list[float]]] = {"cpu": [], "memory": []}
    used_snapshot_days = 0
    for offset in range((end_date - start_date).days + 1):
        day = start_date + timedelta(days=offset)
        day_samples = grouped.get(day, [])
        cpu_values = [
            sample.cpu_pct
            for sample in day_samples
            if sample.cpu_pct is not None
        ]
        memory_values = [
            sample.memory_pct
            for sample in day_samples
            if sample.memory_pct is not None
        ]
        row = {
            "date": day.isoformat(),
            "cpu_max": round(max(cpu_values), 2) if cpu_values else None,
            "cpu_avg": round(mean(cpu_values), 2) if cpu_values else None,
            "memory_max": round(max(memory_values), 2) if memory_values else None,
            "memory_avg": (
                round(mean(memory_values), 2) if memory_values else None
            ),
            "sample_count": len(day_samples),
            "data_source": "samples" if day_samples else "none",
        }
        if not day_samples and day in snapshots:
            payload = snapshots[day].payload or {}
            all_summary = (payload.get("summary") or {}).get("all") or {}
            cpu_summary = all_summary.get("cpu") or {}
            memory_summary = all_summary.get("memory") or {}
            row["cpu_max"] = finite_float(cpu_summary.get("peak"))
            row["cpu_avg"] = finite_float(cpu_summary.get("avg"))
            row["memory_max"] = finite_float(memory_summary.get("peak"))
            row["memory_avg"] = finite_float(memory_summary.get("avg"))
            if any(
                row[key] is not None
                for key in ("cpu_max", "cpu_avg", "memory_max", "memory_avg")
            ):
                row["data_source"] = "daily-snapshot"
                used_snapshot_days += 1
        rows.append(row)
        point_dt = datetime.combine(day, time(12, 0), tzinfo=local_tz)
        point_ts = round(point_dt.timestamp(), 3)
        if day == _local_today():
            # The current day's aggregate point must not sit beyond the x-axis
            # end (now) when the page is opened before local noon.
            point_ts = round(min(point_dt.timestamp(), now_ts - 1), 3)
        if row["cpu_max"] is not None:
            series_max["cpu"].append([point_ts, row["cpu_max"]])
        if row["memory_max"] is not None:
            series_max["memory"].append([point_ts, row["memory_max"]])
        if row["cpu_avg"] is not None:
            series_avg["cpu"].append([point_ts, row["cpu_avg"]])
        if row["memory_avg"] is not None:
            series_avg["memory"].append([point_ts, row["memory_avg"]])

    def daily_summary(key: str) -> dict:
        cpu_values = [
            row[f"cpu_{key}"]
            for row in rows
            if row.get(f"cpu_{key}") is not None
        ]
        memory_values = [
            row[f"memory_{key}"]
            for row in rows
            if row.get(f"memory_{key}") is not None
        ]
        return {
            "cpu": {
                "peak": round(max(cpu_values), 2) if cpu_values else None,
                "avg": round(mean(cpu_values), 2) if cpu_values else None,
                "points": len(cpu_values),
            },
            "memory": {
                "peak": (
                    round(max(memory_values), 2) if memory_values else None
                ),
                "avg": (
                    round(mean(memory_values), 2) if memory_values else None
                ),
                "points": len(memory_values),
            },
        }

    range_end = (
        min(end_dt.timestamp(), now_ts)
        if end_date == _local_today()
        else end_dt.timestamp()
    )
    warnings: list[str] = []
    if not any(row["data_source"] != "none" for row in rows):
        warnings.append(
            "所选日期范围内暂无周期采样或每日快照数据。"
        )
    elif used_snapshot_days:
        warnings.append(
            f"{used_snapshot_days} 天没有周期采样，已使用旧版每日快照的"
            " 300s 曲线计算日 Max / Avg。"
        )
    last = samples[-1].sampled_at if samples else None
    return {
        "mode": "range",
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "range": {
            "start": int(start_dt.timestamp()),
            "end": int(range_end),
            "duration_seconds": int(
                max(0, range_end - start_dt.timestamp())
            ),
        },
        "days": rows,
        "series_max": series_max,
        "series_avg": series_avg,
        "summary": {
            "daily_max": daily_summary("max"),
            "daily_avg": daily_summary("avg"),
        },
        "sample_count": len(samples),
        "last_sampled_at": last.isoformat() if last else None,
        "metric_style": samples[-1].metric_style if samples else "",
        "warnings": warnings,
    }


def get_cluster_watermark(
    cluster: Cluster,
    *,
    start_date_raw=None,
    end_date_raw=None,
    date_raw=None,
) -> dict:
    """Build a DB-only single-day or multi-day watermark payload."""
    start_date, end_date, start_dt, end_dt = _watermark_span(
        start_date_raw,
        end_date_raw,
        date_raw,
    )
    now_ts = timezone.now().timestamp()
    if start_date == end_date:
        payload = _build_day_watermark_payload(
            cluster,
            start_date,
            start_dt,
            end_dt,
            now_ts,
        )
    else:
        payload = _build_range_watermark_payload(
            cluster,
            start_date,
            end_date,
            start_dt,
            end_dt,
            now_ts,
        )
    setting = AlertSetting.get_for_cluster(cluster)
    payload.update(_watermark_envelope(cluster, setting))
    return payload


def cleanup_watermark_snapshots(retention_days: int) -> int:
    local_tz = _local_timezone()
    cutoff = _local_today() - timedelta(days=max(1, int(retention_days)))
    deleted_snapshots, _ = WatermarkSnapshot.objects.filter(
        date__lt=cutoff
    ).delete()
    cutoff_dt = datetime.combine(cutoff, time.min, tzinfo=local_tz)
    deleted_samples, _ = WatermarkSample.objects.filter(
        sampled_at__lt=cutoff_dt
    ).delete()
    total = deleted_snapshots + deleted_samples
    if total:
        logger.info(
            "Watermark cleanup deleted snapshots=%s samples=%s older than %s",
            deleted_snapshots,
            deleted_samples,
            cutoff,
        )
    return total

def _render_template(
    template: str,
    *,
    content_type: str,
    cpu: float | None,
    memory: float | None,
    cpu_threshold: float | None,
    memory_threshold: float | None,
    triggered: str,
    at: datetime,
    triggered_value: float | None = None,
    triggered_metric: str | None = None,
) -> str:
    def number(value: float | None) -> str:
        if value is None:
            return "null" if content_type == AlertSetting.CONTENT_JSON else "N/A"
        return f"{value:.2f}"

    local = at.astimezone(_local_timezone())
    values = {
        "{time}": local.strftime("%Y-%m-%d %H:%M:%S"),
        "{date}": local.strftime("%Y-%m-%d"),
        "{cpu}": number(cpu),
        "{memory}": number(memory),
        "{cpu_threshold}": number(cpu_threshold),
        "{memory_threshold}": number(memory_threshold),
        "{triggered}": triggered,
        "{metric}": triggered_metric or triggered,
        "{value}": number(
            triggered_value
            if triggered_value is not None
            else max(
                [
                    value
                    for value in (cpu, memory)
                    if value is not None
                ]
                or [0.0]
            )
        ),
    }
    rendered = template
    for placeholder, replacement in values.items():
        rendered = rendered.replace(placeholder, replacement)
    return rendered


def _serialize_alert_setting(setting: AlertSetting) -> dict:
    return {
        "enabled": setting.enabled,
        "cpu_threshold_pct": setting.cpu_threshold_pct,
        "memory_threshold_pct": setting.memory_threshold_pct,
        "webhook_url": setting.webhook_url,
        "message_template": setting.message_template,
        "content_type": setting.content_type,
        "repeat_interval_minutes": setting.repeat_interval_minutes,
        "last_state": setting.last_state,
        "last_alert_at": setting.last_alert_at.isoformat() if setting.last_alert_at else None,
        "last_alert_metric": setting.last_alert_metric,
        "last_alert_value": setting.last_alert_value,
        "last_error": setting.last_error,
        "updated_at": setting.updated_at.isoformat() if setting.updated_at else None,
    }


def get_alert_settings(cluster: Cluster) -> dict:
    return _serialize_alert_setting(AlertSetting.get_for_cluster(cluster))


def _optional_number(payload: dict, key: str, label: str) -> float | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{label}必须是数字。", code="invalid_alert_setting") from exc
    if not 0 <= number <= 1000:
        raise AppError(f"{label}必须在 0~1000 之间。", code="invalid_alert_setting")
    return round(number, 4)


def _bool(value, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    if value in (0, 1):
        return bool(value)
    raise AppError(f"{label}必须是布尔值。", code="invalid_alert_setting")


def update_alert_settings(payload: dict, cluster: Cluster) -> dict:
    config = load_config()
    setting = AlertSetting.get_for_cluster(cluster)
    enabled = _bool(payload.get("enabled", setting.enabled), "告警开关")
    cpu = _optional_number(payload, "cpu_threshold_pct", "CPU 阈值")
    memory = _optional_number(payload, "memory_threshold_pct", "Memory 阈值")
    if "cpu_threshold_pct" not in payload:
        cpu = setting.cpu_threshold_pct
    if "memory_threshold_pct" not in payload:
        memory = setting.memory_threshold_pct
    webhook_url = str(payload.get("webhook_url", setting.webhook_url) or "").strip()
    if webhook_url:
        valid, reason = validate_webhook_url(
            webhook_url,
            allowed_hosts=config.webhook_allowed_hosts,
            allow_private=config.webhook_allow_private,
            resolve=False,
        )
        if not valid:
            raise AppError(reason, code="invalid_alert_setting")
    content_type = str(
        payload.get("content_type", setting.content_type) or AlertSetting.CONTENT_JSON
    )
    if content_type not in {choice[0] for choice in AlertSetting.CONTENT_TYPE_CHOICES}:
        raise AppError("告警内容类型不合法。", code="invalid_alert_setting")
    template = str(payload.get("message_template", setting.message_template) or "")
    if not template.strip():
        template = DEFAULT_ALERT_MESSAGE_TEMPLATE
    if len(template) > 10000:
        raise AppError("告警消息模板不能超过 10000 个字符。", code="invalid_alert_setting")
    try:
        repeat = int(payload.get("repeat_interval_minutes", setting.repeat_interval_minutes))
    except (TypeError, ValueError) as exc:
        raise AppError("重复告警间隔必须是整数。", code="invalid_alert_setting") from exc
    if not 1 <= repeat <= 1440:
        raise AppError("重复告警间隔必须在 1~1440 分钟之间。", code="invalid_alert_setting")
    if enabled and not webhook_url:
        raise AppError("启用告警前必须配置 URL。", code="invalid_alert_setting")
    if enabled and cpu is None and memory is None:
        raise AppError(
            "启用告警前至少配置一个 CPU 或 Memory 阈值。",
            code="invalid_alert_setting",
        )
    if content_type == AlertSetting.CONTENT_JSON:
        rendered = _render_template(
            template,
            content_type=content_type,
            cpu=80.0,
            memory=80.0,
            cpu_threshold=cpu,
            memory_threshold=memory,
            triggered="cpu",
            at=timezone.now(),
        )
        try:
            json.loads(rendered)
        except ValueError as exc:
            raise AppError(
                "content-type 为 application/json 时，消息模板渲染后必须是合法 JSON。",
                code="invalid_alert_setting",
            ) from exc

    setting.enabled = enabled
    setting.cpu_threshold_pct = cpu
    setting.memory_threshold_pct = memory
    setting.webhook_url = webhook_url
    setting.content_type = content_type
    setting.message_template = template
    setting.repeat_interval_minutes = repeat
    setting.save()
    return _serialize_alert_setting(setting)


def check_cluster_alert(
    cluster: Cluster,
    config: DashboardConfig | None = None,
) -> dict:
    """Evaluate one cluster's current watermark and send its webhook if due."""
    setting = AlertSetting.get_for_cluster(cluster)
    if not setting.enabled or not setting.webhook_url:
        return {"checked": False, "reason": "disabled"}
    if setting.cpu_threshold_pct is None and setting.memory_threshold_pct is None:
        return {"checked": False, "reason": "no_threshold"}

    config = cluster_prometheus_config(config or load_config(), cluster)
    client = PrometheusClient(config)
    now = timezone.now()
    try:
        cpu, memory, style = _query_current(client, config, now.timestamp())
    except AppError as exc:
        logger.warning("Cluster %s watermark alert query failed: %s", cluster.name, exc.message)
        return {"checked": False, "reason": "query_failed", "error": exc.message}
    if cpu is None and memory is None:
        logger.warning("Cluster watermark alert query returned no data (style=%s)", style)
        return {"checked": False, "reason": "no_data"}

    triggered = []
    triggered_values = []
    if (
        setting.cpu_threshold_pct is not None
        and cpu is not None
        and cpu >= setting.cpu_threshold_pct
    ):
        triggered.append("cpu")
        triggered_values.append(cpu)
    if (
        setting.memory_threshold_pct is not None
        and memory is not None
        and memory >= setting.memory_threshold_pct
    ):
        triggered.append("memory")
        triggered_values.append(memory)
    triggered_text = ",".join(triggered)

    if not triggered:
        if setting.last_state != AlertSetting.STATE_NORMAL or setting.last_error:
            setting.last_state = AlertSetting.STATE_NORMAL
            setting.last_error = ""
            setting.save(update_fields=["last_state", "last_error", "updated_at"])
        return {
            "checked": True,
            "triggered": [],
            "cpu": cpu,
            "memory": memory,
            "state": "normal",
        }

    should_send = (
        setting.last_state != AlertSetting.STATE_ALARM
        or setting.last_alert_at is None
        or (now - setting.last_alert_at) >= timedelta(minutes=setting.repeat_interval_minutes)
    )
    if should_send:
        message = _render_template(
            setting.message_template,
            content_type=setting.content_type,
            cpu=cpu,
            memory=memory,
            cpu_threshold=setting.cpu_threshold_pct,
            memory_threshold=setting.memory_threshold_pct,
            triggered=triggered_text,
            at=now,
            triggered_value=max(triggered_values) if triggered_values else None,
            triggered_metric=triggered_text,
        )
        if setting.content_type == AlertSetting.CONTENT_JSON:
            try:
                json.loads(message)
            except ValueError:
                setting.last_error = "告警模板渲染后不是合法 JSON，未发送。"
                setting.save(update_fields=["last_error", "updated_at"])
                logger.error(setting.last_error)
                return {
                    "checked": True,
                    "triggered": triggered,
                    "state": "error",
                    "error": setting.last_error,
                }
        valid, reason = validate_webhook_url(
            setting.webhook_url,
            allowed_hosts=config.webhook_allowed_hosts,
            allow_private=config.webhook_allow_private,
            resolve=True,
        )
        if not valid:
            setting.last_error = reason[:2000]
            setting.save(update_fields=["last_error", "updated_at"])
            logger.warning("Webhook blocked by SSRF policy: %s", reason)
            return {
                "checked": True,
                "triggered": triggered,
                "state": "error",
                "error": setting.last_error,
            }

        headers = {
            "Content-Type": (
                "application/json"
                if setting.content_type == AlertSetting.CONTENT_JSON
                else "text/plain; charset=utf-8"
            ),
            "User-Agent": "ci-pod-dashboard/1.0",
        }
        try:
            response = requests.post(
                setting.webhook_url,
                data=message.encode("utf-8"),
                headers=headers,
                timeout=config.watermark_alert_timeout_seconds,
                allow_redirects=False,
            )
            if 300 <= response.status_code < 400:
                raise requests.RequestException(
                    f"Webhook 返回重定向 HTTP {response.status_code}，已拒绝"
                )
            response.raise_for_status()
        except requests.RequestException as exc:
            setting.last_error = f"告警发送失败：{exc}"[:2000]
            setting.save(update_fields=["last_error", "updated_at"])
            logger.warning(setting.last_error)
            return {
                "checked": True,
                "triggered": triggered,
                "state": "error",
                "error": setting.last_error,
            }

        setting.last_state = AlertSetting.STATE_ALARM
        setting.last_alert_at = now
        setting.last_alert_metric = triggered_text
        setting.last_alert_value = max(
            value
            for value in (cpu, memory)
            if value is not None
        )
        setting.last_error = ""
        setting.save(
            update_fields=[
                "last_state",
                "last_alert_at",
                "last_alert_metric",
                "last_alert_value",
                "last_error",
                "updated_at",
            ]
        )
        logger.warning(
            "Cluster watermark alert sent: cpu=%s memory=%s thresholds=%s/%s",
            cpu,
            memory,
            setting.cpu_threshold_pct,
            setting.memory_threshold_pct,
        )
    else:
        setting.last_state = AlertSetting.STATE_ALARM
        setting.last_alert_metric = triggered_text
        setting.last_alert_value = max(
            value for value in (cpu, memory) if value is not None
        )
        setting.save(
            update_fields=[
                "last_state",
                "last_alert_metric",
                "last_alert_value",
                "updated_at",
            ]
        )
    return {
        "checked": True,
        "triggered": triggered,
        "cpu": cpu,
        "memory": memory,
        "state": "alarm",
        "sent": should_send,
    }


def check_all_cluster_alerts(config: DashboardConfig | None = None) -> dict[int, dict]:
    """Evaluate alerts for every enabled cluster without cross-cluster impact."""
    results: dict[int, dict] = {}
    for cluster in Cluster.objects.filter(enabled=True).order_by("id"):
        try:
            results[cluster.id] = check_cluster_alert(cluster, config)
        except Exception as exc:  # noqa: BLE001 - one cluster must not stop the rest
            logger.exception("Cluster %s alert check failed", cluster.name)
            results[cluster.id] = {
                "checked": False,
                "reason": "exception",
                "error": str(exc),
            }
    return results
