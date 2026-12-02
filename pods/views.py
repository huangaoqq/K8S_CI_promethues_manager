from __future__ import annotations

import json
import logging
import time
from urllib.parse import urlparse

from django.contrib.auth import (
    login as auth_login,
    logout as auth_logout,
    update_session_auth_hash,
)
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.db.models import ProtectedError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .agent_health import get_agent_status
from .authz import (
    PERMISSIONS,
    accessible_clusters,
    admin_required,
    api_login_required,
    api_permission_required,
    get_accessible_cluster,
    get_profile,
    has_permission,
    is_admin,
    page_permission_required,
    redirect_after_login,
)
from .capacity_llm import (
    get_capacity_analysis_view,
    get_llm_settings,
    run_capacity_llm_analysis,
)
from .category_service import (
    create_category,
    delete_category,
    list_categories,
    update_category,
)
from .cluster_runtime import cluster_kube_client
from .exceptions import AppError
from .models import Cluster, UserProfile
from .pipeline_report import get_pipeline_detail, get_pipeline_report
from .services import (
    get_category_detail,
    get_pod_detail,
    get_pod_summary,
    get_retention_settings,
    update_retention_days,
)
from .spec_export import build_pipeline_spec_workbook
from .spec_optimization import (
    get_pipeline_rule,
    get_pipeline_spec_report,
    update_pipeline_rule,
)
from .watermark import (
    get_alert_settings,
    get_cluster_watermark,
    get_watermark_sample_settings,
    update_alert_settings,
    update_watermark_sample_settings,
)

logger = logging.getLogger(__name__)


def _json(payload: dict, status: int = 200) -> JsonResponse:
    return JsonResponse(
        payload,
        status=status,
        json_dumps_params={"ensure_ascii": False},
    )


def _error_response(exc: AppError) -> JsonResponse:
    error = {"code": exc.code, "message": exc.message}
    if exc.detail:
        error["detail"] = exc.detail
    return _json({"success": False, "error": error}, status=exc.status)


def _permission_denied_response(exc: PermissionDenied) -> JsonResponse:
    return _json(
        {
            "success": False,
            "error": {
                "code": "forbidden",
                "message": str(exc) or "无权访问该集群。",
            },
        },
        status=403,
    )


def _forbidden(message: str) -> JsonResponse:
    return _json(
        {
            "success": False,
            "error": {"code": "forbidden", "message": message},
        },
        status=403,
    )


def _json_body(request: HttpRequest) -> dict:
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError("请求体必须是 JSON。", code="invalid_json") from exc
    if not isinstance(payload, dict):
        raise AppError("请求体必须是 JSON 对象。", code="invalid_json")
    return payload


def _unexpected(exc: Exception, label: str) -> JsonResponse:
    logger.exception("Unexpected %s error: %s", label, exc)
    return _error_response(
        AppError("服务内部错误，请查看后端日志。", code="internal_error", status=500)
    )


def _page_context(request: HttpRequest) -> dict:
    profile = get_profile(request.user)
    return {
        "profile": profile,
        "permissions": {
            key: bool(
                request.user.is_superuser
                or (profile is not None and getattr(profile, key, False))
            )
            for key in PERMISSIONS
        },
        "is_admin": is_admin(request.user),
        "username": request.user.get_username(),
    }


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
def login_page(request: HttpRequest):
    if request.user.is_authenticated:
        return redirect_after_login(request.user)
    error = ""
    username = ""
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if next_url and not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = ""
    if request.method == "POST":
        username = str(request.POST.get("username", "")).strip()
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            auth_login(request, form.get_user())
            return redirect_after_login(request.user, next_url or None)
        error = "用户名或密码不正确。"
    return render(
        request,
        "pods/login.html",
        {"error": error, "username": username, "next": next_url},
    )


@require_POST
def logout_page(request: HttpRequest):
    auth_logout(request)
    return redirect(reverse("login"))


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def password_change(request: HttpRequest):
    profile = get_profile(request.user)
    forced = bool(profile and profile.must_change_password)
    error = ""
    if request.method == "POST":
        form = PasswordChangeForm(request.user, data=request.POST)
        if form.is_valid():
            form.save()
            update_session_auth_hash(request, form.user)
            if profile:
                profile.must_change_password = False
                profile.save(update_fields=["must_change_password", "updated_at"])
            return redirect(reverse("dashboard"))
        first_error = next(iter(form.errors.values()), [])
        error = str(first_error[0]) if first_error else "密码修改失败。"
    return render(
        request,
        "pods/password_change.html",
        {
            "forced": forced,
            "error": error,
            "username": request.user.get_username(),
        },
    )


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@never_cache
@ensure_csrf_cookie
@require_GET
@page_permission_required("can_view_dashboard")
def dashboard_page(request: HttpRequest):
    return render(request, "pods/dashboard.html", _page_context(request))


