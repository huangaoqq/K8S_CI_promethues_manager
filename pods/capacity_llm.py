"""LLM-assisted capacity analysis from persisted daily watermark snapshots."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, time, timedelta
from statistics import mean
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .capacity import get_capacity_recommendation
from .config import DashboardConfig, load_config
from .exceptions import AppError
from .metrics import finite_float
from .models import CapacityAnalysis, Cluster, LLMSetting, WatermarkSnapshot
from .webhook_security import validate_webhook_url

logger = logging.getLogger(__name__)

HIGH_THRESHOLD_PCT = 95.0
MAX_ANALYSIS_DAYS = 90
WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
PROVIDERS = ("deepseek", "qwen")
PROVIDER_LABELS = {"deepseek": "DeepSeek", "qwen": "千问"}
PROVIDER_ENV_KEYS = {"deepseek": "LLM_API_KEY", "qwen": "QWEN_API_KEY"}


def _local_timezone():
    try:
        return ZoneInfo(settings.TIME_ZONE)
    except Exception:  # noqa: BLE001 - fall back to Django timezone
        return timezone.get_current_timezone()


def _mask_key(api_key: str) -> str:
    if not api_key:
        return ""
    if len(api_key) <= 8:
        return "****"
    return f"{api_key[:3]}…{api_key[-4:]}"


def _cache_key(
    cluster: Cluster,
    provider: str,
    base_url: str,
    model: str,
) -> str:
    signature = hashlib.sha256(
        f"{base_url}|{model}".encode("utf-8")
    ).hexdigest()[:12]
    return (
        f"capacity-llm:{cluster.id}:{provider}:"
        f"{timezone.localdate().isoformat()}:{signature}"
    )


def _cache_timeout() -> int:
    now = timezone.localtime()
    tomorrow = datetime.combine(
        now.date() + timedelta(days=1),
        time.min,
        tzinfo=now.tzinfo,
    )
    return max(60, int((tomorrow - now).total_seconds()))


def _read_cached_analysis(key: str) -> dict | None:
    try:
        value = cache.get(key)
    except Exception:  # noqa: BLE001 - cache outage is non-fatal
        logger.warning("Capacity analysis cache read failed", exc_info=True)
        return None
    return value if isinstance(value, dict) and value.get("result") else None


def _write_cached_analysis(key: str, payload: dict) -> None:
    try:
        cache.set(key, payload, timeout=_cache_timeout())
    except Exception:  # noqa: BLE001 - cache outage is non-fatal
        logger.warning("Capacity analysis cache write failed", exc_info=True)


def _provider_defaults(config: DashboardConfig, provider: str) -> dict:
    if provider == "qwen":
        return {
            "base_url": config.llm_qwen_base_url,
            "model": config.llm_qwen_model,
            "timeout_seconds": config.llm_qwen_timeout_seconds,
        }
    return {
        "base_url": config.llm_deepseek_base_url,
        "model": config.llm_deepseek_model,
        "timeout_seconds": config.llm_deepseek_timeout_seconds,
    }


def _resolved_api_key(setting: LLMSetting, provider: str) -> tuple[str, str]:
    try:
        stored = setting.get_api_key(provider)
    except Exception:  # noqa: BLE001 - a broken key should not break the page
        stored = ""
    if stored:
        return stored, "database"
    env_key = os.environ.get(PROVIDER_ENV_KEYS.get(provider, ""), "").strip()
    if env_key:
        return env_key, "environment"
    return "", ""


def _active_provider_config(
    setting: LLMSetting,
    config: DashboardConfig,
) -> tuple[str, dict]:
    provider = setting.active_provider
    defaults = _provider_defaults(config, provider)
    stored = setting.get_provider_config(provider)
    return provider, {
        "base_url": (stored.get("base_url") or "").strip()
        or defaults["base_url"],
        "model": (stored.get("model") or "").strip()
        or defaults["model"],
        "timeout_seconds": int(
            stored.get("timeout_seconds") or defaults["timeout_seconds"]
        ),
    }


def get_llm_settings(
    config: DashboardConfig | None = None,
    *,
    include_secret: bool = False,
) -> dict:
    config = config or load_config()
    setting = LLMSetting.get_solo()
    providers = {}
    for provider in PROVIDERS:
        defaults = _provider_defaults(config, provider)
        stored = setting.get_provider_config(provider)
        api_key, api_key_source = _resolved_api_key(setting, provider)
        providers[provider] = {
            "label": PROVIDER_LABELS[provider],
            "base_url": (stored.get("base_url") or "").strip()
            or defaults["base_url"],
            "model": (stored.get("model") or "").strip()
            or defaults["model"],
            "timeout_seconds": int(
                stored.get("timeout_seconds")
                or defaults["timeout_seconds"]
            ),
            "has_api_key": bool(api_key),
            "api_key_hint": _mask_key(api_key),
            "api_key": api_key if include_secret else "",
            "api_key_source": api_key_source,
        }
    return {
        "active_provider": setting.active_provider,
        "providers": providers,
        "max_tokens": config.llm_max_tokens,
        "allow_private": config.llm_allow_private,
        "updated_at": (
            setting.updated_at.isoformat() if setting.updated_at else None
        ),
    }


def _provider_from_payload(payload: dict, setting: LLMSetting) -> str:
    provider = str(
        payload.get("provider")
        or setting.active_provider
        or "deepseek"
    ).strip().lower()
    if provider not in PROVIDERS:
        raise AppError(
            "大模型提供商必须是 deepseek 或 qwen。",
            code="invalid_llm_provider",
        )
    return provider


def update_llm_settings(
    payload: dict,
    config: DashboardConfig | None = None,
) -> LLMSetting:
    config = config or load_config()
    setting = LLMSetting.get_solo()
    provider = _provider_from_payload(payload, setting)
    defaults = _provider_defaults(config, provider)
    stored = setting.get_provider_config(provider)

    base_url = str(payload.get("base_url") or "").strip() or (
        (stored.get("base_url") or "").strip() or defaults["base_url"]
    )
    model = str(payload.get("model") or "").strip() or (
        (stored.get("model") or "").strip() or defaults["model"]
    )
    raw_timeout = payload.get("timeout_seconds")
    if raw_timeout is None or raw_timeout == "":
        timeout = stored.get("timeout_seconds") or defaults["timeout_seconds"]
    else:
        try:
            timeout = int(raw_timeout)
        except (TypeError, ValueError) as exc:
            raise AppError(
                "超时时间必须是整数秒数。", code="invalid_llm_timeout"
            ) from exc
    if not 5 <= int(timeout) <= 300:
        raise AppError("超时时间必须在 5~300 秒之间。", code="invalid_llm_timeout")
    if not model:
        raise AppError("模型名不能为空。", code="invalid_llm_model")
    valid, reason = validate_webhook_url(
        base_url,
        allowed_hosts=config.webhook_allowed_hosts,
        allow_private=config.llm_allow_private,
        resolve=False,
    )
    if not valid:
        raise AppError(
            reason.replace("Webhook", "大模型 URL"),
            code="invalid_llm_url",
        )
    api_key = str(payload.get("api_key") or "").strip()
    if api_key:
        setting.set_api_key(provider, api_key)
    setting.set_provider_config(
        provider,
        base_url=base_url,
        model=model,
        timeout_seconds=int(timeout),
    )
    setting.active_provider = provider
    if not _resolved_api_key(setting, provider)[0]:
        raise AppError("请填写 API Key。", code="invalid_llm_key")
    setting.save()
    return setting


def _endpoint(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    return f"{url}/chat/completions"


def _point_values(points) -> list[tuple[float, float]]:
    values: list[tuple[float, float]] = []
    for point in points or []:
        if not isinstance(point, list) or len(point) < 2:
            continue
        ts = finite_float(point[0])
        value = finite_float(point[1])
        if ts is not None and value is not None:
            values.append((ts, value))
    return values


def _series_metrics(points, summary: dict, step_seconds: int) -> dict:
    values = _point_values(points)
    raw_values = [value for _, value in values]
    peak = finite_float((summary or {}).get("peak"))
    avg = finite_float((summary or {}).get("avg"))
    if raw_values:
        peak = max(raw_values) if peak is None else max(peak, max(raw_values))
        avg = mean(raw_values) if avg is None else avg
    hourly = [None] * 24
    local_tz = _local_timezone()
    for ts, value in values:
        hour = datetime.fromtimestamp(ts, tz=local_tz).hour
        if hourly[hour] is None or value > hourly[hour]:
            hourly[hour] = round(value, 2)
    high_minutes = (
        sum(1 for value in raw_values if value > HIGH_THRESHOLD_PCT)
        * max(1, int(step_seconds))
        / 60.0
    )
    return {
        "peak": round(peak, 2) if peak is not None else None,
        "avg": round(avg, 2) if avg is not None else None,
        "high_minutes": round(high_minutes, 2),
        "hourly": hourly,
        "analysis_minutes": round(
            len(raw_values) * max(1, int(step_seconds)) / 60.0, 2
        ),
        "series_available": bool(raw_values),
    }


def _snapshot_day(snapshot: WatermarkSnapshot) -> dict:
    payload = snapshot.payload or {}
    range_payload = payload.get("range") or {}
    step_seconds = int(range_payload.get("step_seconds") or 300)
    all_series = (payload.get("series") or {}).get("all") or {}
    all_summary = (payload.get("summary") or {}).get("all") or {}
    cpu = _series_metrics(
        all_series.get("cpu") or [],
        all_summary.get("cpu") or {},
        step_seconds,
    )
    memory = _series_metrics(
        all_series.get("memory") or [],
        all_summary.get("memory") or {},
        step_seconds,
    )
    return {
        "date": snapshot.date.isoformat(),
        "weekday": WEEKDAY_NAMES[snapshot.date.weekday()],
        "analysis_minutes": max(
            cpu["analysis_minutes"], memory["analysis_minutes"]
        ),
        "cpu_peak": cpu["peak"],
        "cpu_avg": cpu["avg"],
        "cpu_minutes_over_95": cpu["high_minutes"],
        "cpu_high_hours": [
            hour
            for hour, value in enumerate(cpu["hourly"])
            if value is not None and value > HIGH_THRESHOLD_PCT
        ],
        "hourly_cpu_max": cpu["hourly"],
        "memory_peak": memory["peak"],
        "memory_avg": memory["avg"],
        "memory_minutes_over_95": memory["high_minutes"],
        "memory_high_hours": [
            hour
            for hour, value in enumerate(memory["hourly"])
            if value is not None and value > HIGH_THRESHOLD_PCT
        ],
        "hourly_memory_max": memory["hourly"],
        "day_cpu_high": bool(
            (cpu["peak"] or 0) > HIGH_THRESHOLD_PCT
            or (cpu["high_minutes"] or 0) > 0
        ),
        "day_memory_high": bool(
            (memory["peak"] or 0) > HIGH_THRESHOLD_PCT
            or (memory["high_minutes"] or 0) > 0
        ),
    }


def _ratio(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 4)


def build_analysis_dataset(
    cluster: Cluster,
    config: DashboardConfig | None = None,
) -> dict:
    """Use every available daily snapshot, compressed to hourly maxima.

    The raw snapshot payload can contain thousands of points. For the prompt we
    keep each day's peak/avg, high-watermark minutes, and 24 hourly maxima so
    the model can still detect time-of-day and day-of-week patterns.
    """
    config = config or load_config()
    snapshots = list(
        WatermarkSnapshot.objects.filter(cluster=cluster).order_by("date")
    )
    available_days = len(snapshots)
    truncated = available_days > MAX_ANALYSIS_DAYS
    if truncated:
        snapshots = snapshots[-MAX_ANALYSIS_DAYS:]
    days = [_snapshot_day(snapshot) for snapshot in snapshots]
    analysis_minutes = sum(day["analysis_minutes"] for day in days)
    cpu_high_minutes = sum(day["cpu_minutes_over_95"] for day in days)
    memory_high_minutes = sum(day["memory_minutes_over_95"] for day in days)

    hourly_cpu_ratios = []
    hourly_memory_ratios = []
    for hour in range(24):
        cpu_values = [
            day["hourly_cpu_max"][hour]
            for day in days
            if day["hourly_cpu_max"][hour] is not None
        ]
        memory_values = [
            day["hourly_memory_max"][hour]
            for day in days
            if day["hourly_memory_max"][hour] is not None
        ]
        hourly_cpu_ratios.append(
            _ratio(
                sum(
                    1
                    for value in cpu_values
                    if value > HIGH_THRESHOLD_PCT
                ),
                len(cpu_values),
            )
        )
        hourly_memory_ratios.append(
            _ratio(
                sum(
                    1
                    for value in memory_values
                    if value > HIGH_THRESHOLD_PCT
                ),
                len(memory_values),
            )
        )

    weekday_cpu_ratios = []
    weekday_memory_ratios = []
    weekday_counts = []
    for weekday in range(7):
        weekday_days = [
            day
            for day in days
            if datetime.fromisoformat(day["date"]).weekday() == weekday
        ]
        weekday_counts.append(len(weekday_days))
        weekday_cpu_ratios.append(
            _ratio(
                sum(1 for day in weekday_days if day["day_cpu_high"]),
                len(weekday_days),
            )
        )
        weekday_memory_ratios.append(
            _ratio(
                sum(1 for day in weekday_days if day["day_memory_high"]),
                len(weekday_days),
            )
        )

    return {
        "cluster": cluster.name,
        "threshold_pct": HIGH_THRESHOLD_PCT,
        "available_days": available_days,
        "analyzed_days": len(days),
        "truncated": truncated,
        "days": days,
        "computed": {
            "total_analysis_minutes": round(analysis_minutes, 2),
            "cpu_high_ratio_pct": round(
                _ratio(cpu_high_minutes, analysis_minutes) * 100.0, 2
            ),
            "memory_high_ratio_pct": round(
                _ratio(memory_high_minutes, analysis_minutes) * 100.0, 2
            ),
            "hourly_cpu_high_ratios": hourly_cpu_ratios,
            "hourly_memory_high_ratios": hourly_memory_ratios,
            "weekday_cpu_high_ratios": weekday_cpu_ratios,
            "weekday_memory_high_ratios": weekday_memory_ratios,
            "weekday_names": WEEKDAY_NAMES,
            "weekday_sample_counts": weekday_counts,
        },
    }


def _capacity_context(
    cluster: Cluster,
    config: DashboardConfig,
) -> dict:
    base = {
        "node_cpu_cores": config.capacity_node_cpu_cores,
        "node_memory_gib": config.capacity_node_memory_gib,
        "node_max_pods": config.capacity_node_max_pods,
        "az_count": config.capacity_az_count,
        "target_headroom_pct": config.capacity_target_headroom_pct,
        "allocatable_ratio": config.capacity_allocatable_ratio,
    }
    try:
        data = get_capacity_recommendation(cluster)
    except Exception as exc:  # noqa: BLE001 - analysis can still use snapshots
        base["current_capacity_error"] = str(exc)[:500]
        return base
    recommendation = data.get("recommendation") or {}
    observed = data.get("observed") or {}
    base.update(
        {
            "current_nodes": recommendation.get("current_nodes"),
            "algorithm_recommended_nodes": recommendation.get(
                "recommended_nodes"
            ),
            "algorithm_action": recommendation.get("action"),
            "algorithm_confidence": recommendation.get("confidence"),
            "observed_cpu_peak_pct": observed.get("cpu_peak_pct"),
            "observed_cpu_avg_pct": observed.get("cpu_avg_pct"),
            "observed_memory_peak_pct": observed.get("memory_peak_pct"),
            "observed_memory_avg_pct": observed.get("memory_avg_pct"),
        }
    )
    return base


def _build_prompt(
    dataset: dict,
    capacity_context: dict,
    config: DashboardConfig,
) -> list[dict]:
    system = (
        "你是 Kubernetes 集群容量规划专家。你只能依据用户提供的水位快照"
        "统计数据分析，不得编造不存在的日期、节点数或指标。"
        "输出使用简体中文，给出可执行、可核对的建议。"
    )
    instructions = f"""
