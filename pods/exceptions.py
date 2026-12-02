"""Domain exceptions that are safe to translate into API responses."""
from __future__ import annotations


class AppError(Exception):
    """An expected error with a friendly, user-facing message."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "bad_request",
        status: int = 400,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.detail = detail


class ConfigError(AppError):
    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message, code="config_error", status=500, detail=detail)


class PrometheusConnectionError(AppError):
    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message, code="prometheus_unavailable", status=502, detail=detail)


class PrometheusAPIError(AppError):
    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message, code="prometheus_query_failed", status=502, detail=detail)


class UpstreamDataError(AppError):
    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message, code="metrics_unavailable", status=502, detail=detail)


class PodNotFoundError(AppError):
    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message, code="pod_not_found", status=404, detail=detail)
