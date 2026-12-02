"""Background Prometheus sampling and finalized-Pod collection."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from .classification import category_key, classify_pod, load_categories
from .cluster_runtime import cluster_prometheus_config
from .config import DashboardConfig
from .metrics import (
    clip_points,
    collection_step_for,
    cpu_usage_expr,
    max_point_value,
    memory_usage_expr,
    parse_matrix_points,
    parse_vector_map,
    percentile,
    usage_percent,
)
from .metrics import aggregate_cpu_usage_expr, aggregate_memory_usage_expr
from .models import CapacityAnalysis, DashboardSetting, PodRecord
from .prometheus import PrometheusClient
from .watermark import cleanup_watermark_snapshots

logger = logging.getLogger(__name__)


class CollectionRetryable(RuntimeError):
    pass


def _retry_delay(config: DashboardConfig, attempts: int) -> int:
    # Fixed base with a bounded exponential backoff.
    multiplier = min(8, max(1, 2 ** max(0, attempts - 1)))
    return min(3600, config.collection_retry_seconds * multiplier)


def reset_stale_collections(max_age_seconds: int = 900) -> int:
    """Recover records stuck in 'collecting' after an agent crash."""
    cutoff = timezone.now() - timedelta(seconds=max_age_seconds)
    updated = PodRecord.objects.filter(
        collection_status=PodRecord.COLLECTION_COLLECTING,
        collection_started_at__lt=cutoff,
    ).update(
        collection_status=PodRecord.COLLECTION_PENDING,
        collection_started_at=None,
        next_collection_at=timezone.now(),
    )
    if updated:
        logger.warning("Reset %s stale collecting Pod records", updated)
    return updated


def collect_finished_pod(record: PodRecord, config: DashboardConfig) -> None:
    """Fetch the full lifetime curve from Prometheus and persist the snapshot."""
    if record.status != PodRecord.STATUS_FINISHED:
        return

    end_dt = record.finished_at or record.last_seen_at
    start_dt = record.created_at
    if end_dt <= start_dt:
        end_dt = start_dt + timedelta(seconds=1)
    query_end = end_dt + timedelta(seconds=config.collection_end_pad_seconds)
    start_ts = start_dt.timestamp()
    end_ts = query_end.timestamp()
    step = collection_step_for(config, max(1.0, (query_end - start_dt).total_seconds()))

    config = cluster_prometheus_config(config, record.cluster)
    client = PrometheusClient(config)
    cpu_result = client.query_range(
        cpu_usage_expr(config, record.namespace, record.name),
        start_ts,
        end_ts,
        step,
    )
    memory_result = client.query_range(
        memory_usage_expr(config, record.namespace, record.name),
        start_ts,
        end_ts,
        step,
    )
    cpu_points = clip_points(
        parse_matrix_points(cpu_result, decimals=6), start_ts - 1, end_dt.timestamp() + 1
    )
    memory_points = clip_points(
        parse_matrix_points(memory_result, decimals=2), start_ts - 1, end_dt.timestamp() + 1
    )

    if not cpu_points and not memory_points:
        raise CollectionRetryable(
            f"Prometheus 暂无 {record.namespace}/{record.name} 的时序数据"
        )

    cpu_values = [float(point[1]) for point in cpu_points if len(point) >= 2]
    memory_values = [float(point[1]) for point in memory_points if len(point) >= 2]
    cpu_p95 = percentile(cpu_values, 95)
    cpu_p99 = percentile(cpu_values, 99)
    memory_p95 = percentile(memory_values, 95)
    memory_p99 = percentile(memory_values, 99)

    cpu_current_peak = max_point_value(cpu_points)
    memory_current_peak = max_point_value(memory_points)
    cpu_peak = (
        max(cpu_current_peak, record.cpu_peak_cores or 0.0)
        if cpu_current_peak is not None
        else record.cpu_peak_cores
    )
    memory_peak = (
        max(memory_current_peak, record.memory_peak_bytes or 0.0)
        if memory_current_peak is not None
        else record.memory_peak_bytes
    )

    cpu_pct = usage_percent(cpu_peak, record.cpu_limit_cores)
    memory_pct = usage_percent(memory_peak, record.memory_limit_bytes)
    category = classify_pod(cpu_pct, memory_pct, load_categories())
    category_value = category_key(category)

    warnings: list[str] = []
    if not cpu_points:
        warnings.append("未采集到 CPU 时序")
    if not memory_points:
        warnings.append("未采集到 Memory 时序")
    if not record.cpu_limit_cores:
        warnings.append("Pod spec 中没有 CPU limit")
    if not record.memory_limit_bytes:
        warnings.append("Pod spec 中没有 Memory limit")

    # The Watch normally provides Pending time. For records that predate the
    # lifecycle fields (or whose Watch never delivered PodScheduled), compute
    # it from the terminal time without inventing a termination reason.
    pending_seconds = record.pending_seconds
    if pending_seconds is None:
        if record.scheduled_at:
            pending_seconds = max(
                0.0,
                (record.scheduled_at - record.created_at).total_seconds(),
            )
        else:
            pending_seconds = max(
                0.0, (end_dt - record.created_at).total_seconds()
            )

    now = timezone.now()
    with transaction.atomic():
        record.cpu_peak_cores = (
            round(cpu_peak, 6) if cpu_peak is not None else None
        )
        record.memory_peak_bytes = int(memory_peak) if memory_peak is not None else None
        record.cpu_peak_pct = round(cpu_pct, 2) if cpu_pct is not None else None
        record.memory_peak_pct = round(memory_pct, 2) if memory_pct is not None else None
        record.cpu_p95_cores = round(cpu_p95, 6) if cpu_p95 is not None else None
        record.cpu_p99_cores = round(cpu_p99, 6) if cpu_p99 is not None else None
        record.memory_p95_bytes = int(round(memory_p95)) if memory_p95 is not None else None
        record.memory_p99_bytes = int(round(memory_p99)) if memory_p99 is not None else None
        record.cpu_sample_count = len(cpu_points)
        record.memory_sample_count = len(memory_points)
        record.pending_seconds = pending_seconds
        record.category = category_value
        record.collection_status = PodRecord.COLLECTION_COLLECTED
        record.collection_error = ""
        record.collection_warning = "；".join(warnings)
        record.collection_started_at = None
        record.collected_at = now
        record.next_collection_at = None
        record.last_sampled_at = now
        if cpu_points:
            record.last_cpu_cores = float(cpu_points[-1][1])
        if memory_points:
            record.last_memory_bytes = int(memory_points[-1][1])
        record.save(
            update_fields=[
                "cpu_peak_cores",
                "memory_peak_bytes",
                "cpu_peak_pct",
                "memory_peak_pct",
                "cpu_p95_cores",
                "cpu_p99_cores",
                "memory_p95_bytes",
                "memory_p99_bytes",
                "cpu_sample_count",
                "memory_sample_count",
                "pending_seconds",
                "category",
                "collection_status",
                "collection_error",
                "collection_warning",
                "collection_started_at",
                "collected_at",
                "next_collection_at",
                "last_sampled_at",
                "last_cpu_cores",
                "last_memory_bytes",
                "updated_at",
            ]
        )
    logger.info(
        "Collected %s/%s points=cpu:%s mem:%s category=%s",
        record.namespace,
        record.name,
        len(cpu_points),
        len(memory_points),
        category_value,
    )


def process_due_collections(config: DashboardConfig, *, limit: int | None = None) -> int:
    """Collect finished Pods whose retry/delay deadline has passed."""
    reset_stale_collections()
    now = timezone.now()
    limit = limit or config.collection_batch_size
    due = list(
        PodRecord.objects.filter(
            status=PodRecord.STATUS_FINISHED,
            collection_status__in=[
                PodRecord.COLLECTION_PENDING,
                PodRecord.COLLECTION_ERROR,
            ],
            collection_attempts__lt=config.collection_max_attempts,
        )
        .filter(Q(next_collection_at__lte=now) | Q(next_collection_at__isnull=True))
        .select_related("cluster")
        .order_by("next_collection_at", "created_at")[:limit]
    )

    collected = 0
    for record in due:
        close_old_connections()
        claimed = PodRecord.objects.filter(
            pk=record.pk,
            collection_status__in=[
                PodRecord.COLLECTION_PENDING,
                PodRecord.COLLECTION_ERROR,
            ],
        ).update(
            collection_status=PodRecord.COLLECTION_COLLECTING,
            collection_started_at=timezone.now(),
            collection_error="",
        )
        if not claimed:
            continue
        record.refresh_from_db()
        try:
            collect_finished_pod(record, config)
            collected += 1
        except Exception as exc:
            close_old_connections()
            record.refresh_from_db()
            record.collection_attempts += 1
            record.collection_started_at = None
            record.collection_error = str(exc)[:2000]
            if record.collection_attempts >= config.collection_max_attempts:
                record.collection_status = PodRecord.COLLECTION_ERROR
                record.next_collection_at = None
                logger.error(
                    "Collection permanently failed %s/%s after %s attempts: %s",
                    record.namespace,
                    record.name,
                    record.collection_attempts,
                    exc,
                )
            else:
                record.collection_status = PodRecord.COLLECTION_ERROR
                record.next_collection_at = timezone.now() + timedelta(
                    seconds=_retry_delay(config, record.collection_attempts)
                )
                logger.warning(
                    "Collection failed %s/%s attempt=%s: %s",
                    record.namespace,
                    record.name,
                    record.collection_attempts,
                    exc,
                )
            record.save(
                update_fields=[
                    "collection_attempts",
                    "collection_started_at",
                    "collection_error",
                    "collection_status",
                    "next_collection_at",
                    "updated_at",
                ]
            )
    return collected


def sample_running_pods(config: DashboardConfig) -> int:
    """Incrementally update running-Pod peaks with cheap instant queries.

    Records are grouped by cluster so each cluster uses its own Prometheus
    endpoint and optional cluster-label matcher. Final peaks are recalculated
    from the full range when the Pod ends.
    """
    close_old_connections()
    records = list(
        PodRecord.objects.filter(status=PodRecord.STATUS_RUNNING)
        .select_related("cluster")
        .only(
            "id",
            "namespace",
            "name",
            "cpu_limit_cores",
            "memory_limit_bytes",
            "cpu_peak_cores",
            "memory_peak_bytes",
            "cpu_peak_pct",
            "memory_peak_pct",
            "last_cpu_cores",
            "last_memory_bytes",
            "last_sampled_at",
            "category",
            "collection_status",
            "cluster_id",
        )
    )
    if not records:
        return 0

    categories = load_categories()
    grouped: dict[int, list[PodRecord]] = {}
    for record in records:
        grouped.setdefault(record.cluster_id, []).append(record)

    changed: list[PodRecord] = []
    sampled_at = timezone.now()
    now_ts = sampled_at.timestamp()

    for cluster_records in grouped.values():
        cluster_config = cluster_prometheus_config(
            config, cluster_records[0].cluster
        )
        namespaces = {
            record.namespace for record in cluster_records if record.namespace
        }
        client = PrometheusClient(cluster_config)
        try:
            cpu = parse_vector_map(
                client.query(
                    aggregate_cpu_usage_expr(cluster_config, namespaces),
                    now_ts,
                )
            )
            memory = parse_vector_map(
                client.query(
                    aggregate_memory_usage_expr(cluster_config, namespaces),
                    now_ts,
                )
            )
        except Exception as exc:  # noqa: BLE001 - continue other clusters
            logger.warning(
                "Sampling cluster %s failed: %s",
                cluster_records[0].cluster.name,
                exc,
            )
            continue

        for record in cluster_records:
            key = (record.namespace, record.name)
            cpu_value = cpu.get(key)
            memory_value = memory.get(key)
            if cpu_value is None and memory_value is None:
                continue
            if cpu_value is not None:
                record.cpu_peak_cores = max(record.cpu_peak_cores or 0.0, cpu_value)
                record.last_cpu_cores = cpu_value
            if memory_value is not None:
                record.memory_peak_bytes = max(
                    record.memory_peak_bytes or 0, int(memory_value)
                )
                record.last_memory_bytes = int(memory_value)
            cpu_pct = usage_percent(record.cpu_peak_cores, record.cpu_limit_cores)
            memory_pct = usage_percent(record.memory_peak_bytes, record.memory_limit_bytes)
            record.cpu_peak_pct = round(cpu_pct, 2) if cpu_pct is not None else None
            record.memory_peak_pct = (
                round(memory_pct, 2) if memory_pct is not None else None
            )
            record.category = category_key(
                classify_pod(cpu_pct, memory_pct, categories)
            )
            record.last_sampled_at = sampled_at
            changed.append(record)

    if changed:
        PodRecord.objects.bulk_update(
            changed,
            [
                "cpu_peak_cores",
                "memory_peak_bytes",
                "cpu_peak_pct",
                "memory_peak_pct",
                "last_cpu_cores",
                "last_memory_bytes",
                "last_sampled_at",
                "category",
                "updated_at",
            ],
        )
    logger.info("Sampled %s running Pods", len(changed))
    return len(changed)


def cleanup_retention(config: DashboardConfig, *, retention_days: int | None = None) -> int:
    days = retention_days or DashboardSetting.current_retention_days(
        config.default_retention_days
    )
    cutoff = timezone.now() - timedelta(days=days)
    qs = PodRecord.objects.filter(status=PodRecord.STATUS_FINISHED).filter(
        Q(finished_at__lt=cutoff)
        | Q(finished_at__isnull=True, last_seen_at__lt=cutoff)
    )
    count = qs.count()
    if count:
        deleted, _ = qs.delete()
        logger.info(
            "Retention cleanup deleted %s Pod records (older than %s days)",
            deleted,
            days,
        )
    watermark_deleted = cleanup_watermark_snapshots(days)
    analysis_deleted, _ = CapacityAnalysis.objects.filter(
        created_at__lt=cutoff
    ).delete()
    if analysis_deleted:
        logger.info(
            "Retention cleanup deleted %s capacity analyses (older than %s days)",
            analysis_deleted,
            days,
        )
    logger.info(
        "Retention cleanup finished days=%s pods=%s watermarks=%s analyses=%s",
        days,
        count,
        watermark_deleted,
        analysis_deleted,
    )
    return count