请分析下面的 CI 集群调度水位数据。水位指标是 Pod requests / 节点 allocatable 的百分比，
数据来自数据库中的每日水位快照；hourly_*_max 是本地时间 0~23 点的每小时最大值数组，
None 表示该小时没有数据。阈值统一为 {HIGH_THRESHOLD_PCT:.0f}%。

必须按以下顺序判断，并优先采用命中的第一条：

1. 每日固定时段：如果某个小时或连续时间段，在大多数分析日（>=80% 的可用日）都出现
   CPU 或 Memory 水位 >95%，判定为每日固定时段高水位。请指出具体时段、命中比例和涉及日期，
   建议设置每日定时弹性扩缩容，并给出具体扩缩容数据（建议节点数、CPU/Memory 目标水位或
   目标 requests、生效时段）。
2. 每周固定日期：如果某个星期几在大多数该星期几样本（>=80%）中最高水位 >95%，
   判定为每周固定日期高水位。请指出星期几、命中比例，建议设置周几定时弹性扩缩容，
   并给出具体扩缩容数据。
3. 无规律：如果以上规律都不成立，则计算 CPU/Memory 超过 95% 的分钟数占总分析分钟数的比例
   （见 computed.cpu_high_ratio_pct / memory_high_ratio_pct）。任一资源比例 >10% 时建议扩容，
   并给出合理的扩容数据；否则建议保持当前容量并继续观察。

