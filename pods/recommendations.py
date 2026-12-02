"""Request/limit recommendations derived from finalized lifecycle percentiles.

The recommendation is intentionally conservative and explainable:
- request tracks P95 with 20% headroom;
- limit tracks P99/peak with headroom, so CI bursts do not get throttled or OOMKilled;
- running Pods are marked low-confidence because only incremental peaks exist.
"""
from __future__ import annotations

import math
from typing import Any

from .models import PodRecord

CPU_STEP = 0.01
MEMORY_STEP = 64 * 1024**2
MIN_CPU_REQUEST = 0.01
MIN_MEMORY_REQUEST = 64 * 1024**2

CPU_REQUEST_HEADROOM = 1.20
CPU_LIMIT_HEADROOM = 1.50
MEMORY_REQUEST_HEADROOM = 1.20
MEMORY_LIMIT_HEADROOM = 1.30
PEAK_LIMIT_HEADROOM = 1.10

# Lifecycle reliability thresholds. They only add risk badges; they never
# change the P95/P99 sizing algorithm or the resource category semantics.
HIGH_RESTART_COUNT = 3
LONG_PENDING_SECONDS = 300

CONFIDENCE_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}


def _ceil_to(value: float | None, step: float) -> float | None:
    if value is None or step <= 0:
        return None
    # Subtract a tiny epsilon so 1.2000000000000002 does not round up to 1.21.
    return math.ceil(max(0.0, value) / step - 1e-9) * step


def _confidence(record: PodRecord, sample_count: int) -> str:
    if record.status == PodRecord.STATUS_RUNNING:
        return "low"
    if record.collection_status != PodRecord.COLLECTION_COLLECTED:
        return "low"
    if sample_count >= 20 and record.lifetime_seconds >= 600:
        return "high"
    if sample_count >= 10:
        return "medium"
    if sample_count > 0:
        return "low"
    return "none"


def _resolved_percentiles(
    record: PodRecord,
    *,
    p95_attr: str,
    p99_attr: str,
    sample_attr: str,
) -> tuple[float | None, float | None, int]:
    return (
        getattr(record, p95_attr, None),
        getattr(record, p99_attr, None),
        int(getattr(record, sample_attr, 0) or 0),
    )


def _risk(code: str, label: str, level: str) -> dict[str, str]:
    return {"code": code, "label": label, "level": level}


def _lifecycle_risks(record: PodRecord) -> list[dict[str, str]]:
    """Add reliability risks derived from real Kubernetes lifecycle events.

    Unknown values (old records) produce no risk: they must not be treated as
    "healthy". A known ``0`` restart count is healthy and also produces none.
    """
    risks: list[dict[str, str]] = []
    if record.oom_killed:
        risks.append(_risk("oom_killed", "曾发生 OOMKilled", "danger"))
    if record.evicted:
        risks.append(_risk("evicted", "曾被 Kubernetes 驱逐（Evicted）", "danger"))
    if (
        record.restart_count is not None
        and record.restart_count >= HIGH_RESTART_COUNT
    ):
        risks.append(
            _risk(
                "high_restart_count",
                f"容器重启 {record.restart_count} 次（≥{HIGH_RESTART_COUNT}）",
                "warn",
            )
        )
    if (
        record.pending_seconds is not None
        and record.pending_seconds >= LONG_PENDING_SECONDS
    ):
        risks.append(
            _risk(
                "long_pending",
                f"调度等待 {int(round(record.pending_seconds))} 秒"
                f"（≥{LONG_PENDING_SECONDS}）",
                "warn",
            )
        )
    return risks