@never_cache
@require_GET
@page_permission_required("can_view_dashboard")
def pod_detail_page(request: HttpRequest, pod_name: str):
    context = _page_context(request)
    context["pod_name"] = pod_name
    cluster_id = request.GET.get("cluster", "")
    if not cluster_id:
        try:
            cluster_id = str(get_accessible_cluster(request.user, None).id)
        except Exception:  # noqa: BLE001 - page can still show API error
            cluster_id = ""
    context["cluster_id"] = cluster_id
    return render(request, "pods/detail.html", context)


@never_cache
@require_GET
@page_permission_required("can_view_dashboard")
def category_page(request: HttpRequest, category_key: str):
    clusters = list(accessible_clusters(request.user))
    cluster_id = request.GET.get("cluster_id") or None
    if cluster_id:
        get_accessible_cluster(request.user, cluster_id)
    elif clusters:
        cluster_id = str(get_accessible_cluster(request.user, None).id)
    now = int(time.time())
    start = request.GET.get("start") or str(now - 3600)
    end = request.GET.get("end") or str(now)
    search = request.GET.get("search", "")
    context = _page_context(request)
    context.update(
        {
            "clusters": clusters,
            "start_raw": start,
            "end_raw": end,
            "cluster_id_raw": cluster_id or "",
            "search": search,
            "selected_cluster_name": next(
                (
                    cluster.name
                    for cluster in clusters
                    if str(cluster.id) == str(cluster_id)
                ),
                "",
            ),
        }
    )
    try:
        data = get_category_detail(
            category_key,
            start,
            end,
            clusters,
            cluster_id=int(cluster_id) if cluster_id else None,
            search=search,
        )
    except AppError as exc:
        context.update(
            {
                "error": exc.message,
                "data": None,
                "category_key": category_key,
            }
        )
        return render(request, "pods/category.html", context)
    try:
        duration = int(end) - int(start)
    except (TypeError, ValueError):
        duration = None
    context.update(
        {
            "data": data,
            "category_key": category_key,
            "error": "",
            "range_presets": [
                {
                    "label": label,
                    "start": now - hours * 3600,
                    "end": now,
                    "active": duration is not None
                    and abs(duration - hours * 3600) <= 120,
                }
                for label, hours in (("最近 1h", 1), ("最近 6h", 6), ("最近 24h", 24))
            ],
        }
    )
    return render(request, "pods/category.html", context)


@never_cache
@ensure_csrf_cookie
@require_GET
@page_permission_required("can_view_watermark")
def cluster_page(request: HttpRequest):
    context = _page_context(request)
    clusters = list(accessible_clusters(request.user))
    context["clusters"] = clusters
    selected = request.GET.get("cluster") or request.GET.get("cluster_id")
    cluster = None
    if selected:
        try:
            cluster = get_accessible_cluster(request.user, selected)
        except Exception:  # noqa: BLE001 - fall back to default cluster
            cluster = (
                get_accessible_cluster(request.user, None)
                if clusters
                else None
            )
    elif clusters:
        cluster = get_accessible_cluster(request.user, None)
    context["selected_cluster_id"] = cluster.id if cluster else None
    context["selected_cluster_name"] = cluster.name if cluster else ""
    return render(request, "pods/cluster.html", context)


def _range_presets(now: int, duration: int | None) -> list[dict]:
    return [
        {
            "label": label,
            "start": now - hours * 3600,
            "end": now,
            "active": duration is not None
            and abs(duration - hours * 3600) <= 120,
        }
        for label, hours in (
            ("最近 24h", 24),
            ("最近 7 天", 24 * 7),
            ("最近 30 天", 24 * 30),
        )
    ]


@never_cache
@ensure_csrf_cookie
@require_GET
@page_permission_required("can_view_dashboard")
def pipeline_report_page(request: HttpRequest):
    clusters = list(accessible_clusters(request.user))
    cluster_id_raw = request.GET.get("cluster_id") or None
    cluster_id = None
    if cluster_id_raw:
        cluster_id = get_accessible_cluster(request.user, cluster_id_raw).id
    elif clusters:
        cluster_id = get_accessible_cluster(request.user, None).id
    now = int(time.time())
    start = request.GET.get("start") or str(now - 7 * 24 * 3600)
    end = request.GET.get("end") or str(now)
    search = request.GET.get("search", "").strip()
    sort = request.GET.get("sort", "waste")
    context = _page_context(request)
    context.update(
        {
            "clusters": clusters,
            "start_raw": start,
            "end_raw": end,
            "cluster_id_raw": str(cluster_id) if cluster_id else "",
            "search": search,
            "sort": sort,
            "error": "",
            "data": None,
            "range_presets": _range_presets(
                now,
                _duration_seconds(start, end),
            ),
        }
    )
    context["selected_cluster_name"] = next(
        (cluster.name for cluster in clusters if cluster.id == cluster_id),
        "",
    )
    try:
        context["data"] = get_pipeline_report(
            start,
            end,
            clusters,
            cluster_id=cluster_id,
            search=search,
            sort=sort,
        )
    except AppError as exc:
        context["error"] = exc.message
    return render(request, "pods/pipelines.html", context)


