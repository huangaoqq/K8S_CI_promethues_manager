"""PromQL construction and numeric helpers shared by web and agent code."""
from __future__ import annotations

import json
import math
import re
from typing import Any, Iterable

from .config import DashboardConfig

_USAGE_EXTRA = 'container!="POD",container!="",pod!=""'


def promql_string(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def clean_pct(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def usage_percent(peak: float | None, limit: float | None) -> float | None:
    if peak is None or limit is None or limit <= 0:
        return None
    return round((peak / limit) * 100.0, 4)


def namespaces_regex(namespaces: Iterable[str]) -> str:
    items = [item for item in namespaces if item]
    if not items:
        return ""
    return "^(?:" + "|".join(re.escape(item) for item in items) + ")$"


def _selector(config: DashboardConfig, *, namespace: str | None = None, pod: str | None = None) -> str:
    parts: list[str] = [_USAGE_EXTRA]
    if namespace is not None:
        parts.append(f"namespace={promql_string(namespace)}")
    if pod is not None:
        parts.append(f"pod={promql_string(pod)}")
    if config.prometheus_extra_matcher:
        parts.append(config.prometheus_extra_matcher)
    return "{" + ",".join(parts) + "}"


def _aggregate_selector(config: DashboardConfig, namespaces: Iterable[str]) -> str:
    regex = namespaces_regex(namespaces)
    parts = [_USAGE_EXTRA]
    if regex:
        parts.append(f"namespace=~{promql_string(regex)}")
    if config.prometheus_extra_matcher:
        parts.append(config.prometheus_extra_matcher)
    return "{" + ",".join(parts) + "}"


def cpu_usage_expr(config: DashboardConfig, namespace: str, pod: str) -> str:
    selector = _selector(config, namespace=namespace, pod=pod)
    return (
        f"sum by (namespace, pod) "
        f"(rate({config.cpu_usage_metric}{selector}[{config.cpu_rate_window}]))"
    )


def memory_usage_expr(config: DashboardConfig, namespace: str, pod: str) -> str:
    selector = _selector(config, namespace=namespace, pod=pod)
    return f"sum by (namespace, pod) ({config.memory_usage_metric}{selector})"


def aggregate_cpu_usage_expr(config: DashboardConfig, namespaces: Iterable[str]) -> str:
    selector = _aggregate_selector(config, namespaces)
    return (
        f"sum by (namespace, pod) "
        f"(rate({config.cpu_usage_metric}{selector}[{config.cpu_rate_window}]))"
    )


def aggregate_memory_usage_expr(config: DashboardConfig, namespaces: Iterable[str]) -> str:
    selector = _aggregate_selector(config, namespaces)
    return f"sum by (namespace, pod) ({config.memory_usage_metric}{selector})"


def detail_step_for(config: DashboardConfig, duration_seconds: float) -> int:
    target = math.ceil(duration_seconds / max(1, config.detail_max_points))
    step = max(
        config.detail_step_min_seconds,
        min(config.detail_step_max_seconds, target),
    )
    return int(max(1, min(step, duration_seconds)))


def collection_step_for(config: DashboardConfig, duration_seconds: float) -> int:
    target = math.ceil(duration_seconds / max(1, config.collection_metrics_max_points))
    step = max(config.collection_metrics_step_seconds, target)
    return int(max(1, min(step, duration_seconds)))


def parse_matrix_points(
    result: list[dict[str, Any]],
    *,
    decimals: int = 6,
) -> list[list[float]]:
    """Return the first non-empty series as [[epoch_seconds, value], ...]."""
    for item in result:
        if not isinstance(item, dict):
            continue
        points: list[list[float]] = []
        for sample in item.get("values") or []:
            if not isinstance(sample, list) or len(sample) < 2:
                continue
            ts = finite_float(sample[0])
            value = finite_float(sample[1])
            if ts is None or value is None:
                continue
            points.append([round(ts, 3), round(value, decimals)])
        if points:
            return points
    return []


def parse_vector_map(result: list[dict[str, Any]]) -> dict[tuple[str, str], float]:
    values: dict[tuple[str, str], float] = {}
    for item in result:
        if not isinstance(item, dict):
            continue
        metric = item.get("metric") or {}
        namespace = str(metric.get("namespace", ""))
        pod = str(metric.get("pod", ""))
        if not namespace or not pod:
            continue
        sample = item.get("value")
        if not isinstance(sample, list) or len(sample) < 2:
            continue
        value = finite_float(sample[1])
        if value is None:
            continue
        key = (namespace, pod)
        previous = values.get(key)
        values[key] = value if previous is None else max(previous, value)
    return values


def max_point_value(points: list[list[float]] | None) -> float | None:
    if not points:
        return None
    return max(float(point[1]) for point in points)


def percentile(values: Iterable[Any] | None, pct: float) -> float | None:
    """Linear-interpolated percentile for a small list of samples."""
    if values is None:
        return None
    cleaned = sorted(
        value
        for value in (finite_float(item) for item in values)
        if value is not None
    )
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    ratio = max(0.0, min(100.0, float(pct))) / 100.0
    rank = (len(cleaned) - 1) * ratio
    lower = int(math.floor(rank))
    upper = int(math.ceil(rank))
    if lower == upper:
        return cleaned[lower]
    fraction = rank - lower
    return cleaned[lower] + (cleaned[upper] - cleaned[lower]) * fraction


def parse_vector_value(result: list[dict[str, Any]]) -> float | None:
    """Return the first scalar value from an instant-query vector."""
    for item in result:
        if not isinstance(item, dict):
            continue
        sample = item.get("value")
        if isinstance(sample, list) and len(sample) >= 2:
            return finite_float(sample[1])
    return None


def clip_points(
    points: list[list[float]] | None,
    start: float,
    end: float,
) -> list[list[float]]:
    if not points:
        return []
    return [
        point
        for point in points
        if isinstance(point, list)
        and len(point) >= 2
        and start <= float(point[0]) <= end
    ]