同时给出 CPU 和 Memory 两个维度的结论。若某个维度数据不足，请明确说明。
容量上下文中的 current_nodes / algorithm_recommended_nodes / algorithm_action 可作为基线，
但最终建议以水位规律为依据。node_cpu_cores / node_memory_gib / az_count 可用于换算节点数。

请输出纯文本报告，使用以下结构（不要输出 HTML）：
一、结论
二、规律证据（具体小时、星期、日期、比例）
三、具体扩缩容建议（节点数、目标水位/requests、生效时间）
四、风险与数据缺口

数据如下：
{json.dumps(dataset, ensure_ascii=False, separators=(",", ":"))}

容量上下文：
{json.dumps(capacity_context, ensure_ascii=False, separators=(",", ":"))}
"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": instructions},
    ]


def _call_llm(
    base_url: str,
    api_key: str,
    model: str,
    timeout_seconds: int,
    messages: list[dict],
    config: DashboardConfig,
) -> str:
    endpoint = _endpoint(base_url)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "ci-pod-dashboard/1.0",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": config.llm_max_tokens,
    }
    try:
        response = requests.post(
            endpoint,
            json=payload,
            headers=headers,
            timeout=timeout_seconds,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise AppError(
            "调用大模型失败，请检查 URL、网络和超时设置。",
            code="llm_request_failed",
            status=502,
            detail=str(exc),
        ) from exc
    if 300 <= response.status_code < 400:
        raise AppError(
            f"大模型返回重定向 HTTP {response.status_code}，已拒绝。",
            code="llm_request_failed",
            status=502,
        )
    if response.status_code != 200:
        raise AppError(
            f"大模型返回 HTTP {response.status_code}。",
            code="llm_request_failed",
            status=502,
            detail=(response.text or "")[:800] or None,
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise AppError(
            "大模型返回了非 JSON 响应。",
            code="llm_request_failed",
            status=502,
            detail=(response.text or "")[:500] or None,
        ) from exc
    choices = data.get("choices") or []
    content = None
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        content = message.get("content")
    if content is None:
        content = data.get("response") or data.get("output_text")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict)
        )
    content = str(content or "").strip()
    if not content:
        raise AppError(
            "大模型响应中没有可用的分析文本。",
            code="llm_empty_response",
            status=502,
            detail=str(data)[:500],
        )
    return content