@never_cache
@ensure_csrf_cookie
@require_GET
@page_permission_required("can_view_dashboard")
def pipeline_detail_page(request: HttpRequest):
    clusters = list(accessible_clusters(request.user))
    cluster_id_raw = request.GET.get("cluster_id") or None
    cluster_id = None
    if cluster_id_raw:
        cluster_id = get_accessible_cluster(request.user, cluster_id_raw).id
    elif clusters:
        cluster_id = get_accessible_cluster(request.user, None).id
    now = int(time.time())
    start = request.GET.get("start") or str(now - 7 * 24 * 3600)
    end = request.GET.get("end") or str(now)
    pipeline = request.GET.get("pipeline", "")
    context = _page_context(request)
    context.update(
        {
            "clusters": clusters,
            "start_raw": start,
            "end_raw": end,
            "cluster_id_raw": str(cluster_id) if cluster_id else "",
            "pipeline_raw": pipeline,
            "error": "",
            "data": None,
            "range_presets": _range_presets(
                now,
                _duration_seconds(start, end),
            ),
        }
    )
    try:
        context["data"] = get_pipeline_detail(
            pipeline,
            start,
            end,
            clusters,
            cluster_id=cluster_id,
        )
    except AppError as exc:
        context["error"] = exc.message
    return render(request, "pods/pipeline_detail.html", context)


@never_cache
@ensure_csrf_cookie
@require_GET
@page_permission_required("can_view_dashboard")
def pipeline_specs_page(request: HttpRequest):
    clusters = list(accessible_clusters(request.user))
    cluster_id_raw = request.GET.get("cluster_id") or None
    cluster_id = None
    if cluster_id_raw:
        cluster_id = get_accessible_cluster(request.user, cluster_id_raw).id
    elif clusters:
        cluster_id = get_accessible_cluster(request.user, None).id
    now = int(time.time())
    start = request.GET.get("start") or str(now - 7 * 24 * 3600)
    end = request.GET.get("end") or str(now)
    search = request.GET.get("search", "").strip()
    rule = get_pipeline_rule(request.user)
    context = _page_context(request)
    context.update(
        {
            "clusters": clusters,
            "start_raw": start,
            "end_raw": end,
            "cluster_id_raw": str(cluster_id) if cluster_id else "",
            "search": search,
            "error": "",
            "data": None,
            "rule": rule,
            "range_presets": _range_presets(
                now,
                _duration_seconds(start, end),
            ),
        }
    )
    context["selected_cluster_name"] = next(
        (cluster.name for cluster in clusters if cluster.id == cluster_id),
        "",
    )
    try:
        context["data"] = get_pipeline_spec_report(
            start,
            end,
            clusters,
            cluster_id=cluster_id,
            search=search,
            rule=rule,
        )
    except AppError as exc:
        context["error"] = exc.message
    return render(request, "pods/pipeline_specs.html", context)


@never_cache
@require_GET
@page_permission_required("can_view_dashboard")
def pipeline_specs_export(request: HttpRequest):
    clusters = list(accessible_clusters(request.user))
    cluster_id_raw = request.GET.get("cluster_id") or None
    cluster_id = None
    if cluster_id_raw:
        cluster_id = get_accessible_cluster(request.user, cluster_id_raw).id
    elif clusters:
        cluster_id = get_accessible_cluster(request.user, None).id
    now = int(time.time())
    start = request.GET.get("start") or str(now - 7 * 24 * 3600)
    end = request.GET.get("end") or str(now)
    search = request.GET.get("search", "").strip()
    rule = get_pipeline_rule(request.user)
    try:
        report = get_pipeline_spec_report(
            start,
            end,
            clusters,
            cluster_id=cluster_id,
            search=search,
            rule=rule,
        )
        content = build_pipeline_spec_workbook(report)
    except AppError as exc:
        logger.warning(
            "pipeline_specs_export failed: code=%s message=%s",
            exc.code,
            exc.message,
        )
        return HttpResponse(
            exc.message,
            status=exc.status,
            content_type="text/plain; charset=utf-8",
        )
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected pipeline_specs_export error: %s", exc)
        return HttpResponse(
            "导出失败，请查看后端日志。",
            status=500,
            content_type="text/plain; charset=utf-8",
        )
    response = HttpResponse(
        content,
        content_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )
    filename = timezone.localtime().strftime("pipeline-specs-%Y%m%d-%H%M%S.xlsx")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _duration_seconds(start_raw, end_raw) -> int | None:
    try:
        duration = int(float(end_raw) - float(start_raw))
    except (TypeError, ValueError):
        return None
    return duration if duration > 0 else None


