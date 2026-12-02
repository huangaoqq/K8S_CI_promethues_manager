"""Rule-based pipeline request optimization list.

The rule is intentionally simple and explainable:
- Compute lifetime peak / current request for CPU and Memory.
- If the ratio is above the maximum safety threshold or below the minimum
  safety threshold, suggest ``peak / (suggested percentage / 100)``.
- Otherwise keep the current request.

The report is DB-only. It uses the lifecycle peaks persisted by the Agent and
never queries Prometheus on page load.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Iterable

from django.db.models import Q
from django.utils import timezone

from .config import load_config
from .exceptions import AppError
from .models import Cluster, DashboardSetting, PodRecord, UserProfile
from .services import _range_payload, parse_time_range

UNLABELED_PIPELINE = "未标记流水线"

RULE_KEYS = (
    "cpu_max_pct",
    "cpu_min_pct",
    "cpu_suggested_pct",
    "memory_max_pct",
    "memory_min_pct",
    "memory_suggested_pct",
)
RULE_LABELS = {
    "cpu_max_pct": "CPU 最大安全阈值",
    "cpu_min_pct": "CPU 最小安全阈值",
    "cpu_suggested_pct": "CPU 建议值",
    "memory_max_pct": "Memory 最大安全阈值",
    "memory_min_pct": "Memory 最小安全阈值",
    "memory_suggested_pct": "Memory 建议值",
}


def _profile_for(user) -> UserProfile:
    return UserProfile.get_or_create_for_user(user)


def _serialize_rule(profile: UserProfile) -> dict[str, Any]:
    return {
        "cpu_max_pct": profile.pipeline_cpu_max_pct,
        "cpu_min_pct": profile.pipeline_cpu_min_pct,
        "cpu_suggested_pct": profile.pipeline_cpu_suggested_pct,
        "memory_max_pct": profile.pipeline_memory_max_pct,
        "memory_min_pct": profile.pipeline_memory_min_pct,
        "memory_suggested_pct": profile.pipeline_memory_suggested_pct,
        "updated_at": (
            profile.updated_at.isoformat() if profile.updated_at else None
        ),
    }


def get_pipeline_rule(user) -> dict[str, Any]:
    return _serialize_rule(_profile_for(user))


def _rule_number(payload: dict, key: str, current: float) -> float:
    raw = payload.get(key, current)
    if raw is None or raw == "":
        raise AppError(
            f"{RULE_LABELS[key]}不能为空。",
            code="invalid_pipeline_rule",
        )
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise AppError(
            f"{RULE_LABELS[key]}必须是数字。",
            code="invalid_pipeline_rule",
        ) from exc
    if not 0 <= value <= 1000:
        raise AppError(
            f"{RULE_LABELS[key]}必须在 0~1000 之间。",
            code="invalid_pipeline_rule",
        )
    return round(value, 4)


def update_pipeline_rule(payload: dict, user) -> dict[str, Any]:
    profile = _profile_for(user)
    values = {
        "cpu_max_pct": _rule_number(
            payload, "cpu_max_pct", profile.pipeline_cpu_max_pct
        ),
        "cpu_min_pct": _rule_number(
            payload, "cpu_min_pct", profile.pipeline_cpu_min_pct
        ),
        "cpu_suggested_pct": _rule_number(
            payload,
            "cpu_suggested_pct",
            profile.pipeline_cpu_suggested_pct,
        ),
        "memory_max_pct": _rule_number(
            payload, "memory_max_pct", profile.pipeline_memory_max_pct
        ),
        "memory_min_pct": _rule_number(
            payload, "memory_min_pct", profile.pipeline_memory_min_pct
        ),
        "memory_suggested_pct": _rule_number(
            payload,
            "memory_suggested_pct",
            profile.pipeline_memory_suggested_pct,
        ),
    }
    if values["cpu_max_pct"] <= values["cpu_min_pct"]:
        raise AppError(
            "CPU 最大安全阈值必须大于最小安全阈值。",
            code="invalid_pipeline_rule",
        )
    if values["memory_max_pct"] <= values["memory_min_pct"]:
        raise AppError(
            "Memory 最大安全阈值必须大于最小安全阈值。",
            code="invalid_pipeline_rule",
        )
    if values["cpu_suggested_pct"] <= 0:
        raise AppError(
            "CPU 建议值必须大于 0。",
            code="invalid_pipeline_rule",
        )
    if values["memory_suggested_pct"] <= 0:
        raise AppError(
            "Memory 建议值必须大于 0。",
            code="invalid_pipeline_rule",
        )

    profile.pipeline_cpu_max_pct = values["cpu_max_pct"]
    profile.pipeline_cpu_min_pct = values["cpu_min_pct"]
    profile.pipeline_cpu_suggested_pct = values["cpu_suggested_pct"]
    profile.pipeline_memory_max_pct = values["memory_max_pct"]
    profile.pipeline_memory_min_pct = values["memory_min_pct"]
    profile.pipeline_memory_suggested_pct = values["memory_suggested_pct"]
    profile.save(
        update_fields=[
            "pipeline_cpu_max_pct",
            "pipeline_cpu_min_pct",
            "pipeline_cpu_suggested_pct",
            "pipeline_memory_max_pct",
            "pipeline_memory_min_pct",
            "pipeline_memory_suggested_pct",
            "updated_at",
        ]
    )
    return _serialize_rule(profile)


def _pct_of_request(peak, request) -> float | None:
    if peak is None or request is None or request <= 0:
        return None
    return float(peak) / float(request) * 100.0


def _direction(pct: float | None, max_pct: float, min_pct: float) -> str:
    if pct is None:
        return ""
    if pct > max_pct:
        return "high"
    if pct < min_pct:
        return "low"
    return ""


def _suggested_value(peak, suggested_pct: float):
    """Convert a peak into a request using the target peak/request ratio.

    ``suggested_pct`` is stored as a percentage (e.g. 60 means 60%), so the
    conversion is ``peak / (suggested_pct / 100)``.
    """
    if peak is None or suggested_pct <= 0:
        return None
    return float(peak) / (float(suggested_pct) / 100.0)


def _pod_entry(record: PodRecord, rule: dict[str, Any]) -> dict[str, Any]:
    cpu_pct = _pct_of_request(record.cpu_peak_cores, record.cpu_request_cores)
    memory_pct = _pct_of_request(
        record.memory_peak_bytes, record.memory_request_bytes
    )
    cpu_direction = _direction(
        cpu_pct, rule["cpu_max_pct"], rule["cpu_min_pct"]
    )
    memory_direction = _direction(
        memory_pct, rule["memory_max_pct"], rule["memory_min_pct"]
    )
    cpu_suggested = (
        _suggested_value(record.cpu_peak_cores, rule["cpu_suggested_pct"])
        if cpu_direction
        else None
    )
    memory_suggested = (
        _suggested_value(
            record.memory_peak_bytes, rule["memory_suggested_pct"]
        )
        if memory_direction
        else None
    )
    cpu_delta = (
        cpu_suggested - record.cpu_request_cores
        if cpu_suggested is not None
        and record.cpu_request_cores is not None
        else None
    )
    memory_delta = (
        memory_suggested - record.memory_request_bytes
        if memory_suggested is not None
        and record.memory_request_bytes is not None
        else None
    )
    missing = []
    if cpu_pct is None:
        missing.append("CPU")
    if memory_pct is None:
        missing.append("MEM")
    return {
        "id": record.id,
        "uid": record.uid,
        "cluster_id": record.cluster_id,
        "cluster_name": record.cluster.name if record.cluster_id else "-",
        "namespace": record.namespace,
        "pod_name": record.name,
        "pipeline": record.pipeline or UNLABELED_PIPELINE,
        "pipeline_raw": record.pipeline or "",
        "build_id": record.build_id,
        "status": record.status,
        "cpu_request": record.cpu_request_cores,
        "cpu_peak": record.cpu_peak_cores,
        "cpu_peak_pct": round(cpu_pct, 2) if cpu_pct is not None else None,
        "cpu_direction": cpu_direction,
        "cpu_suggested_request": (
            round(cpu_suggested, 6)
            if cpu_suggested is not None
            else None
        ),
        "cpu_delta": (
            round(cpu_delta, 6) if cpu_delta is not None else None
        ),
        "cpu_release": (
            round(max(0.0, -cpu_delta), 6)
            if cpu_delta is not None
            else None
        ),
        "cpu_increase": (
            round(max(0.0, cpu_delta), 6)
            if cpu_delta is not None
            else None
        ),
        "memory_request": record.memory_request_bytes,
        "memory_peak": record.memory_peak_bytes,
        "memory_peak_pct": (
            round(memory_pct, 2) if memory_pct is not None else None
        ),
        "memory_direction": memory_direction,
        "memory_suggested_request": (
            int(round(memory_suggested))
            if memory_suggested is not None
            else None
        ),
        "memory_delta": (
            int(round(memory_delta)) if memory_delta is not None else None
        ),
        "memory_release": (
            max(0, int(round(-memory_delta)))
            if memory_delta is not None
            else None
        ),
        "memory_increase": (
            max(0, int(round(memory_delta)))
            if memory_delta is not None
            else None
        ),
        "adjusted": bool(cpu_direction or memory_direction),
        "missing": missing,
    }


def _query_records(
    tr,
    clusters: Iterable[Cluster],
    cluster_id: int | None,
    search: str,
) -> tuple[list[PodRecord], int]:
    config = load_config()
    retained_days = DashboardSetting.current_retention_days(
        config.default_retention_days
    )
    cutoff = timezone.now() - timedelta(days=retained_days)
    visible_floor = max(tr.start_dt, cutoff)
    allowed_ids = [cluster.id for cluster in clusters]
    qs = PodRecord.objects.filter(
        cluster_id__in=allowed_ids,
        status=PodRecord.STATUS_FINISHED,
        created_at__lte=tr.end_dt,
    )
    if cluster_id is not None:
        qs = qs.filter(cluster_id=cluster_id)
    qs = qs.filter(
        Q(finished_at__gte=visible_floor)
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


def _new_group(record: PodRecord) -> dict[str, Any]:
    return {
        "cluster_id": record.cluster_id,
        "cluster_name": record.cluster.name if record.cluster_id else "-",
        "pipeline": record.pipeline or UNLABELED_PIPELINE,
        "pipeline_raw": record.pipeline or "",
        "pod_count": 0,
        "missing_pods": 0,
        "adjusted_pods": 0,
        "cpu_request_pods": 0,
        "cpu_adjusted_pods": 0,
        "cpu_high_pods": 0,
        "cpu_low_pods": 0,
        "cpu_request_total": 0.0,
        "cpu_suggested_total": 0.0,
        "cpu_peak_pct_max": None,
        "memory_request_pods": 0,
        "memory_adjusted_pods": 0,
        "memory_high_pods": 0,
        "memory_low_pods": 0,
        "memory_request_total": 0,
        "memory_suggested_total": 0.0,
        "memory_peak_pct_max": None,
    }


def _add_to_group(group: dict[str, Any], entry: dict[str, Any]) -> None:
    group["pod_count"] += 1
    if entry["missing"]:
        group["missing_pods"] += 1
    if entry["adjusted"]:
        group["adjusted_pods"] += 1

    if entry["cpu_request"] is not None:
        group["cpu_request_pods"] += 1
        group["cpu_request_total"] += entry["cpu_request"]
        if entry["cpu_suggested_request"] is not None:
            group["cpu_suggested_total"] += entry["cpu_suggested_request"]
            group["cpu_adjusted_pods"] += 1
        else:
            group["cpu_suggested_total"] += entry["cpu_request"]
    if entry["cpu_direction"] == "high":
        group["cpu_high_pods"] += 1
    elif entry["cpu_direction"] == "low":
        group["cpu_low_pods"] += 1
    if entry["cpu_peak_pct"] is not None:
        current = group["cpu_peak_pct_max"]
        group["cpu_peak_pct_max"] = (
            entry["cpu_peak_pct"]
            if current is None
            else max(current, entry["cpu_peak_pct"])
        )

    if entry["memory_request"] is not None:
        group["memory_request_pods"] += 1
        group["memory_request_total"] += int(entry["memory_request"])
        if entry["memory_suggested_request"] is not None:
            group["memory_suggested_total"] += entry[
                "memory_suggested_request"
            ]
            group["memory_adjusted_pods"] += 1
        else:
            group["memory_suggested_total"] += int(entry["memory_request"])
    if entry["memory_direction"] == "high":
        group["memory_high_pods"] += 1
    elif entry["memory_direction"] == "low":
        group["memory_low_pods"] += 1
    if entry["memory_peak_pct"] is not None:
        current = group["memory_peak_pct_max"]
        group["memory_peak_pct_max"] = (
            entry["memory_peak_pct"]
            if current is None
            else max(current, entry["memory_peak_pct"])
        )


def _finalize_group(group: dict[str, Any]) -> dict[str, Any]:
    if group["cpu_request_pods"]:
        current = round(group["cpu_request_total"], 6)
        suggested = round(group["cpu_suggested_total"], 6)
        group["cpu_request_total"] = current
        group["cpu_suggested_total"] = suggested
        group["cpu_delta"] = round(suggested - current, 6)
        group["cpu_release"] = round(max(0.0, current - suggested), 6)
        group["cpu_increase"] = round(max(0.0, suggested - current), 6)
    else:
        group["cpu_request_total"] = None
        group["cpu_suggested_total"] = None
        group["cpu_delta"] = None
        group["cpu_release"] = None
        group["cpu_increase"] = None

    if group["memory_request_pods"]:
        current = int(group["memory_request_total"])
        suggested = int(round(group["memory_suggested_total"]))
        group["memory_request_total"] = current
        group["memory_suggested_total"] = suggested
        group["memory_delta"] = suggested - current
        group["memory_release"] = max(0, current - suggested)
        group["memory_increase"] = max(0, suggested - current)
    else:
        group["memory_request_total"] = None
        group["memory_suggested_total"] = None
        group["memory_delta"] = None
        group["memory_release"] = None
        group["memory_increase"] = None
    return group


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def sum_optional(key: str) -> float | int | None:
        values = [row[key] for row in rows if row[key] is not None]
        if not values:
            return None
        return sum(values)

    return {
        "pipelines": len(rows),
        "pods": sum(row["pod_count"] for row in rows),
        "adjusted_pods": sum(row["adjusted_pods"] for row in rows),
        "missing_pods": sum(row["missing_pods"] for row in rows),
        "cpu_adjusted_pods": sum(row["cpu_adjusted_pods"] for row in rows),
        "memory_adjusted_pods": sum(
            row["memory_adjusted_pods"] for row in rows
        ),
        "cpu_request_total": sum_optional("cpu_request_total"),
        "cpu_suggested_total": sum_optional("cpu_suggested_total"),
        "cpu_release": sum_optional("cpu_release"),
        "cpu_increase": sum_optional("cpu_increase"),
        "memory_request_total": sum_optional("memory_request_total"),
        "memory_suggested_total": sum_optional("memory_suggested_total"),
        "memory_release": sum_optional("memory_release"),
        "memory_increase": sum_optional("memory_increase"),
    }


def get_pipeline_spec_report(
    start_raw,
    end_raw,
    clusters: list[Cluster],
    cluster_id: int | None = None,
    search: str = "",
    rule: dict[str, Any] | None = None,
    user=None,
) -> dict[str, Any]:
    config = load_config()
    tr = parse_time_range(start_raw, end_raw, config)
    if rule is None:
        if user is None:
            raise AppError("缺少优化规则。", code="invalid_pipeline_rule")
        rule = get_pipeline_rule(user)
    records, retained_days = _query_records(
        tr,
        clusters,
        cluster_id,
        search,
    )

    groups: dict[tuple[int, str], dict[str, Any]] = {}
    pod_rows: list[dict[str, Any]] = []
    for record in records:
        key = (record.cluster_id, record.pipeline or "")
        group = groups.get(key)
        if group is None:
            group = _new_group(record)
            groups[key] = group
        entry = _pod_entry(record, rule)
        pod_rows.append(entry)
        _add_to_group(group, entry)
    rows = [_finalize_group(group) for group in groups.values()]
    rows.sort(
        key=lambda row: (
            -row["adjusted_pods"],
            row["pipeline"].casefold(),
            row["cluster_name"].casefold(),
        )
    )
    pod_rows.sort(
        key=lambda row: (
            row["pipeline"].casefold(),
            row["pod_name"].casefold(),
            row["namespace"].casefold(),
        )
    )

    warnings: list[str] = []
    if not records:
        warnings.append(
            "所选时间范围内没有已结束的 Pod。该清单只统计已结束 Pod 的全生命周期峰值。"
        )
    missing = sum(1 for record in records if (
        _pct_of_request(record.cpu_peak_cores, record.cpu_request_cores)
        is None
        or _pct_of_request(record.memory_peak_bytes, record.memory_request_bytes)
        is None
    ))
    if missing:
        warnings.append(
            f"{missing} 个 Pod 缺少 request 或峰值，未参与对应资源的建议计算。"
        )
    warnings.append(
        "规则口径：峰值 / request 百分比高于最大安全阈值或低于最小安全阈值时，"
        "建议 request = 峰值 ÷ (建议值% / 100)。"
    )
    if tr.start < (timezone.now() - timedelta(days=retained_days)).timestamp():
        warnings.append(
            f"查询起始时间早于 {retained_days} 天保留期，更早的记录已被清理。"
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
        "rule": rule,
        "pipelines": rows,
        "pod_rows": pod_rows,
        "summary": _summary(rows),
        "warnings": warnings,
        "retention_days": retained_days,
    }
