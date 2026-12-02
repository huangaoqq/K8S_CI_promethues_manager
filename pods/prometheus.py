"""Small Prometheus HTTP API client with a short-lived Django cache."""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import requests
from django.core.cache import cache

from .config import DashboardConfig
from .exceptions import PrometheusAPIError, PrometheusConnectionError

logger = logging.getLogger(__name__)


class PrometheusClient:
    def __init__(self, config: DashboardConfig) -> None:
        self.base_url = config.prometheus_url.rstrip("/")
        self.timeout = config.prometheus_timeout_seconds
        self.verify_ssl = config.prometheus_verify_ssl
        self.auth = (
            (config.prometheus_username, config.prometheus_password)
            if config.prometheus_username
            else None
        )
        self.cache_ttl = config.cache_ttl_seconds

    def _cache_key(self, path: str, params: dict[str, str]) -> str:
        raw = json.dumps(
            {
                "url": self.base_url,
                "path": path,
                "params": params,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return f"prom:{digest}"

    def _request(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        key = self._cache_key(path, params)
        try:
            cached = cache.get(key)
        except Exception:
            logger.warning("Shared cache read failed; continuing without cache", exc_info=True)
            cached = None
        if cached is not None:
            return cached

        url = f"{self.base_url}{path}"
        logger.debug("Prometheus POST %s params=%s", url, params)
        try:
            response = requests.post(
                url,
                data=params,
                headers={"Accept": "application/json"},
                auth=self.auth,
                verify=self.verify_ssl,
                timeout=(min(10.0, self.timeout), self.timeout),
            )
        except requests.Timeout as exc:
            raise PrometheusConnectionError(
                "连接 Prometheus 超时，请检查 PROMETHEUS_URL、网络和 Prometheus 负载。",
                detail=str(exc),
            ) from exc
        except requests.RequestException as exc:
            raise PrometheusConnectionError(
                "无法连接 Prometheus，请检查 PROMETHEUS_URL 和集群网络。",
                detail=str(exc),
            ) from exc

        if response.status_code != 200:
            body = (response.text or "").strip()[:800]
            raise PrometheusAPIError(
                f"Prometheus 返回 HTTP {response.status_code}，查询失败。",
                detail=body or None,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise PrometheusAPIError(
                "Prometheus 返回了非 JSON 响应，请确认 PROMETHEUS_URL 指向 Prometheus API。",
                detail=(response.text or "")[:500] or None,
            ) from exc

        if not isinstance(payload, dict):
            raise PrometheusAPIError("Prometheus 响应格式异常。")

        if payload.get("status") != "success":
            error_type = payload.get("errorType") or "query_error"
            error_message = payload.get("error") or "未知错误"
            raise PrometheusAPIError(
                "Prometheus 查询失败，请检查指标名、标签过滤和 PromQL。",
                detail=f"{error_type}: {error_message}",
            )

        data = payload.get("data")
        if not isinstance(data, dict):
            raise PrometheusAPIError("Prometheus 响应缺少 data 字段。")

        try:
            cache.set(key, data, timeout=self.cache_ttl)
        except Exception:
            logger.warning("Shared cache write failed; response will not be cached", exc_info=True)
        return data

    def query(self, expression: str, at: float) -> list[dict[str, Any]]:
        data = self._request(
            "/api/v1/query",
            {"query": expression, "time": f"{at:.3f}"},
        )
        if data.get("resultType") != "vector":
            raise PrometheusAPIError(
                "Prometheus 即时查询返回了非 vector 结果。",
                detail=str(data.get("resultType")),
            )
        result = data.get("result")
        return result if isinstance(result, list) else []

    def query_range(
        self,
        expression: str,
        start: float,
        end: float,
        step: int,
    ) -> list[dict[str, Any]]:
        data = self._request(
            "/api/v1/query_range",
            {
                "query": expression,
                "start": f"{start:.3f}",
                "end": f"{end:.3f}",
                "step": str(max(1, int(step))),
            },
        )
        if data.get("resultType") != "matrix":
            raise PrometheusAPIError(
                "Prometheus 范围查询返回了非 matrix 结果。",
                detail=str(data.get("resultType")),
            )
        result = data.get("result")
        return result if isinstance(result, list) else []
