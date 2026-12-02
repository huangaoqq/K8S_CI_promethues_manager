"""Capacity planning derived from daily watermark snapshots.

Historical ratios are read from WatermarkSnapshot. Absolute requests and
allocatable values are fetched from Prometheus at page load, then used to turn
the historical peak ratio into a node-count recommendation.
"""
from __future__ import annotations

import math
from datetime import timedelta
from statistics import mean
from typing import Any

from django.utils import timezone

from .cluster_runtime import cluster_prometheus_config
from .config import DashboardConfig, load_config
from .exceptions import UpstreamDataError
from .metrics import finite_float, parse_vector_value
from .models import Cluster, WatermarkSnapshot
from .prometheus import PrometheusClient

PHASE_SELECTOR = 'phase=~"Pending|Running"'


def _with_matcher(metric: str, labels: str, extra_matcher: str) -> str:
    all_labels = [label for label in (labels, extra_matcher) if label]
    if not all_labels:
        return metric
    return f"{metric}{{{','.join(all_labels)}}}"


def _phase_filter(config: DashboardConfig, *, cluster_scoped: bool = False) -> str:
    # For request joins the cluster matcher is applied to the request metric;
    # the namespace/pod join then restricts the phase metric to the same Pods.
    # Standalone Pod counts need the matcher on the phase metric itself.
    extra = config.prometheus_extra_matcher if cluster_scoped else ""
    metric = _with_matcher("kube_pod_status_phase", PHASE_SELECTOR, extra)
    return f"({metric} == 1)"


def _request_expr(resource: str, config: DashboardConfig, *, legacy: bool = False) -> str:
    if legacy:
        metric_name = (
            "kube_pod_container_resource_requests_cpu_cores"
            if resource == "cpu"
            else "kube_pod_container_resource_requests_memory_bytes"
        )
        metric = _with_matcher(metric_name, "", config.prometheus_extra_matcher)
    else:
        metric = _with_matcher(
            "kube_pod_container_resource_requests",
            f'resource="{resource}"',
            config.prometheus_extra_matcher,
        )
    return f"sum({metric} and on (namespace, pod) {_phase_filter(config)})"


def _allocatable_expr(resource: str, config: DashboardConfig, *, legacy: bool = False) -> str:
    if legacy:
        metric_name = (
            "kube_node_status_allocatable_cpu_cores"
            if resource == "cpu"
            else "kube_node_status_allocatable_memory_bytes"
        )
        metric = _with_matcher(metric_name, "", config.prometheus_extra_matcher)
    else:
        metric = _with_matcher(
            "kube_node_status_allocatable",
            f'resource="{resource}"',
            config.prometheus_extra_matcher,
        )
    return f"sum({metric})"


def _node_count_expr(config: DashboardConfig, *, legacy: bool = False) -> str:
    if legacy:
        metric = _with_matcher(
            "kube_node_status_allocatable_cpu_cores",
            "",
            config.prometheus_extra_matcher,
        )
    else:
        metric = _with_matcher(
            "kube_node_status_allocatable",
            'resource="cpu"',
            config.prometheus_extra_matcher,
        )
    return f"count({metric})"


def _pod_count_expr(config: DashboardConfig) -> str:
    return f"count({_phase_filter(config, cluster_scoped=True)})"


def _query_value(client: PrometheusClient, expression: str, at: float) -> float | None:
    return parse_vector_value(client.query(expression, at))