@never_cache
@ensure_csrf_cookie
@require_GET
@page_permission_required("can_view_watermark")
def capacity_page(request: HttpRequest):
    clusters = list(accessible_clusters(request.user))
    context = _page_context(request)
    context.update(
        {
            "clusters": clusters,
            "selected_cluster_id": None,
            "selected_cluster_name": "",
            "llm_analysis": None,
            "error": "",
        }
    )
    if not clusters:
        context["error"] = "没有可访问的集群。"
        return render(request, "pods/capacity.html", context)
    selected = request.GET.get("cluster") or request.GET.get("cluster_id")
    try:
        cluster = get_accessible_cluster(request.user, selected)
    except Exception:  # noqa: BLE001 - fall back to default cluster
        cluster = get_accessible_cluster(request.user, None)
    context["selected_cluster_id"] = cluster.id
    context["selected_cluster_name"] = cluster.name
    try:
        context["llm_analysis"] = get_capacity_analysis_view(cluster)
    except Exception as exc:  # noqa: BLE001 - defensive page boundary
        logger.exception("Unexpected capacity analysis page error: %s", exc)
        context["error"] = "容量分析读取失败，请查看后端日志。"
    return render(request, "pods/capacity.html", context)


@never_cache
@require_GET
@api_permission_required("can_manage_alerts")
def capacity_llm_settings(request: HttpRequest):
    try:
        return _json(
            {
                "success": True,
                "data": get_llm_settings(include_secret=True),
            }
        )
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "capacity_llm_settings failed: code=%s message=%s",
            exc.code,
            exc.message,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected capacity_llm_settings error: %s", exc)
        return _unexpected(exc, "capacity_llm_settings")


@never_cache
@require_POST
@api_permission_required("can_manage_alerts")
def capacity_llm_analysis(request: HttpRequest):
    try:
        clusters = list(accessible_clusters(request.user))
        if not clusters:
            raise AppError(
                "没有可访问的集群。", code="no_cluster", status=404
            )
        cluster_id_raw = request.GET.get("cluster_id") or None
        cluster = (
            get_accessible_cluster(request.user, cluster_id_raw)
            if cluster_id_raw
            else get_accessible_cluster(request.user, None)
        )
        payload = _json_body(request)
        data = run_capacity_llm_analysis(
            cluster,
            provider=str(payload.get("provider") or ""),
            base_url=str(payload.get("base_url") or ""),
            api_key=str(payload.get("api_key") or ""),
            model=str(payload.get("model") or ""),
            timeout_seconds=payload.get("timeout_seconds"),
        )
        data["cluster_id"] = cluster.id
        data["cluster_name"] = cluster.name
        return _json(
            {
                "success": True,
                "data": data,
                "message": "容量分析已完成。",
            }
        )
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "capacity_llm_analysis failed: code=%s message=%s",
            exc.code,
            exc.message,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected capacity_llm_analysis error: %s", exc)
        return _unexpected(exc, "capacity_llm_analysis")


@require_GET
def healthz(request: HttpRequest):
    try:
        agent = get_agent_status()
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("healthz failed: %s", exc)
        return _json({"status": "error", "agent": None}, status=503)
    return _json({"status": "ok", "agent_online": bool(agent.get("online"))})


# ---------------------------------------------------------------------------
# Pod APIs
# ---------------------------------------------------------------------------
@never_cache
@require_GET
@api_permission_required("can_view_dashboard")
def pod_summary(request: HttpRequest):
    try:
        clusters = list(accessible_clusters(request.user))
        cluster_id = request.GET.get("cluster_id") or None
        if cluster_id:
            get_accessible_cluster(request.user, cluster_id)
        elif clusters:
            cluster_id = str(get_accessible_cluster(request.user, None).id)
        data = get_pod_summary(
            request.GET.get("start"),
            request.GET.get("end"),
            clusters=clusters,
            cluster_id=int(cluster_id) if cluster_id else None,
        )
        return _json({"success": True, "data": data})
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "pod_summary failed: code=%s message=%s detail=%s",
            exc.code,
            exc.message,
            exc.detail,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected pod_summary error: %s", exc)
        return _error_response(
            AppError("服务内部错误，请查看后端日志。", code="internal_error", status=500)
        )


