"""Web-facing read models.

Completed Pods are served from the database. Running Pods use a live
Prometheus range query for their detail chart and incrementally maintained
peaks for the dashboard.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from .agent_health import get_agent_status
from .classification import (
    UNCATEGORIZED_COLOR,
    UNCATEGORIZED_KEY,
    category_key,
    classify_pod,
    load_categories,
    serialize_category,
    uncategorized_payload,
)
from .cluster_runtime import cluster_prometheus_config
from .config import DashboardConfig, load_config
from .exceptions import AppError, PodNotFoundError
from .metrics import (
    cpu_usage_expr,
    detail_step_for,
    max_point_value,
    memory_usage_expr,
    parse_matrix_points,
    usage_percent,
)
from .models import Cluster, DashboardSetting, PodRecord
from .prometheus import PrometheusClient

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class TimeRange:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(1.0, self.end - self.start)

    @property
    def start_dt(self) -> datetime:
        return datetime.fromtimestamp(self.start, tz=dt_timezone.utc)

    @property
    def end_dt(self) -> datetime:
        return datetime.fromtimestamp(self.end, tz=dt_timezone.utc)


def parse_time_range(start_raw, end_raw, config: DashboardConfig) -> TimeRange:
    start = _parse_timestamp(start_raw, "start")
    end = _parse_timestamp(end_raw, "end")
    if end <= start:
        raise AppError("结束时间必须大于开始时间。", code="invalid_range")
    duration = end - start
    if duration > config.max_range_hours * 3600:
        raise AppError(
            f"查询时间范围过大，最多支持 {config.max_range_hours} 小时。",
            code="range_too_large",
        )
    return TimeRange(start=start, end=end)


def _parse_timestamp(raw, name: str) -> float:
    if raw is None or str(raw).strip() == "":
        raise AppError(f"缺少时间参数 {name}（Unix 时间戳，单位秒）。", code="invalid_range")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise AppError(
            f"时间参数 {name} 必须是 Unix 时间戳（秒）。", code="invalid_range"
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise AppError(f"时间参数 {name} 不合法。", code="invalid_range")
    if value > 1e11:
        value /= 1000.0
    return value


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=dt_timezone.utc).isoformat(
            timespec="seconds"
        )
    except (ValueError, OSError, OverflowError):
        return None


def _range_payload(start: float, end: float, step: int | None = None) -> dict:
    payload = {
        "start": int(round(start)),
        "end": int(round(end)),
        "start_iso": _iso(start),
        "end_iso": _iso(end),
        "duration_seconds": int(round(max(1.0, end - start))),
    }
    if step is not None:
        payload["step_seconds"] = int(step)
    return payload


def _data_status(record: PodRecord) -> str:
    if record.status == PodRecord.STATUS_RUNNING:
        return "running"
    if record.collection_status == PodRecord.COLLECTION_COLLECTED:
        return "collected"
    if record.collection_status in (
        PodRecord.COLLECTION_PENDING,
        PodRecord.COLLECTION_COLLECTING,
    ):
        return "collecting"
    if record.collection_status == PodRecord.COLLECTION_ERROR:
        return "retrying" if record.next_collection_at else "error"
    return "unknown"


def _record_entry(record: PodRecord, categories) -> dict:
    cpu_pct = usage_percent(record.cpu_peak_cores, record.cpu_limit_cores)
    memory_pct = usage_percent(record.memory_peak_bytes, record.memory_limit_bytes)
    category = classify_pod(cpu_pct, memory_pct, categories)
    category_value = category_key(category)
    running = record.status == PodRecord.STATUS_RUNNING
    ended_at = None if running else (record.finished_at or record.last_seen_at)
    return {
        "uid": record.uid,
        "cluster_id": record.cluster_id,
        "cluster_name": record.cluster.name if record.cluster_id else "-",
        "pod_name": record.name,
        "namespace": record.namespace,
        "pipeline": record.pipeline or "-",
        "build_id": record.build_id or "",
        "cpu_peak_pct": round(cpu_pct, 2) if cpu_pct is not None else None,
        "memory_peak_pct": round(memory_pct, 2) if memory_pct is not None else None,
        "cpu_peak_cores": record.cpu_peak_cores,
        "memory_peak_bytes": record.memory_peak_bytes,
        "cpu_request_cores": record.cpu_request_cores,
        "memory_request_bytes": record.memory_request_bytes,
        "cpu_limit_cores": record.cpu_limit_cores,
        "memory_limit_bytes": record.memory_limit_bytes,
        "created_at": int(record.created_at.timestamp()) if record.created_at else None,
        "created_at_iso": _iso(record.created_at.timestamp()) if record.created_at else None,
        "ended_at": int(ended_at.timestamp()) if ended_at else None,
        "ended_at_iso": _iso(ended_at.timestamp()) if ended_at else None,
        "status": record.status,
        "data_status": _data_status(record),
        "collection_status": record.collection_status,
        "collection_error": record.collection_error,
        "last_sampled_at": (
            int(record.last_sampled_at.timestamp()) if record.last_sampled_at else None
        ),
        "lifetime_seconds": int(record.lifetime_seconds),
        "category": category_value,
        "category_name": category.name if category else "未分类",
        "termination_reason": record.termination_reason,
        "restart_count": record.restart_count,
        "oom_killed": record.oom_killed,
        "evicted": record.evicted,
        "pending_seconds": (
            round(record.pending_seconds, 3)
            if record.pending_seconds is not None
            else None
        ),
    }


def _filters_payload(config: DashboardConfig) -> dict:
    return {
        "namespaces": list(config.k8s_namespaces),
        "label_selector": config.k8s_label_selector,
        "pipeline_label": config.k8s_pipeline_label,
    }


def get_pod_summary(
    start_raw,
    end_raw,
    clusters: list[Cluster],
    cluster_id: int | None = None,
) -> dict:
    config = load_config()
    tr = parse_time_range(start_raw, end_raw, config)
    retained_days = DashboardSetting.current_retention_days(
        config.default_retention_days
    )
    retention_cutoff = timezone.now() - timedelta(days=retained_days)
    visible_floor = max(tr.start_dt, retention_cutoff)

    allowed_cluster_ids = [cluster.id for cluster in clusters]
    records_qs = PodRecord.objects.filter(
        cluster_id__in=allowed_cluster_ids,
        created_at__lte=tr.end_dt,
    )
    selected_cluster = None
    if cluster_id is not None:
        selected_cluster = next(
            (cluster for cluster in clusters if cluster.id == cluster_id),
            None,
        )
        records_qs = records_qs.filter(cluster_id=cluster_id)
    elif clusters:
        selected_cluster = next(
            (
                cluster
                for cluster in clusters
                if getattr(cluster, "is_default", False)
            ),
            clusters[0],
        )
        records_qs = records_qs.filter(cluster_id=selected_cluster.id)
    records = list(
        records_qs
        .select_related("cluster")
        .filter(
            Q(status=PodRecord.STATUS_RUNNING)
            | Q(finished_at__gte=visible_floor)
            | Q(finished_at__isnull=True, last_seen_at__gte=visible_floor)
        )
        .order_by("namespace", "name", "-created_at")
    )
    categories = load_categories()
    groups: dict[str, list[dict]] = {category.key: [] for category in categories}
    uncategorized: list[dict] = []
    pending = 0
    errors = 0
    running_without_peaks = 0

    for record in records:
        entry = _record_entry(record, categories)
        key = entry["category"]
        if key == UNCATEGORIZED_KEY:
            uncategorized.append(entry)
        else:
            groups.setdefault(key, []).append(entry)
        if record.status == PodRecord.STATUS_FINISHED:
            if entry["data_status"] == "collecting":
                pending += 1
            elif entry["data_status"] in {"error", "retrying"}:
                errors += 1
        elif (
            entry["cpu_peak_cores"] is None and entry["memory_peak_bytes"] is None
        ):
            running_without_peaks += 1

    def max_pct(item):
        return max(item["cpu_peak_pct"] or 0.0, item["memory_peak_pct"] or 0.0)

    category_payloads: list[dict] = []
    for category in categories:
        pods = groups.get(category.key, [])
        if category.is_fallback:
            pods.sort(key=lambda item: (item["pipeline"], item["pod_name"]))
        elif category.operator == "lt":
            pods.sort(key=lambda item: (max_pct(item), item["pod_name"]))
        else:
            pods.sort(key=lambda item: (-max_pct(item), item["pod_name"]))
        payload = serialize_category(category)
        payload["count"] = len(pods)
        payload["pods"] = pods
        category_payloads.append(payload)

    if uncategorized:
        uncategorized.sort(key=lambda item: (item["pipeline"], item["pod_name"]))
        payload = uncategorized_payload()
        payload["count"] = len(uncategorized)
        payload["pods"] = uncategorized
        category_payloads.append(payload)

    counts: dict[str, int] = {"total": len(records)}
    for category in categories:
        counts[category.key] = len(groups.get(category.key, []))
    counts[UNCATEGORIZED_KEY] = len(uncategorized)

    warnings: list[str] = []
    if tr.start < retention_cutoff.timestamp():
        warnings.append(
            f"查询起始时间早于 {retained_days} 天保留期，更早的数据已被清理。"
        )
    if pending:
        warnings.append(f"{pending} 个已结束 Pod 正在后台采集 Prometheus 数据。")
    if errors:
        warnings.append(f"{errors} 个已结束 Pod 的数据采集失败或等待重试。")
    if running_without_peaks:
        warnings.append(
            f"{running_without_peaks} 个运行中 Pod 尚未采到 CPU/Memory 峰值，请确认 Agent 正常运行。"
        )
    if not records:
        warnings.append(
            "数据库中没有符合时间范围的 Pod 记录。请确认 run_agent 已启动，且 Kubernetes watch 过滤条件正确。"
        )
    if not categories:
        warnings.append(
            "当前没有配置任何资源分类规则，所有 Pod 将显示为未分类。请在页面右上角创建分类规则。"
        )

    return {
        "range": _range_payload(tr.start, tr.end),
        "generated_at": int(time.time()),
        "clusters": [
            {
                "id": c.id,
                "name": c.name,
                "enabled": c.enabled,
                "is_default": bool(getattr(c, "is_default", False)),
            }
            for c in clusters
        ],
        "selected_cluster_id": (
            selected_cluster.id if selected_cluster else cluster_id
        ),
        "counts": counts,
        "categories": category_payloads,
        "warnings": list(dict.fromkeys(warnings)),
        "filters": _filters_payload(config),
        "retention_days": retained_days,
        "agent": get_agent_status(),
    }


def _category_stats(pods: list[dict]) -> dict:
    cpu_pcts = [p["cpu_peak_pct"] for p in pods if p.get("cpu_peak_pct") is not None]
    memory_pcts = [
        p["memory_peak_pct"] for p in pods if p.get("memory_peak_pct") is not None
    ]

    def mean(values):
        return round(sum(values) / len(values), 2) if values else None

    def total(values):
        values = [value for value in values if value is not None]
        return round(sum(values), 6) if values else None

    return {
        "total": len(pods),
        "running": sum(1 for p in pods if p.get("status") == "running"),
        "finished": sum(1 for p in pods if p.get("status") == "finished"),
        "cpu_peak_pct": max(cpu_pcts) if cpu_pcts else None,
        "cpu_avg_pct": mean(cpu_pcts),
        "memory_peak_pct": max(memory_pcts) if memory_pcts else None,
        "memory_avg_pct": mean(memory_pcts),
        "cpu_request_cores": total([p.get("cpu_request_cores") for p in pods]),
        "memory_request_bytes": total([p.get("memory_request_bytes") for p in pods]),
        "cpu_limit_cores": total([p.get("cpu_limit_cores") for p in pods]),
        "memory_limit_bytes": total([p.get("memory_limit_bytes") for p in pods]),
        "without_cpu_request": sum(
            1 for p in pods if p.get("cpu_request_cores") is None
        ),
        "without_memory_request": sum(
            1 for p in pods if p.get("memory_request_bytes") is None
        ),
        "without_cpu_limit": sum(
            1 for p in pods if p.get("cpu_limit_cores") is None
        ),
        "without_memory_limit": sum(
            1 for p in pods if p.get("memory_limit_bytes") is None
        ),
    }


def get_category_detail(
    category_key_raw,
    start_raw,
    end_raw,
    clusters: list[Cluster],
    cluster_id: int | None = None,
    search=None,
) -> dict:
    key = str(category_key_raw or "").strip()
    if not key:
        raise AppError("缺少分类 key。", code="invalid_category")
    search = str(search or "").strip()
    summary = get_pod_summary(
        start_raw,
        end_raw,
        clusters=clusters,
        cluster_id=cluster_id,
    )
    category = next(
        (item for item in summary["categories"] if item.get("key") == key),
        None,
    )
    if category is None:
        if key == UNCATEGORIZED_KEY:
            category = uncategorized_payload()
            category["count"] = 0
            category["pods"] = []
        else:
            raise AppError("分类不存在。", code="category_not_found", status=404)

    pods = list(category.get("pods") or [])
    if search:
        needle = search.casefold()
        pods = [
            pod
            for pod in pods
            if needle in str(pod.get("pipeline") or "").casefold()
            or needle in str(pod.get("build_id") or "").casefold()
            or needle in str(pod.get("pod_name") or "").casefold()
        ]

    return {
        "category": category,
        "pods": pods,
        "stats": _category_stats(pods),
        "search": search,
        "range": summary["range"],
        "clusters": summary["clusters"],
        "selected_cluster_id": summary.get("selected_cluster_id"),
        "warnings": summary.get("warnings", []),
        "generated_at": summary["generated_at"],
        "retention_days": summary.get("retention_days"),
        "filters": summary.get("filters", {}),
    }


def _find_record(
    config: DashboardConfig,
    pod_name: str,
    namespace: str | None,
    uid: str | None,
    tr: TimeRange,
    cluster_ids: list[int],
) -> PodRecord:
    retained_days = DashboardSetting.current_retention_days(
        config.default_retention_days
    )
    cutoff = timezone.now() - timedelta(days=retained_days)
    qs = PodRecord.objects.filter(
        cluster_id__in=cluster_ids,
        name=pod_name,
    ).select_related("cluster")
    if uid:
        qs = qs.filter(uid=uid)
    if namespace:
        qs = qs.filter(namespace=namespace)
    qs = qs.filter(
        Q(status=PodRecord.STATUS_RUNNING)
        | Q(finished_at__gte=cutoff)
        | Q(finished_at__isnull=True, last_seen_at__gte=cutoff)
    )

    candidates = list(qs.order_by("-created_at")[:20])
    if not candidates:
        raise PodNotFoundError(
            "未找到该 Pod 记录。",
            detail=(
                "可能已被保留策略清理、Agent 未运行，或 Pod 不属于当前 Kubernetes watch 过滤范围。"
            ),
        )

    if not uid:
        namespaces = {item.namespace for item in candidates}
        if not namespace and len(namespaces) > 1:
            raise AppError(
                "发现多个同名 Pod，请补充 namespace 或 uid 参数。",
                code="ambiguous_pod",
                detail="匹配到的 namespace：" + ", ".join(sorted(namespaces)),
            )
        overlapping = [
            item
            for item in candidates
            if item.created_at <= tr.end_dt
            and (
                item.status == PodRecord.STATUS_RUNNING
                or (item.finished_at or item.last_seen_at) >= tr.start_dt
            )
        ]
        return overlapping[0] if overlapping else candidates[0]
    return candidates[0]


def _detail_cache_key(
    config: DashboardConfig,
    record: PodRecord,
    start: float,
    end: float,
    step: int,
) -> str:
    return (
        f"pod-detail:{config.fingerprint()}:{record.cluster_id}:{record.uid}:"
        f"{start:.3f}:{end:.3f}:{step}"
    )


def _query_detail_series(
    config: DashboardConfig,
    record: PodRecord,
    start: float,
    end: float,
) -> tuple[list, list, int, str | None]:
    """Query Pod CPU/Memory history from Prometheus, cached per Pod window.

    Finished Pods are immutable while Prometheus still retains their data, so
    their timeline is cached much longer than a running Pod's live window. The
    cache backend is Redis in production and LocMem locally.
    """
    if end <= start:
        end = start + 1
    step = detail_step_for(config, max(1.0, end - start))
    key = _detail_cache_key(config, record, start, end, step)
    try:
        cached = cache.get(key)
    except Exception:  # noqa: BLE001 - cache outage must not break the page
        logger.warning("Detail cache read failed", exc_info=True)
        cached = None
    if isinstance(cached, dict):
        return (
            cached.get("cpu") or [],
            cached.get("memory") or [],
            step,
            None,
        )

    client = PrometheusClient(config)
    try:
        cpu_result = client.query_range(
            cpu_usage_expr(config, record.namespace, record.name),
            start,
            end,
            step,
        )
        memory_result = client.query_range(
            memory_usage_expr(config, record.namespace, record.name),
            start,
            end,
            step,
        )
    except AppError as exc:
        return [], [], step, exc.message

    cpu_points = parse_matrix_points(cpu_result, decimals=6)
    memory_points = parse_matrix_points(memory_result, decimals=2)
    # Do not cache an empty result: Prometheus may still be ingesting a Pod
    # that just finished. Only real curves are worth reusing.
    if cpu_points or memory_points:
        ttl = (
            config.cache_ttl_seconds
            if record.status == PodRecord.STATUS_RUNNING
            else config.detail_cache_ttl_seconds
        )
        try:
            cache.set(
                key,
                {"cpu": cpu_points, "memory": memory_points},
                timeout=ttl,
            )
        except Exception:  # noqa: BLE001 - a cache write failure is non-fatal
            logger.warning("Detail cache write failed", exc_info=True)
    return cpu_points, memory_points, step, None


def get_pod_detail(
    pod_name_raw,
    start_raw,
    end_raw,
    namespace_raw=None,
    uid_raw=None,
    clusters: list[Cluster] | None = None,
    cluster_id: int | None = None,
) -> dict:
    config = load_config()
    pod_name = str(pod_name_raw or "").strip()
    if not pod_name:
        raise AppError("缺少参数 pod_name。", code="invalid_pod")
    if len(pod_name) > 253:
        raise AppError("pod_name 过长。", code="invalid_pod")
    namespace = str(namespace_raw or "").strip() or None
    uid = str(uid_raw or "").strip() or None
    tr = parse_time_range(start_raw, end_raw, config)
    allowed_clusters = list(clusters or [])
    allowed_ids = [c.id for c in allowed_clusters]
    if cluster_id is not None:
        allowed_ids = [cid for cid in allowed_ids if cid == cluster_id]
    record = _find_record(
        config,
        pod_name,
        namespace,
        uid,
        tr,
        allowed_ids,
    )
    cluster_config = cluster_prometheus_config(config, record.cluster)
    warnings: list[str] = []

    running = record.status == PodRecord.STATUS_RUNNING
    if running:
        now = time.time()
        start = max(record.created_at.timestamp(), tr.start)
        end = min(tr.end, now)
        if end <= start:
            end = now
        source = "prometheus-live"
    else:
        start = record.created_at.timestamp()
        end = (record.finished_at or record.last_seen_at).timestamp()
        if end <= start:
            end = start + 1
        source = "prometheus-history"

    cpu_points, memory_points, step, query_error = _query_detail_series(
        cluster_config, record, start, end
    )
    if query_error:
        warnings.append(
            f"{'实时' if running else '历史'}查询 Prometheus 失败：{query_error}"
        )

    if not running:
        if record.collection_status in (
            PodRecord.COLLECTION_PENDING,
            PodRecord.COLLECTION_COLLECTING,
        ):
            warnings.append("该 Pod 的峰值与生命周期数据正在后台采集。")
        elif record.collection_status == PodRecord.COLLECTION_ERROR:
            if record.next_collection_at:
                warnings.append(
                    f"上次采集失败，后台将在 {record.next_collection_at.astimezone().strftime('%H:%M:%S')} 重试。"
                )
            else:
                warnings.append("该 Pod 的峰值与生命周期数据采集最终失败。")
        if record.collection_warning:
            warnings.append(record.collection_warning)

    cpu_peak = max_point_value(cpu_points)
    memory_peak = max_point_value(memory_points)
    cpu_peak = max(cpu_peak, record.cpu_peak_cores or 0.0) if cpu_peak is not None else record.cpu_peak_cores
    memory_peak = (
        max(memory_peak, record.memory_peak_bytes or 0)
        if memory_peak is not None
        else record.memory_peak_bytes
    )
    cpu_pct = usage_percent(cpu_peak, record.cpu_limit_cores)
    memory_pct = usage_percent(memory_peak, record.memory_limit_bytes)
    cpu_request_pct = usage_percent(cpu_peak, record.cpu_request_cores)
    memory_request_pct = usage_percent(memory_peak, record.memory_request_bytes)

    if not cpu_points:
        warnings.append(
            "所选时间范围内没有 CPU 使用时序。"
            if running
            else "Prometheus 中已无该 Pod 的 CPU 历史时序（可能已超过 Prometheus 保留期）。"
        )
    if not memory_points:
        warnings.append(
            "所选时间范围内没有 Memory 使用时序。"
            if running
            else "Prometheus 中已无该 Pod 的 Memory 历史时序（可能已超过 Prometheus 保留期）。"
        )
    if not record.cpu_request_cores:
        warnings.append("Pod spec 中没有 CPU request。")
    if not record.memory_request_bytes:
        warnings.append("Pod spec 中没有 Memory request。")
    if not record.cpu_limit_cores:
        warnings.append("Pod spec 中没有 CPU limit。")
    if not record.memory_limit_bytes:
        warnings.append("Pod spec 中没有 Memory limit。")
    if config.k8s_pipeline_label and not record.pipeline:
        warnings.append(
            f"Pod label 中没有 {config.k8s_pipeline_label}，流水线名称显示为空。"
        )

    ended_at = None if running else (record.finished_at or record.last_seen_at)
    return {
        "range": _range_payload(start, end, step),
        "generated_at": int(time.time()),
        "pod": {
            "uid": record.uid,
            "cluster_id": record.cluster_id,
            "cluster_name": record.cluster.name,
            "pod_name": record.name,
            "namespace": record.namespace,
            "pipeline": record.pipeline,
            "build_id": record.build_id,
            "cpu_request_cores": record.cpu_request_cores,
            "memory_request_bytes": record.memory_request_bytes,
            "cpu_limit_cores": record.cpu_limit_cores,
            "memory_limit_bytes": record.memory_limit_bytes,
            "created_at": int(record.created_at.timestamp()),
            "created_at_iso": _iso(record.created_at.timestamp()),
            "ended_at": int(ended_at.timestamp()) if ended_at else None,
            "ended_at_iso": _iso(ended_at.timestamp()) if ended_at else None,
            "status": record.status,
            "data_status": _data_status(record),
            "collection_status": record.collection_status,
            "source": source,
            "last_sampled_at": (
                int(record.last_sampled_at.timestamp())
                if record.last_sampled_at
                else None
            ),
            "scheduled_at": (
                int(record.scheduled_at.timestamp())
                if record.scheduled_at
                else None
            ),
            "scheduled_at_iso": (
                _iso(record.scheduled_at.timestamp())
                if record.scheduled_at
                else None
            ),
            "pending_seconds": (
                round(record.pending_seconds, 3)
                if record.pending_seconds is not None
                else None
            ),
            "termination_reason": record.termination_reason,
            "termination_message": record.termination_message,
            "exit_code": record.exit_code,
            "restart_count": record.restart_count,
            "oom_killed": record.oom_killed,
            "evicted": record.evicted,
            "last_termination_reason": record.last_termination_reason,
            "container_status_summary": record.container_status_summary or [],
        },
        "cpu": {
            "usage": cpu_points,
            "request": record.cpu_request_cores,
            "limit": record.cpu_limit_cores,
            "peak_cores": round(cpu_peak, 6) if cpu_peak is not None else None,
            "peak_pct": round(cpu_pct, 2) if cpu_pct is not None else None,
            "peak_request_pct": (
                round(cpu_request_pct, 2) if cpu_request_pct is not None else None
            ),
        },
        "memory": {
            "usage": memory_points,
            "request": record.memory_request_bytes,
            "limit": record.memory_limit_bytes,
            "peak_bytes": int(memory_peak) if memory_peak is not None else None,
            "peak_pct": round(memory_pct, 2) if memory_pct is not None else None,
            "peak_request_pct": (
                round(memory_request_pct, 2)
                if memory_request_pct is not None
                else None
            ),
        },
        "warnings": list(dict.fromkeys(warnings)),
        "live_refresh_seconds": 30 if running else None,
    }


def get_retention_settings() -> dict:
    config = load_config()
    setting = DashboardSetting.get_solo(config.default_retention_days)
    return {
        "retention_days": setting.retention_days,
        "default_retention_days": config.default_retention_days,
        "min_days": 1,
        "max_days": 3650,
        "cleanup_interval_seconds": config.cleanup_interval_seconds,
        "updated_at": setting.updated_at.isoformat() if setting.updated_at else None,
    }


def update_retention_days(raw_days) -> dict:
    config = load_config()
    try:
        days = int(str(raw_days).strip())
    except (TypeError, ValueError) as exc:
        raise AppError("保留天数必须是整数。", code="invalid_retention") from exc
    if not 1 <= days <= 3650:
        raise AppError("保留天数必须在 1~3650 天之间。", code="invalid_retention")
    setting = DashboardSetting.get_solo(config.default_retention_days)
    setting.retention_days = days
    setting.save(update_fields=["retention_days", "updated_at"])
    return get_retention_settings()