def _current_capacity(cluster: Cluster, config: DashboardConfig) -> dict[str, Any]:
    cluster_config = cluster_prometheus_config(config, cluster)
    client = PrometheusClient(cluster_config)
    now = timezone.now().timestamp()

    def read(expressions: dict[str, str]) -> dict[str, float | None]:
        return {
            key: _query_value(client, expression, now)
            for key, expression in expressions.items()
        }

    try:
        primary = read(
            {
                "cpu_requests": _request_expr("cpu", config),
                "memory_requests": _request_expr("memory", config),
                "cpu_allocatable": _allocatable_expr("cpu", config),
                "memory_allocatable": _allocatable_expr("memory", config),
                "nodes": _node_count_expr(config),
                "pods": _pod_count_expr(config),
            }
        )
        style = "new"
        if primary["cpu_requests"] is None or primary["memory_requests"] is None:
            legacy = read(
                {
                    "cpu_requests": _request_expr("cpu", config, legacy=True),
                    "memory_requests": _request_expr("memory", config, legacy=True),
                }
            )
            primary.update({k: v for k, v in legacy.items() if v is not None})
            style = "legacy"
        if primary["cpu_allocatable"] is None or primary["memory_allocatable"] is None:
            legacy = read(
                {
                    "cpu_allocatable": _allocatable_expr("cpu", config, legacy=True),
                    "memory_allocatable": _allocatable_expr("memory", config, legacy=True),
                    "nodes": _node_count_expr(config, legacy=True),
                }
            )
            primary.update({k: v for k, v in legacy.items() if v is not None})
            style = "legacy"
    except Exception as exc:  # noqa: BLE001 - surface a friendly page error
        raise UpstreamDataError(
            "无法从 Prometheus 查询当前容量数据。",
            detail=str(exc),
        ) from exc

    if not primary["cpu_allocatable"] or not primary["memory_allocatable"]:
        raise UpstreamDataError(
            "未查询到节点 allocatable 指标。",
            detail=(
                "请确认 Prometheus 中有 kube_node_status_allocatable"
                "（或旧版 kube_node_status_allocatable_cpu_cores / _memory_bytes）。"
            ),
        )

    return {
        "cpu_requests": (
            float(primary["cpu_requests"])
            if primary["cpu_requests"] is not None
            else None
        ),
        "memory_requests": (
            int(primary["memory_requests"])
            if primary["memory_requests"] is not None
            else None
        ),
        "cpu_allocatable": float(primary["cpu_allocatable"]),
        "memory_allocatable": int(primary["memory_allocatable"]),
        "nodes": int(primary["nodes"]) if primary["nodes"] is not None else None,
        "pods": int(primary["pods"]) if primary["pods"] is not None else None,
        "metric_style": style,
    }


def _snapshot_rows(cluster: Cluster, days: int) -> list[dict[str, Any]]:
    today = timezone.localdate()
    start = today - timedelta(days=max(1, days) - 1)
    rows: list[dict[str, Any]] = []
    for snapshot in WatermarkSnapshot.objects.filter(
        cluster=cluster,
        date__gte=start,
        date__lte=today,
    ).order_by("date"):
        payload = snapshot.payload or {}
        all_summary = (payload.get("summary") or {}).get("all") or {}
        cpu = all_summary.get("cpu") or {}
        memory = all_summary.get("memory") or {}
        rows.append(
            {
                "date": snapshot.date.isoformat(),
                "cpu_peak": finite_float(cpu.get("peak")),
                "cpu_avg": finite_float(cpu.get("avg")),
                "memory_peak": finite_float(memory.get("peak")),
                "memory_avg": finite_float(memory.get("avg")),
                "data_source": "database",
            }
        )
    return rows


def _ceil_nodes(value: float) -> int:
    return max(0, int(math.ceil(value)))


def _confidence(snapshot_count: int, history_days: int, has_current: bool) -> str:
    if snapshot_count >= min(history_days, 7) and has_current:
        return "high"
    if snapshot_count >= 3 and has_current:
        return "medium"
    if snapshot_count >= 1:
        return "low"
    return "none"