def serialize_analysis(
    analysis: CapacityAnalysis,
    *,
    cached: bool = False,
) -> dict:
    created_at = analysis.created_at
    return {
        "id": analysis.id,
        "cluster_id": analysis.cluster_id,
        "status": analysis.status,
        "provider": analysis.provider,
        "provider_label": PROVIDER_LABELS.get(
            analysis.provider, analysis.provider
        ),
        "model": analysis.model,
        "snapshot_count": analysis.snapshot_count,
        "base_url": analysis.base_url,
        "result": analysis.result,
        "error": analysis.error,
        "created_at": created_at.isoformat(),
        "created_at_display": timezone.localtime(created_at).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        "cached": cached,
    }


def get_latest_capacity_analysis(
    cluster: Cluster,
) -> CapacityAnalysis | None:
    return (
        CapacityAnalysis.objects.filter(cluster=cluster)
        .order_by("-created_at")
        .first()
    )


def get_capacity_analysis_view(
    cluster: Cluster,
    config: DashboardConfig | None = None,
) -> dict | None:
    """Prefer today's Redis result, then fall back to the latest DB result."""
    config = config or load_config()
    setting = LLMSetting.get_solo()
    provider, provider_config = _active_provider_config(setting, config)
    key = _cache_key(
        cluster,
        provider,
        provider_config["base_url"],
        provider_config["model"],
    )
    cached = _read_cached_analysis(key)
    if cached is not None:
        return {**cached, "cached": True}
    latest = get_latest_capacity_analysis(cluster)
    if latest is None:
        return None
    return serialize_analysis(latest)