def _recommend_cpu(
    record: PodRecord,
    p95: float | None,
    p99: float | None,
    sample_count: int,
) -> dict[str, Any] | None:
    peak = record.cpu_peak_cores
    observed = p95 if p95 is not None else peak
    if observed is None:
        return None
    tail = p99 if p99 is not None else peak
    recommended_request = _ceil_to(
        max(observed * CPU_REQUEST_HEADROOM, MIN_CPU_REQUEST), CPU_STEP
    )
    recommended_limit = _ceil_to(
        max(
            recommended_request or MIN_CPU_REQUEST,
            (tail if tail is not None else observed) * CPU_LIMIT_HEADROOM,
            (peak if peak is not None else observed) * PEAK_LIMIT_HEADROOM,
        ),
        CPU_STEP,
    )
    current_request = record.cpu_request_cores
    current_limit = record.cpu_limit_cores
    risks: list[dict[str, str]] = []
    if current_request is None:
        risks.append(_risk("missing_request", "未设置 CPU request", "warn"))
    if current_limit is None:
        risks.append(_risk("missing_limit", "未设置 CPU limit", "warn"))
    if (
        current_limit is not None
        and current_limit > 0
        and peak is not None
        and peak > current_limit * 1.001
    ):
        risks.append(
            _risk("limit_below_peak", "CPU limit 低于历史峰值，可能被 throttling", "danger")
        )
    if (
        current_request is not None
        and current_request > 0
        and observed > 0
        and observed > current_request * 1.05
    ):
        risks.append(_risk("request_below_p95", "CPU request 低于 P95", "warn"))
    if (
        current_request is not None
        and current_request > 0
        and observed > 0
        and current_request > observed * 2
    ):
        risks.append(_risk("request_above_p95", "CPU request 明显高于 P95", "info"))
    release = (
        max(0.0, current_request - recommended_request)
        if current_request is not None and recommended_request is not None
        else None
    )
    increase = (
        max(0.0, recommended_request - current_request)
        if current_request is not None and recommended_request is not None
        else None
    )
    return {
        "current_request": current_request,
        "current_limit": current_limit,
        "p95": round(p95, 6) if p95 is not None else None,
        "p99": round(p99, 6) if p99 is not None else None,
        "peak": round(peak, 6) if peak is not None else None,
        "recommended_request": round(recommended_request, 6),
        "recommended_limit": round(recommended_limit, 6),
        "request_delta": (
            round(recommended_request - current_request, 6)
            if current_request is not None and recommended_request is not None
            else None
        ),
        "limit_delta": (
            round(recommended_limit - current_limit, 6)
            if current_limit is not None and recommended_limit is not None
            else None
        ),
        "releasable_request": round(release, 6) if release is not None else None,
        "needed_request": round(increase, 6) if increase is not None else None,
        "sample_count": sample_count,
        "confidence": _confidence(record, sample_count),
        "risks": risks,
    }