@never_cache
@require_GET
@api_permission_required("can_view_dashboard")
def pod_detail(request: HttpRequest):
    try:
        clusters = list(accessible_clusters(request.user))
        cluster_id = request.GET.get("cluster_id") or None
        if cluster_id:
            get_accessible_cluster(request.user, cluster_id)
        elif clusters:
            cluster_id = str(get_accessible_cluster(request.user, None).id)
        data = get_pod_detail(
            request.GET.get("pod_name"),
            request.GET.get("start"),
            request.GET.get("end"),
            request.GET.get("namespace"),
            request.GET.get("uid"),
            clusters=clusters,
            cluster_id=int(cluster_id) if cluster_id else None,
        )
        return _json({"success": True, "data": data})
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "pod_detail failed: code=%s message=%s detail=%s",
            exc.code,
            exc.message,
            exc.detail,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected pod_detail error: %s", exc)
        return _error_response(
            AppError("服务内部错误，请查看后端日志。", code="internal_error", status=500)
        )


@never_cache
@require_http_methods(["GET", "POST"])
@api_permission_required("can_view_dashboard")
def pipeline_optimization_rule(request: HttpRequest):
    try:
        if request.method == "GET":
            return _json(
                {"success": True, "data": get_pipeline_rule(request.user)}
            )
        payload = _json_body(request)
        data = update_pipeline_rule(payload, request.user)
        return _json(
            {
                "success": True,
                "data": data,
                "message": "流水线规格优化规则已保存。",
            }
        )
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "pipeline_optimization_rule failed: code=%s message=%s",
            exc.code,
            exc.message,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected pipeline_optimization_rule error: %s", exc)
        return _unexpected(exc, "pipeline_optimization_rule")