def run_capacity_llm_analysis(
    cluster: Cluster,
    *,
    provider: str = "",
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    timeout_seconds=None,
    config: DashboardConfig | None = None,
) -> dict:
    config = config or load_config()
    setting = update_llm_settings(
        {
            "provider": provider,
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "timeout_seconds": timeout_seconds,
        },
        config,
    )
    active_provider, provider_config = _active_provider_config(
        setting, config
    )
    active_model = provider_config["model"]
    active_base_url = provider_config["base_url"]
    active_timeout = provider_config["timeout_seconds"]
    active_key, _key_source = _resolved_api_key(setting, active_provider)
    cache_key = _cache_key(
        cluster,
        active_provider,
        active_base_url,
        active_model,
    )
    cached = _read_cached_analysis(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    dataset = build_analysis_dataset(cluster, config)
    if not dataset["days"]:
        error = "没有可用于分析的水位快照。请先让 Agent 生成每日水位快照。"
        CapacityAnalysis.objects.create(
            cluster=cluster,
            status=CapacityAnalysis.STATUS_ERROR,
            provider=active_provider,
            model=active_model,
            snapshot_count=0,
            base_url=active_base_url,
            error=error,
        )
        raise AppError(error, code="no_watermark_snapshots")

    capacity_context = _capacity_context(cluster, config)
    messages = _build_prompt(dataset, capacity_context, config)
    try:
        result = _call_llm(
            active_base_url,
            active_key,
            active_model,
            active_timeout,
            messages,
            config,
        )
    except Exception as exc:  # noqa: BLE001 - persist the error for the page
        error = exc.message if isinstance(exc, AppError) else str(exc)
        CapacityAnalysis.objects.create(
            cluster=cluster,
            status=CapacityAnalysis.STATUS_ERROR,
            provider=active_provider,
            model=active_model,
            snapshot_count=len(dataset["days"]),
            base_url=active_base_url,
            error=error[:4000],
        )
        raise
    analysis = CapacityAnalysis.objects.create(
        cluster=cluster,
        status=CapacityAnalysis.STATUS_SUCCESS,
        provider=active_provider,
        model=active_model,
        snapshot_count=len(dataset["days"]),
        base_url=active_base_url,
        result=result,
    )
    payload = serialize_analysis(analysis)
    _write_cached_analysis(cache_key, payload)
    return payload