def _recommend_memory(
    record: PodRecord,
    p95: float | None,
    p99: float | None,
    sample_count: int,
) -> dict[str, Any] | None:
    peak = record.memory_peak_bytes
    observed = p95 if p95 is not None else peak
    if observed is None:
        return None
    tail = p99 if p99 is not None else peak
    recommended_request = _ceil_to(
        max(observed * MEMORY_REQUEST_HEADROOM, MIN_MEMORY_REQUEST), MEMORY_STEP
    )
    recommended_limit = _ceil_to(
        max(
            recommended_request or MIN_MEMORY_REQUEST,
            (tail if tail is not None else observed) * MEMORY_LIMIT_HEADROOM,
            (peak if peak is not None else observed) * PEAK_LIMIT_HEADROOM,
        ),
        MEMORY_STEP,
    )
    current_request = record.memory_request_bytes
    current_limit = record.memory_limit_bytes
    risks: list[dict[str, str]] = []
    if current_request is None:
        risks.append(_risk("missing_request", "未设置 Memory request", "warn"))
    if current_limit is None:
        risks.append(_risk("missing_limit", "未设置 Memory limit", "warn"))
    if (
        current_limit is not None
        and current_limit > 0
        and peak is not None
        and peak > current_limit * 1.001
    ):
        risks.append(
            _risk("limit_below_peak", "Memory limit 低于历史峰值，存在 OOM 风险", "danger")
        )
    if (
        current_request is not None
        and current_request > 0
        and observed > 0
        and observed > current_request * 1.05
    ):
        risks.append(_risk("request_below_p95", "Memory request 低于 P95", "warn"))
    if (
        current_request is not None
        and current_request > 0
        and observed > 0
        and current_request > observed * 2
    ):
        risks.append(_risk("request_above_p95", "Memory request 明显高于 P95", "info"))
    release = (
        max(0, int(current_request - recommended_request))
        if current_request is not None and recommended_request is not None
        else None
    )
    increase = (
        max(0, int(recommended_request - current_request))
        if current_request is not None and recommended_request is not None
        else None
    )
    return {
        "current_request": current_request,
        "current_limit": current_limit,
        "p95": int(round(p95)) if p95 is not None else None,
        "p99": int(round(p99)) if p99 is not None else None,
        "peak": int(round(peak)) if peak is not None else None,
        "recommended_request": int(round(recommended_request)),
        "recommended_limit": int(round(recommended_limit)),
        "request_delta": (
            int(round(recommended_request - current_request))
            if current_request is not None and recommended_request is not None
            else None
        ),
        "limit_delta": (
            int(round(recommended_limit - current_limit))
            if current_limit is not None and recommended_limit is not None
            else None
        ),
        "releasable_request": release,
        "needed_request": increase,
        "sample_count": sample_count,
        "confidence": _confidence(record, sample_count),
        "risks": risks,
    }


def recommend_pod(record: PodRecord) -> dict[str, Any]:
    """Return explainable CPU/Memory sizing recommendations for one Pod.

    Percentiles and sample counts are persisted by the Agent when a Pod
    finishes; full timeline curves are not stored in the application database.
    """
    cpu_p95, cpu_p99, cpu_samples = _resolved_percentiles(
        record,
        p95_attr="cpu_p95_cores",
        p99_attr="cpu_p99_cores",
        sample_attr="cpu_sample_count",
    )
    mem_p95, mem_p99, mem_samples = _resolved_percentiles(
        record,
        p95_attr="memory_p95_bytes",
        p99_attr="memory_p99_bytes",
        sample_attr="memory_sample_count",
    )
    cpu = _recommend_cpu(record, cpu_p95, cpu_p99, cpu_samples)
    memory = _recommend_memory(record, mem_p95, mem_p99, mem_samples)
    available = cpu is not None or memory is not None
    partial = (
        record.status == PodRecord.STATUS_RUNNING
        or record.collection_status != PodRecord.COLLECTION_COLLECTED
    )
    confidences = [
        item["confidence"] for item in (cpu, memory) if item is not None
    ]
    confidence = min(
        confidences, key=lambda value: CONFIDENCE_ORDER.get(value, 0)
    ) if confidences else "none"
    risks: list[dict[str, str]] = []
    seen: set[str] = set()
    for resource_name, item in (("cpu", cpu), ("memory", memory)):
        for risk in (item or {}).get("risks") or []:
            key = f"{resource_name}:{risk['code']}"
            if key in seen:
                continue
            seen.add(key)
            risk = dict(risk)
            risk["resource"] = resource_name
            risks.append(risk)
    for risk in _lifecycle_risks(record):
        if risk["code"] in seen:
            continue
        seen.add(risk["code"])
        risk = dict(risk)
        risk["resource"] = "pod"
        risks.append(risk)
    if partial:
        risks.append(
            _risk(
                "partial_data",
                "运行中或采集未完成，建议等全生命周期采集完成后再确认",
                "info",
            )
        )
    return {
        "available": available,
        "confidence": confidence,
        "partial": partial,
        "reason": "" if available else "缺少 CPU/Memory 采样数据，暂无法给出建议",
        "cpu": cpu,
        "memory": memory,
        "risks": risks,
    }