def get_capacity_recommendation(
    cluster: Cluster,
    history_days: int | None = None,
) -> dict[str, Any]:
    config = load_config()
    days = max(1, min(90, int(history_days or config.capacity_history_days)))
    current = _current_capacity(cluster, config)
    rows = _snapshot_rows(cluster, days)

    current_cpu_pct = (
        current["cpu_requests"] / current["cpu_allocatable"] * 100.0
        if current["cpu_requests"] is not None
        and current["cpu_allocatable"] > 0
        else None
    )
    current_memory_pct = (
        current["memory_requests"] / current["memory_allocatable"] * 100.0
        if current["memory_requests"] is not None
        and current["memory_allocatable"] > 0
        else None
    )
    today = timezone.localdate().isoformat()
    if not any(row["date"] == today for row in rows):
        rows.append(
            {
                "date": today,
                "cpu_peak": round(current_cpu_pct, 2) if current_cpu_pct is not None else None,
                "cpu_avg": round(current_cpu_pct, 2) if current_cpu_pct is not None else None,
                "memory_peak": (
                    round(current_memory_pct, 2)
                    if current_memory_pct is not None
                    else None
                ),
                "memory_avg": (
                    round(current_memory_pct, 2)
                    if current_memory_pct is not None
                    else None
                ),
                "data_source": "prometheus-current",
            }
        )

    cpu_peaks = [row["cpu_peak"] for row in rows if row["cpu_peak"] is not None]
    memory_peaks = [
        row["memory_peak"] for row in rows if row["memory_peak"] is not None
    ]
    cpu_avgs = [row["cpu_avg"] for row in rows if row["cpu_avg"] is not None]
    memory_avgs = [
        row["memory_avg"] for row in rows if row["memory_avg"] is not None
    ]
    cpu_peak_pct = max(cpu_peaks) if cpu_peaks else current_cpu_pct
    memory_peak_pct = max(memory_peaks) if memory_peaks else current_memory_pct
    cpu_avg_pct = mean(cpu_avgs) if cpu_avgs else cpu_peak_pct
    memory_avg_pct = mean(memory_avgs) if memory_avgs else memory_peak_pct

    peak_cpu_requests = (
        current["cpu_allocatable"] * (cpu_peak_pct or 0) / 100.0
    )
    peak_memory_requests = (
        current["memory_allocatable"] * (memory_peak_pct or 0) / 100.0
    )

    node_cpu_allocatable = (
        config.capacity_node_cpu_cores * config.capacity_allocatable_ratio
    )
    node_memory_allocatable = (
        config.capacity_node_memory_gib
        * 1024**3
        * config.capacity_allocatable_ratio
    )
    target_headroom = config.capacity_target_headroom_pct / 100.0
    usable_ratio = max(0.1, 1.0 - target_headroom)
    required_cpu_allocatable = peak_cpu_requests / usable_ratio
    required_memory_allocatable = peak_memory_requests / usable_ratio

    by_cpu = (
        _ceil_nodes(required_cpu_allocatable / node_cpu_allocatable)
        if node_cpu_allocatable > 0
        else 0
    )
    by_memory = (
        _ceil_nodes(required_memory_allocatable / node_memory_allocatable)
        if node_memory_allocatable > 0
        else 0
    )
    by_pods = (
        _ceil_nodes((current["pods"] or 0) / config.capacity_node_max_pods)
        if config.capacity_node_max_pods > 0
        else 0
    )
    raw_nodes = max(by_cpu, by_memory, by_pods, config.capacity_az_count)
    recommended_nodes = (
        _ceil_nodes(raw_nodes / config.capacity_az_count) * config.capacity_az_count
    )
    recommended_nodes = max(config.capacity_az_count, recommended_nodes)

    current_nodes = current["nodes"]
    if current_nodes is None and node_cpu_allocatable > 0:
        current_nodes = _ceil_nodes(
            current["cpu_allocatable"] / node_cpu_allocatable
        )
    delta = (
        recommended_nodes - current_nodes
        if current_nodes is not None
        else None
    )
    if delta is None:
        action = "无法判断（缺少当前节点数）"
        action_tone = "unknown"
    elif delta > 0:
        action = f"建议扩容 {delta} 个节点"
        action_tone = "up"
    elif delta < 0:
        action = f"可评估缩容 {abs(delta)} 个节点"
        action_tone = "down"
    else:
        action = "保持当前节点数"
        action_tone = "keep"

    projected_cpu_pct = (
        peak_cpu_requests / (recommended_nodes * node_cpu_allocatable) * 100.0
        if recommended_nodes and node_cpu_allocatable > 0
        else None
    )
    projected_memory_pct = (
        peak_memory_requests / (recommended_nodes * node_memory_allocatable) * 100.0
        if recommended_nodes and node_memory_allocatable > 0
        else None
    )

    constraints = [
        {
            "name": "CPU",
            "required_nodes": by_cpu,
            "detail": (
                f"峰值 requests {peak_cpu_requests:.3f} core，"
                f"单节点可用 {node_cpu_allocatable:.3f} core，"
                f"目标余量 {config.capacity_target_headroom_pct:.0f}%"
            ),
        },
        {
            "name": "Memory",
            "required_nodes": by_memory,
            "detail": (
                f"峰值 requests {peak_memory_requests / 1024**3:.2f} GiB，"
                f"单节点可用 {node_memory_allocatable / 1024**3:.2f} GiB，"
                f"目标余量 {config.capacity_target_headroom_pct:.0f}%"
            ),
        },
        {
            "name": "Pod 数",
            "required_nodes": by_pods,
            "detail": (
                f"当前非终态 Pod {current['pods'] or 0} 个，"
                f"单节点最大 {config.capacity_node_max_pods} 个"
            ),
        },
    ]

    warnings: list[str] = [
        "历史绝对 requests 按当前 allocatable 比例估算；节点规格发生变化时应重新评估。",
        "建议值用于容量规划参考，不会自动修改节点池或集群规格。",
    ]
    snapshot_count = sum(1 for row in rows if row["data_source"] == "database")
    if snapshot_count < days:
        warnings.append(
            f"最近 {days} 天只有 {snapshot_count} 天水位快照；建议等待 Agent 补齐或扩大观察窗口。"
        )
    if current["pods"] is None:
        warnings.append("未查询到非终态 Pod 数，Pod 数约束未参与计算。")
    if current["cpu_requests"] is None or current["memory_requests"] is None:
        warnings.append(
            "未查询到当前 Pod requests，容量建议完全基于历史水位比例估算；"
            "请确认 Prometheus 中有 kube_pod_container_resource_requests。"
        )
    if config.capacity_az_count > 1:
        warnings.append(
            f"节点数已按 {config.capacity_az_count} 个可用区取整，实际采购还需考虑各 AZ 配额。"
        )

    return {
        "generated_at": int(timezone.now().timestamp()),
        "cluster": {
            "id": cluster.id,
            "name": cluster.name,
            "last_watch_at": (
                cluster.last_watch_at.isoformat() if cluster.last_watch_at else None
            ),
            "last_error": cluster.last_error,
        },
        "history_days": days,
        "rows": rows,
        "current": {
            **current,
            "cpu_pct": round(current_cpu_pct, 2)
            if current_cpu_pct is not None
            else None,
            "memory_pct": round(current_memory_pct, 2)
            if current_memory_pct is not None
            else None,
        },
        "observed": {
            "cpu_peak_pct": round(cpu_peak_pct, 2)
            if cpu_peak_pct is not None
            else None,
            "cpu_avg_pct": round(cpu_avg_pct, 2) if cpu_avg_pct is not None else None,
            "memory_peak_pct": round(memory_peak_pct, 2)
            if memory_peak_pct is not None
            else None,
            "memory_avg_pct": round(memory_avg_pct, 2)
            if memory_avg_pct is not None
            else None,
            "peak_cpu_requests": round(peak_cpu_requests, 6),
            "peak_memory_requests": int(peak_memory_requests),
            "snapshot_count": snapshot_count,
        },
        "settings": {
            "target_headroom_pct": config.capacity_target_headroom_pct,
            "node_cpu_cores": config.capacity_node_cpu_cores,
            "node_memory_gib": config.capacity_node_memory_gib,
            "node_max_pods": config.capacity_node_max_pods,
            "az_count": config.capacity_az_count,
            "allocatable_ratio": config.capacity_allocatable_ratio,
            "allocatable_ratio_pct": round(
                config.capacity_allocatable_ratio * 100.0, 1
            ),
            "node_cpu_allocatable": round(node_cpu_allocatable, 6),
            "node_memory_allocatable": int(node_memory_allocatable),
        },
        "recommendation": {
            "current_nodes": current_nodes,
            "recommended_nodes": recommended_nodes,
            "per_az": (
                round(recommended_nodes / config.capacity_az_count, 2)
                if config.capacity_az_count
                else None
            ),
            "delta": delta,
            "action": action,
            "action_tone": action_tone,
            "by_cpu": by_cpu,
            "by_memory": by_memory,
            "by_pods": by_pods,
            "projected_cpu_pct": round(projected_cpu_pct, 2)
            if projected_cpu_pct is not None
            else None,
            "projected_memory_pct": round(projected_memory_pct, 2)
            if projected_memory_pct is not None
            else None,
            "confidence": _confidence(snapshot_count, days, True),
        },
        "constraints": constraints,
        "warnings": warnings,
    }