@never_cache
@require_http_methods(["GET", "POST"])
@api_login_required
def pod_settings(request: HttpRequest):
    try:
        if request.method == "GET":
            if not has_permission(request.user, "can_view_dashboard"):
                return _forbidden("缺少权限：查看 Pod 看板")
            return _json({"success": True, "data": get_retention_settings()})

        if not has_permission(request.user, "can_manage_retention"):
            return _forbidden("缺少权限：修改数据保留时间")
        payload = _json_body(request)
        data = update_retention_days(payload.get("retention_days"))
        return _json(
            {
                "success": True,
                "data": data,
                "message": "保留时间已更新，后台清理任务会在下个周期按新设置执行。",
            }
        )
    except AppError as exc:
        logger.warning(
            "pod_settings failed: code=%s message=%s",
            exc.code,
            exc.message,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected pod_settings error: %s", exc)
        return _error_response(
            AppError("服务内部错误，请查看后端日志。", code="internal_error", status=500)
        )


@never_cache
@require_http_methods(["GET", "POST"])
@api_login_required
def categories(request: HttpRequest):
    try:
        if request.method == "GET":
            if not has_permission(request.user, "can_view_dashboard"):
                return _forbidden("缺少权限：查看 Pod 看板")
            return _json({"success": True, "data": {"categories": list_categories()}})
        if not has_permission(request.user, "can_manage_categories"):
            return _forbidden("缺少权限：创建/编辑资源分类")
        category = create_category(_json_body(request))
        return _json(
            {
                "success": True,
                "data": {"category": category, "categories": list_categories()},
                "message": "分类已创建，看板将按新规则重新分类。",
            }
        )
    except AppError as exc:
        logger.warning("categories failed: code=%s message=%s", exc.code, exc.message)
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        return _unexpected(exc, "categories")


@never_cache
@require_http_methods(["PUT", "DELETE"])
@api_login_required
def category_detail(request: HttpRequest, category_id: int):
    try:
        if not has_permission(request.user, "can_manage_categories"):
            return _forbidden("缺少权限：创建/编辑资源分类")
        if request.method == "DELETE":
            deleted = delete_category(category_id)
            return _json(
                {
                    "success": True,
                    "data": {"deleted": deleted, "categories": list_categories()},
                    "message": "分类已删除，已有 Pod 记录会在看板读取时重新分类。",
                }
            )
        category = update_category(category_id, _json_body(request))
        return _json(
            {
                "success": True,
                "data": {"category": category, "categories": list_categories()},
                "message": "分类已更新，看板将按新规则重新分类。",
            }
        )
    except AppError as exc:
        logger.warning(
            "category_detail failed: code=%s message=%s", exc.code, exc.message
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        return _unexpected(exc, "category_detail")


# ---------------------------------------------------------------------------
# Cluster watermark
# ---------------------------------------------------------------------------
@never_cache
@require_GET
@api_permission_required("can_view_watermark")
def cluster_watermark(request: HttpRequest):
    try:
        cluster = get_accessible_cluster(request.user, request.GET.get("cluster_id"))
        data = get_cluster_watermark(
            cluster,
            start_date_raw=request.GET.get("start_date"),
            end_date_raw=request.GET.get("end_date"),
            date_raw=request.GET.get("date"),
        )
        return _json({"success": True, "data": data})
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "cluster_watermark failed: code=%s message=%s detail=%s",
            exc.code,
            exc.message,
            exc.detail,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        return _unexpected(exc, "cluster_watermark")


@never_cache
@require_http_methods(["GET", "POST"])
@api_login_required
def alert_settings(request: HttpRequest):
    try:
        if request.method == "GET":
            if not has_permission(request.user, "can_view_watermark"):
                return _forbidden("缺少权限：查看集群调度水位")
            cluster = get_accessible_cluster(
                request.user, request.GET.get("cluster_id")
            )
            return _json({"success": True, "data": get_alert_settings(cluster)})

        if not has_permission(request.user, "can_manage_alerts"):
            return _forbidden("缺少权限：配置告警")
        cluster = get_accessible_cluster(
            request.user,
            request.GET.get("cluster_id"),
        )
        payload = _json_body(request)
        data = update_alert_settings(payload, cluster)
        return _json(
            {
                "success": True,
                "data": data,
                "message": "告警设置已保存。Agent 下一轮检查会使用新配置。",
            }
        )
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning("alert_settings failed: code=%s message=%s", exc.code, exc.message)
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        return _unexpected(exc, "alert_settings")


@never_cache
@require_http_methods(["GET", "POST"])
@api_login_required
def watermark_sample_settings(request: HttpRequest):
    try:
        if request.method == "GET":
            if not has_permission(request.user, "can_view_watermark"):
                return _forbidden("缺少权限：查看集群调度水位")
            cluster = get_accessible_cluster(
                request.user, request.GET.get("cluster_id")
            )
            return _json(
                {"success": True, "data": get_watermark_sample_settings(cluster)}
            )

        if not has_permission(request.user, "can_manage_alerts"):
            return _forbidden("缺少权限：配置水位采样")
        cluster = get_accessible_cluster(
            request.user, request.GET.get("cluster_id")
        )
        data = update_watermark_sample_settings(_json_body(request), cluster)
        return _json(
            {
                "success": True,
                "data": data,
                "message": "水位采样周期已保存，Agent 下一轮检查生效。",
            }
        )
    except PermissionDenied as exc:
        return _permission_denied_response(exc)
    except AppError as exc:
        logger.warning(
            "watermark_sample_settings failed: code=%s message=%s",
            exc.code,
            exc.message,
        )
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception(
            "Unexpected watermark_sample_settings error: %s", exc
        )
        return _unexpected(exc, "watermark_sample_settings")


# ---------------------------------------------------------------------------
# Cluster administration
# ---------------------------------------------------------------------------
def _as_bool(raw, default=False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _cluster_form_values(request: HttpRequest) -> dict:
    namespaces_raw = request.POST.get("namespaces", "")
    namespaces = [
        item.strip()
        for item in namespaces_raw.replace(",", "\n").splitlines()
        if item.strip()
    ]
    return {
        "name": request.POST.get("name", "").strip(),
        "auth_mode": request.POST.get("auth_mode", Cluster.AUTH_TOKEN),
        "api_server": request.POST.get("api_server", "").strip(),
        "verify_ssl": _as_bool(request.POST.get("verify_ssl"), True),
        "prometheus_url": request.POST.get("prometheus_url", "").strip(),
        "prometheus_cluster_label": request.POST.get(
            "prometheus_cluster_label", ""
        ).strip(),
        "prometheus_cluster_value": request.POST.get(
            "prometheus_cluster_value", ""
        ).strip(),
        "prometheus_username": request.POST.get(
            "prometheus_username", ""
        ).strip(),
        "prometheus_password": request.POST.get(
            "prometheus_password", ""
        ).strip(),
        "namespaces": namespaces,
        "enabled": _as_bool(request.POST.get("enabled"), True),
        "is_default": _as_bool(request.POST.get("is_default"), False),
        "token": request.POST.get("bearer_token", "").strip(),
    }


def _apply_cluster_values(cluster: Cluster, values: dict) -> None:
    if not values["name"]:
        raise AppError("集群名称不能为空。", code="invalid_cluster")
    if values["auth_mode"] not in {choice[0] for choice in Cluster.AUTH_CHOICES}:
        raise AppError("认证方式不合法。", code="invalid_cluster")
    if values["auth_mode"] == Cluster.AUTH_TOKEN:
        if not values["api_server"]:
            raise AppError("Bearer Token 模式必须填写 API Server 地址。", code="invalid_cluster")
        parsed = urlparse(values["api_server"])
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise AppError("API Server 必须是 http(s) URL。", code="invalid_cluster")
        if values["token"] == "" and not cluster.has_token:
            raise AppError("新建 Token 模式集群必须填写 Bearer Token。", code="invalid_cluster")
    if values["prometheus_url"]:
        parsed = urlparse(values["prometheus_url"])
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise AppError("Prometheus URL 必须是 http(s) URL。", code="invalid_cluster")
    if bool(values["prometheus_cluster_label"]) != bool(
        values["prometheus_cluster_value"]
    ):
        raise AppError(
            "集群标签名和标签值必须同时填写，或同时留空。",
            code="invalid_cluster",
        )
    if values["prometheus_password"] and not values["prometheus_username"]:
        raise AppError(
            "填写 Prometheus 密码时必须填写 Prometheus 用户名。",
            code="invalid_cluster",
        )

    cluster.name = values["name"]
    cluster.auth_mode = values["auth_mode"]
    cluster.api_server = values["api_server"] if values["auth_mode"] == Cluster.AUTH_TOKEN else ""
    cluster.verify_ssl = values["verify_ssl"]
    cluster.prometheus_url = values["prometheus_url"]
    cluster.prometheus_cluster_label = values["prometheus_cluster_label"]
    cluster.prometheus_cluster_value = values["prometheus_cluster_value"]
    cluster.prometheus_username = values["prometheus_username"]
    if values["prometheus_password"]:
        cluster.set_prometheus_password(values["prometheus_password"])
    cluster.namespaces = values["namespaces"]
    cluster.enabled = values["enabled"]
    cluster.is_default = bool(values.get("is_default"))
    if values["token"]:
        cluster.set_token(values["token"])


def _render_clusters(
    request: HttpRequest,
    *,
    notice: str = "",
    error: str = "",
    edit_id: int | None = None,
):
    clusters = list(Cluster.objects.all())
    editing = next((c for c in clusters if c.id == edit_id), None)
    return render(
        request,
        "pods/clusters.html",
        {
            "clusters": clusters,
            "editing": editing,
            "notice": notice,
            "error": error,
            "auth_choices": Cluster.AUTH_CHOICES,
            "username": request.user.get_username(),
        },
    )


@never_cache
@admin_required
@require_http_methods(["GET", "POST"])
def cluster_admin_page(request: HttpRequest):
    if request.method == "GET":
        edit_raw = request.GET.get("edit")
        return _render_clusters(
            request,
            edit_id=int(edit_raw) if str(edit_raw or "").isdigit() else None,
        )

    action = request.POST.get("action", "")
    edit_id = request.POST.get("cluster_id")
    try:
        if action == "create":
            values = _cluster_form_values(request)
            cluster = Cluster()
            _apply_cluster_values(cluster, values)
            if Cluster.objects.filter(name=cluster.name).exists():
                raise AppError("集群名称已存在。", code="invalid_cluster")
            cluster.save()
            if cluster.is_default:
                Cluster.objects.exclude(pk=cluster.pk).update(
                    is_default=False
                )
            Cluster.ensure_default()
            return _render_clusters(request, notice=f"集群「{cluster.name}」已创建。")
        if action in {"update", "toggle", "test", "delete"}:
            cluster = Cluster.objects.get(pk=int(edit_id))
        else:
            raise AppError("未知操作。", code="invalid_action")

        if action == "update":
            values = _cluster_form_values(request)
            _apply_cluster_values(cluster, values)
            if Cluster.objects.filter(name=cluster.name).exclude(pk=cluster.pk).exists():
                raise AppError("集群名称已存在。", code="invalid_cluster")
            cluster.save()
            if cluster.is_default:
                Cluster.objects.exclude(pk=cluster.pk).update(
                    is_default=False
                )
            Cluster.ensure_default()
            return _render_clusters(request, notice=f"集群「{cluster.name}」已更新。")
        if action == "toggle":
            cluster.enabled = not cluster.enabled
            cluster.save(update_fields=["enabled", "updated_at"])
            Cluster.ensure_default()
            return _render_clusters(
                request,
                notice=f"集群「{cluster.name}」已{'启用' if cluster.enabled else '停用'}。",
            )
        if action == "delete":
            if cluster.pods.exists():
                raise AppError(
                    "该集群已有 Pod 历史记录，不能直接删除；请先停用。",
                    code="cluster_in_use",
                )
            name = cluster.name
            cluster.delete()
            Cluster.ensure_default()
            return _render_clusters(request, notice=f"集群「{name}」已删除。")
        if action == "test":
            client = cluster_kube_client(cluster)
            client.list_namespace(limit=1, _request_timeout=10)
            return _render_clusters(
                request,
                notice=f"集群「{cluster.name}」连接测试成功。",
            )
    except AppError as exc:
        return _render_clusters(
            request,
            error=exc.message,
            edit_id=int(edit_id) if str(edit_id or "").isdigit() else None,
        )
    except Cluster.DoesNotExist:
        return _render_clusters(request, error="集群不存在。")
    except ProtectedError:
        return _render_clusters(
            request,
            error="该集群仍被其他数据引用，无法删除。",
        )
    except Exception as exc:  # noqa: BLE001 - surface connection errors to admin
        logger.exception("Cluster admin action failed: %s", exc)
        return _render_clusters(
            request,
            error=f"操作失败：{exc}",
            edit_id=int(edit_id) if str(edit_id or "").isdigit() else None,
        )
    return _render_clusters(request, error="未知操作。")


@never_cache
@admin_required
@require_http_methods(["GET", "POST"])
def user_admin_page(request: HttpRequest):
    if request.method == "GET":
        edit_raw = request.GET.get("edit")
        return _render_users(
            request,
            edit_id=int(edit_raw) if str(edit_raw or "").isdigit() else None,
        )

    action = request.POST.get("action", "")
    user_id = request.POST.get("user_id")
    try:
        if action == "create":
            username = request.POST.get("username", "").strip()
            password = request.POST.get("password", "")
            if not username:
                raise AppError("用户名不能为空。", code="invalid_user")
            if len(password) < 6:
                raise AppError("初始密码至少 6 位。", code="invalid_user")
            if User.objects.filter(username=username).exists():
                raise AppError("用户名已存在。", code="invalid_user")
            user = User.objects.create_user(
                username=username,
                password=password,
                is_superuser=_as_bool(request.POST.get("is_superuser")),
            )
            user.is_staff = user.is_superuser
            user.save(update_fields=["is_staff"])
            profile = UserProfile.get_or_create_for_user(user)
            _apply_user_profile(request, profile)
            profile.must_change_password = True
            profile.save()
            return _render_users(
                request,
                notice=f"用户「{username}」已创建，首次登录需修改密码。",
            )

        user = User.objects.get(pk=int(user_id))
        profile = UserProfile.get_or_create_for_user(user)

        if action == "update":
            new_password = request.POST.get("password", "")
            if new_password and len(new_password) < 6:
                raise AppError("重置密码至少 6 位。", code="invalid_user")
            if user.pk == request.user.pk and not _as_bool(
                request.POST.get("is_superuser")
            ):
                raise AppError("不能取消当前登录账号的超级管理员权限。", code="invalid_user")
            user.is_superuser = _as_bool(request.POST.get("is_superuser"))
            user.is_staff = user.is_superuser
            user.save(update_fields=["is_superuser", "is_staff"])
            _apply_user_profile(request, profile)
            if new_password:
                user.set_password(new_password)
                user.save(update_fields=["password"])
                profile.must_change_password = True
            profile.save()
            return _render_users(
                request,
                notice=f"用户「{user.username}」已更新。",
            )
        if action == "delete":
            if user.pk == request.user.pk:
                raise AppError("不能删除当前登录账号。", code="invalid_user")
            username = user.username
            user.delete()
            return _render_users(request, notice=f"用户「{username}」已删除。")
        raise AppError("未知操作。", code="invalid_action")
    except AppError as exc:
        return _render_users(
            request,
            error=exc.message,
            edit_id=int(user_id) if str(user_id or "").isdigit() else None,
        )
    except User.DoesNotExist:
        return _render_users(request, error="用户不存在。")
    except IntegrityError as exc:
        logger.warning("User admin integrity error: %s", exc)
        return _render_users(request, error="用户名冲突或数据不合法。")
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("User admin action failed: %s", exc)
        return _render_users(
            request,
            error="操作失败，请查看后端日志。",
            edit_id=int(user_id) if str(user_id or "").isdigit() else None,
        )


def _apply_user_profile(request: HttpRequest, profile: UserProfile) -> None:
    for permission in PERMISSIONS:
        setattr(
            profile,
            permission,
            _as_bool(request.POST.get(permission)),
        )
    cluster_ids = [
        int(value)
        for value in request.POST.getlist("allowed_clusters")
        if str(value).isdigit()
    ]
    profile.save()
    profile.allowed_clusters.set(
        Cluster.objects.filter(pk__in=cluster_ids)
    )


def _render_users(
    request: HttpRequest,
    *,
    notice: str = "",
    error: str = "",
    edit_id: int | None = None,
):
    users = list(
        User.objects.select_related("profile")
        .prefetch_related("profile__allowed_clusters")
        .order_by("username")
    )
    for item in users:
        UserProfile.get_or_create_for_user(item)
    editing = next((u for u in users if u.id == edit_id), None)
    return render(
        request,
        "pods/users.html",
        {
            "users": users,
            "editing": editing,
            "editing_profile": get_profile(editing) if editing else None,
            "clusters": list(Cluster.objects.all()),
            "permission_labels": PERMISSIONS,
            "notice": notice,
            "error": error,
            "username": request.user.get_username(),
        },
    )

