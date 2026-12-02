"""Pipeline-level resource optimization report.

This read model is intentionally DB-only: P95/P99 and lifecycle data are
persisted by the Agent at collection time. The report never queries Prometheus
on page load, so a 400-pipeline view stays cheap.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Iterable

from django.db.models import Q
from django.utils import timezone

from .config import load_config
from .models import Cluster, DashboardSetting, PodRecord
from .recommendations import (
    CONFIDENCE_ORDER,
    HIGH_RESTART_COUNT,
    LONG_PENDING_SECONDS,
    recommend_pod,
)
from .services import TimeRange, _range_payload, parse_time_range

UNLABELED_PIPELINE = "未标记流水线"

RISK_LABELS = {
    "limit_below_peak": "limit 低于历史峰值",
    "missing_request": "缺少 request",
    "missing_limit": "缺少 limit",
    "request_below_p95": "request 低于 P95",
    "request_above_p95": "request 明显高于 P95",
    "partial_data": "运行中或采集未完成",
    "oom_killed": "曾发生 OOMKilled",
    "evicted": "曾被驱逐（Evicted）",
    "high_restart_count": "容器重启次数高",
    "long_pending": "调度等待长",
}


def _query_records(
    tr: TimeRange,
    clusters: Iterable[Cluster],
    cluster_id: int | None,
    *,
    search: str = "",
    pipeline: str | None = None,
) -> tuple[list[PodRecord], int]:
    config = load_config()
    retained_days = DashboardSetting.current_retention_days(
        config.default_retention_days
    )
    retention_cutoff = timezone.now() - timedelta(days=retained_days)
    visible_floor = max(tr.start_dt, retention_cutoff)
    allowed_ids = [cluster.id for cluster in clusters]
    qs = PodRecord.objects.filter(
        cluster_id__in=allowed_ids,
        created_at__lte=tr.end_dt,
    )
    if cluster_id is not None:
        qs = qs.filter(cluster_id=cluster_id)
    if pipeline is not None:
        qs = qs.filter(pipeline=pipeline)
    qs = qs.filter(
        Q(status=PodRecord.STATUS_RUNNING)
        | Q(finished_at__gte=visible_floor)
        | Q(finished_at__isnull=True, last_seen_at__gte=visible_floor)
    ).select_related("cluster")

    records = list(qs.order_by("cluster_id", "pipeline", "created_at"))
    needle = search.strip().casefold()
    if needle:
        records = [
            record
            for record in records
            if needle in (record.pipeline or "").casefold()
            or needle in (record.build_id or "").casefold()
            or needle in (record.name or "").casefold()
        ]
    return records, retained_days


def _pod_entry(record: PodRecord) -> dict[str, Any]:
    recommendation = recommend_pod(record)
    ended_at = None if record.status == PodRecord.STATUS_RUNNING else (
        record.finished_at or record.last_seen_at
    )
    return {
        "id": record.id,
        "uid": record.uid,
        "cluster_id": record.cluster_id,
        "cluster_name": record.cluster.name if record.cluster_id else "-",
        "namespace": record.namespace,
        "pod_name": record.name,
        "pipeline": record.pipeline,
        "build_id": record.build_id,
        "status": record.status,
        "created_at": int(record.created_at.timestamp()) if record.created_at else None,
        "ended_at": int(ended_at.timestamp()) if ended_at else None,
        "lifetime_seconds": int(record.lifetime_seconds),
        "cpu_request_cores": record.cpu_request_cores,
        "memory_request_bytes": record.memory_request_bytes,
        "cpu_limit_cores": record.cpu_limit_cores,
        "memory_limit_bytes": record.memory_limit_bytes,
        "cpu_peak_cores": record.cpu_peak_cores,
        "memory_peak_bytes": record.memory_peak_bytes,
        "scheduled_at": (
            int(record.scheduled_at.timestamp())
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
        "high_restart": (
            record.restart_count is not None
            and record.restart_count >= HIGH_RESTART_COUNT
        ),
        "long_pending": (
            record.pending_seconds is not None
            and record.pending_seconds >= LONG_PENDING_SECONDS
        ),
        "recommendation": recommendation,
        "cpu": recommendation["cpu"],
        "memory": recommendation["memory"],
        "risks": recommendation["risks"],
        "confidence": recommendation["confidence"],
        "partial": recommendation["partial"],
        "available": recommendation["available"],
    }


def _new_group(record: PodRecord) -> dict[str, Any]:
    return {
        "pipeline": record.pipeline or UNLABELED_PIPELINE,
        "pipeline_raw": record.pipeline or "",
        "cluster_id": record.cluster_id,
        "cluster_name": record.cluster.name if record.cluster_id else "-",
        "pod_count": 0,
        "running": 0,
        "finished": 0,
        "collected": 0,
        "build_ids": set(),
        "with_recommendation": 0,
        "missing_data": 0,
        "cpu_request_cores": 0.0,
        "memory_request_bytes": 0,
        "cpu_limit_cores": 0.0,
        "memory_limit_bytes": 0,
        "recommended_cpu_request_cores": 0.0,
        "recommended_memory_request_bytes": 0,
        "recommended_cpu_limit_cores": 0.0,
        "recommended_memory_limit_bytes": 0,
        "cpu_release_cores": 0.0,
        "memory_release_bytes": 0,
        "cpu_needed_cores": 0.0,
        "memory_needed_bytes": 0,
        "cpu_p95_max_cores": None,
        "memory_p95_max_bytes": None,
        "risk_counts": {},
        "confidence_counts": {"high": 0, "medium": 0, "low": 0, "none": 0},
        "partial_pods": 0,
        "oom_killed_pods": 0,
        "evicted_pods": 0,
        "restarted_pods": 0,
        "long_pending_pods": 0,
    }


def _add_to_group(group: dict[str, Any], entry: dict[str, Any]) -> None:
    group["pod_count"] += 1
    if entry["status"] == PodRecord.STATUS_RUNNING:
        group["running"] += 1
    else:
        group["finished"] += 1
    if entry["partial"]:
        group["partial_pods"] += 1
    if entry.get("oom_killed"):
        group["oom_killed_pods"] += 1
    if entry.get("evicted"):
        group["evicted_pods"] += 1
    if entry.get("restart_count") is not None and entry["restart_count"] > 0:
        group["restarted_pods"] += 1
    if entry.get("long_pending"):
        group["long_pending_pods"] += 1
    if entry["build_id"]:
        group["build_ids"].add(entry["build_id"])
    group["confidence_counts"][entry["confidence"]] = (
        group["confidence_counts"].get(entry["confidence"], 0) + 1
    )
    if entry["cpu"] or entry["memory"]:
        group["with_recommendation"] += 1
    else:
        group["missing_data"] += 1

    if entry["cpu_request_cores"] is not None:
        group["cpu_request_cores"] += entry["cpu_request_cores"]
    if entry["memory_request_bytes"] is not None:
        group["memory_request_bytes"] += int(entry["memory_request_bytes"])
    if entry["cpu_limit_cores"] is not None:
        group["cpu_limit_cores"] += entry["cpu_limit_cores"]
    if entry["memory_limit_bytes"] is not None:
        group["memory_limit_bytes"] += int(entry["memory_limit_bytes"])

    cpu = entry["cpu"]
    memory = entry["memory"]
    if cpu is not None:
        group["recommended_cpu_request_cores"] += cpu["recommended_request"]
        group["recommended_cpu_limit_cores"] += cpu["recommended_limit"]
        if cpu.get("releasable_request") is not None:
            group["cpu_release_cores"] += cpu["releasable_request"]
        if cpu.get("needed_request") is not None:
            group["cpu_needed_cores"] += cpu["needed_request"]
        if cpu.get("p95") is not None:
            current = group["cpu_p95_max_cores"]
            group["cpu_p95_max_cores"] = (
                cpu["p95"] if current is None else max(current, cpu["p95"])
            )
    if memory is not None:
        group["recommended_memory_request_bytes"] += memory["recommended_request"]
        group["recommended_memory_limit_bytes"] += memory["recommended_limit"]
        if memory.get("releasable_request") is not None:
            group["memory_release_bytes"] += memory["releasable_request"]
        if memory.get("needed_request") is not None:
            group["memory_needed_bytes"] += memory["needed_request"]
        if memory.get("p95") is not None:
            current = group["memory_p95_max_bytes"]
            group["memory_p95_max_bytes"] = (
                memory["p95"] if current is None else max(current, memory["p95"])
            )

    for risk in entry["risks"]:
        code = risk["code"]
        group["risk_counts"][code] = group["risk_counts"].get(code, 0) + 1


def _finalize_group(group: dict[str, Any]) -> dict[str, Any]:
    pod_count = group["pod_count"] or 0
    group["build_count"] = len(group.pop("build_ids"))
    group["coverage_pct"] = (
        round(group["with_recommendation"] / pod_count * 100.0, 1)
        if pod_count
        else 0.0
    )
    cpu_release_pct = (
        group["cpu_release_cores"] / group["cpu_request_cores"] * 100.0
        if group["cpu_request_cores"] > 0
        else 0.0
    )
    memory_release_pct = (
        group["memory_release_bytes"] / group["memory_request_bytes"] * 100.0
        if group["memory_request_bytes"] > 0
        else 0.0
    )
    group["cpu_release_pct"] = round(cpu_release_pct, 1)
    group["memory_release_pct"] = round(memory_release_pct, 1)
    group["waste_score"] = round(max(cpu_release_pct, memory_release_pct), 1)
    group["cpu_request_cores"] = round(group["cpu_request_cores"], 6)
    group["cpu_limit_cores"] = round(group["cpu_limit_cores"], 6)
    group["recommended_cpu_request_cores"] = round(
        group["recommended_cpu_request_cores"], 6
    )
    group["recommended_cpu_limit_cores"] = round(
        group["recommended_cpu_limit_cores"], 6
    )
    group["cpu_release_cores"] = round(group["cpu_release_cores"], 6)
    group["cpu_needed_cores"] = round(group["cpu_needed_cores"], 6)
    confidences = [
        name
        for name, count in group["confidence_counts"].items()
        if count and name in CONFIDENCE_ORDER and name != "none"
    ]
    group["confidence"] = min(
        confidences, key=lambda value: CONFIDENCE_ORDER.get(value, 0)
    ) if confidences else "none"
    # These two counters keep their original request/limit meaning. Lifecycle
    # risks have dedicated counters and appear in top_risks/badges instead.
    group["danger_risks"] = sum(
        count
        for code, count in group["risk_counts"].items()
        if code in {"limit_below_peak"}
    )
    group["warn_risks"] = sum(
        count
        for code, count in group["risk_counts"].items()
        if code in {"missing_request", "missing_limit", "request_below_p95"}
    )
    group["top_risks"] = sorted(
        (
            {
                "code": code,
                "label": RISK_LABELS.get(code, code),
                "count": count,
            }
            for code, count in group["risk_counts"].items()
            if count
        ),
        key=lambda item: (-item["count"], item["code"]),
    )[:3]
    return group


def _sort_key(sort: str):
    if sort == "cpu":
        return lambda row: (-row["cpu_release_cores"], -row["memory_release_bytes"])
    if sort == "memory":
        return lambda row: (-row["memory_release_bytes"], -row["cpu_release_cores"])
    if sort == "pods":
        return lambda row: (-row["pod_count"], row["pipeline"])
    if sort == "pipeline":
        return lambda row: (row["pipeline"].casefold(), row["cluster_name"].casefold())
    if sort == "reliability":
        return lambda row: (
            -(
                row["oom_killed_pods"] * 4
                + row["evicted_pods"] * 4
                + row["restarted_pods"] * 2
                + row["long_pending_pods"] * 2
            ),
            -row["waste_score"],
            row["pipeline"].casefold(),
        )
    return lambda row: (
        -row["waste_score"],
        -row["cpu_release_cores"],
        -row["memory_release_bytes"],
    )


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "pipelines": len(rows),
        "pods": sum(row["pod_count"] for row in rows),
        "running": sum(row["running"] for row in rows),
        "finished": sum(row["finished"] for row in rows),
        "builds": sum(row["build_count"] for row in rows),
        "with_recommendation": sum(row["with_recommendation"] for row in rows),
        "missing_data": sum(row["missing_data"] for row in rows),
        "cpu_request_cores": round(sum(row["cpu_request_cores"] for row in rows), 6),
        "memory_request_bytes": sum(row["memory_request_bytes"] for row in rows),
        "recommended_cpu_request_cores": round(
            sum(row["recommended_cpu_request_cores"] for row in rows), 6
        ),
        "recommended_memory_request_bytes": sum(
            row["recommended_memory_request_bytes"] for row in rows
        ),
        "cpu_release_cores": round(sum(row["cpu_release_cores"] for row in rows), 6),
        "memory_release_bytes": sum(row["memory_release_bytes"] for row in rows),
        "cpu_needed_cores": round(sum(row["cpu_needed_cores"] for row in rows), 6),
        "memory_needed_bytes": sum(row["memory_needed_bytes"] for row in rows),
        "oom_killed_pods": sum(row["oom_killed_pods"] for row in rows),
        "evicted_pods": sum(row["evicted_pods"] for row in rows),
        "restarted_pods": sum(row["restarted_pods"] for row in rows),
        "long_pending_pods": sum(row["long_pending_pods"] for row in rows),
    }


def get_pipeline_report(
    start_raw,
    end_raw,
    clusters: list[Cluster],
    cluster_id: int | None = None,
    search: str = "",
    sort: str = "waste",
) -> dict[str, Any]:
    config = load_config()
    tr = parse_time_range(start_raw, end_raw, config)
    sort = (
        sort
        if sort in {"waste", "cpu", "memory", "pods", "pipeline", "reliability"}
        else "waste"
    )
    records, retained_days = _query_records(
        tr,
        clusters,
        cluster_id,
        search=search,
    )
    groups: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        key = (record.cluster_id, record.pipeline or "")
        group = groups.get(key)
        if group is None:
            group = _new_group(record)
            groups[key] = group
        entry = _pod_entry(record)
        _add_to_group(group, entry)

    rows = [_finalize_group(group) for group in groups.values()]
    rows.sort(key=_sort_key(sort))
    summary = _summary(rows)

    warnings: list[str] = []
    if not records:
        warnings.append(
            "所选时间范围内没有 Pod 记录。请确认 Agent 已运行、集群已启用，且时间范围覆盖了构建。"
        )
    if summary["missing_data"]:
        warnings.append(
            f"{summary['missing_data']} 个 Pod 缺少 P95/P99 或峰值数据；建议等待采集完成或扩大时间范围。"
        )
    if summary["pods"] and summary["with_recommendation"] < summary["pods"]:
        warnings.append(
            "部分 Pod 尚未完成采集，流水线合计建议只覆盖已有数据的 Pod；请结合覆盖率判断。"
        )
    if tr.start < (timezone.now() - timedelta(days=retained_days)).timestamp():
        warnings.append(
            f"查询起始时间早于 {retained_days} 天保留期，更早的记录已被清理。"
        )
    warnings.append(
        "建议基于 P95/P99 和峰值自动计算，不会直接修改 YAML；请结合业务峰值和发布窗口人工确认。"
    )

    return {
        "range": _range_payload(tr.start, tr.end),
        "generated_at": int(timezone.now().timestamp()),
        "clusters": [
            {"id": cluster.id, "name": cluster.name, "enabled": cluster.enabled}
            for cluster in clusters
        ],
        "selected_cluster_id": cluster_id,
        "search": search,
        "sort": sort,
        "pipelines": rows,
        "summary": summary,
        "warnings": warnings,
        "retention_days": retained_days,
    }


def get_pipeline_detail(
    pipeline_raw,
    start_raw,
    end_raw,
    clusters: list[Cluster],
    cluster_id: int | None = None,
) -> dict[str, Any]:
    config = load_config()
    tr = parse_time_range(start_raw, end_raw, config)
    pipeline = str(pipeline_raw or "")
    records, retained_days = _query_records(
        tr,
        clusters,
        cluster_id,
        pipeline=pipeline,
    )
    entries = [_pod_entry(record) for record in records]
    group = _new_group(records[0]) if records else {
        "pipeline": pipeline or UNLABELED_PIPELINE,
        "pipeline_raw": pipeline,
        "cluster_id": cluster_id,
        "cluster_name": "-",
        "pod_count": 0,
        "running": 0,
        "finished": 0,
        "collected": 0,
        "build_ids": set(),
        "with_recommendation": 0,
        "missing_data": 0,
        "cpu_request_cores": 0.0,
        "memory_request_bytes": 0,
        "cpu_limit_cores": 0.0,
        "memory_limit_bytes": 0,
        "recommended_cpu_request_cores": 0.0,
        "recommended_memory_request_bytes": 0,
        "recommended_cpu_limit_cores": 0.0,
        "recommended_memory_limit_bytes": 0,
        "cpu_release_cores": 0.0,
        "memory_release_bytes": 0,
        "cpu_needed_cores": 0.0,
        "memory_needed_bytes": 0,
        "cpu_p95_max_cores": None,
        "memory_p95_max_bytes": None,
        "risk_counts": {},
        "confidence_counts": {"high": 0, "medium": 0, "low": 0, "none": 0},
        "partial_pods": 0,
        "oom_killed_pods": 0,
        "evicted_pods": 0,
        "restarted_pods": 0,
        "long_pending_pods": 0,
    }
    for entry in entries:
        _add_to_group(group, entry)
    summary = _finalize_group(group)

    warnings: list[str] = []
    if not records:
        warnings.append("所选时间范围内没有该流水线的 Pod 记录。")
    if summary["missing_data"]:
        warnings.append(
            f"{summary['missing_data']} 个 Pod 缺少 P95/P99 或峰值数据。"
        )
    warnings.append(
        "Pod 明细中的建议值基于该 Pod 自身的 P95/P99；流水线合计是这些建议的求和，不代表同一时刻会同时运行。"
    )
    return {
        "pipeline": pipeline or UNLABELED_PIPELINE,
        "pipeline_raw": pipeline,
        "range": _range_payload(tr.start, tr.end),
        "generated_at": int(timezone.now().timestamp()),
        "clusters": [
            {"id": cluster.id, "name": cluster.name, "enabled": cluster.enabled}
            for cluster in clusters
        ],
        "selected_cluster_id": cluster_id,
        "summary": summary,
        "pods": entries,
        "warnings": warnings,
        "retention_days": retained_days,
    }
