"""Session authentication and application-level authorization helpers."""
from __future__ import annotations

from functools import wraps
from typing import Callable

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from .models import Cluster, UserProfile

PERMISSIONS = {
    "can_view_dashboard": "查看 Pod 看板",
    "can_manage_categories": "创建/编辑资源分类",
    "can_view_watermark": "查看集群调度水位",
    "can_manage_alerts": "配置告警",
    "can_manage_retention": "修改数据保留时间",
}


def get_profile(user) -> UserProfile | None:
    if not user or not user.is_authenticated:
        return None
    return UserProfile.get_or_create_for_user(user)


def has_permission(user, permission: str) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if permission not in PERMISSIONS:
        return False
    profile = get_profile(user)
    return bool(profile and getattr(profile, permission, False))


def is_admin(user) -> bool:
    return bool(user and user.is_authenticated and user.is_superuser)


def accessible_clusters(user, *, include_disabled: bool = False):
    if not user or not user.is_authenticated:
        return Cluster.objects.none()
    qs = Cluster.objects.all()
    if not include_disabled:
        qs = qs.filter(enabled=True)
    if user.is_superuser:
        return qs
    profile = get_profile(user)
    if profile is None:
        return Cluster.objects.none()
    return qs.filter(pk__in=profile.allowed_clusters.values_list("pk", flat=True))


def get_accessible_cluster(user, cluster_id) -> Cluster:
    qs = accessible_clusters(user, include_disabled=user.is_superuser)
    if cluster_id in (None, ""):
        cluster = (
            qs.filter(is_default=True)
            .order_by("-enabled", "name", "id")
            .first()
        )
        if cluster is None:
            cluster = qs.filter(enabled=True).order_by("name", "id").first()
        if cluster is None:
            cluster = qs.order_by("name", "id").first()
    else:
        try:
            cluster = qs.get(pk=int(cluster_id))
        except (ValueError, TypeError, Cluster.DoesNotExist) as exc:
            raise PermissionDenied("无权访问该集群或集群不存在。") from exc
    if cluster is None:
        raise PermissionDenied("没有可访问的集群。")
    return cluster


def api_login_required(view: Callable):
    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse(
                {
                    "success": False,
                    "error": {"code": "unauthorized", "message": "请先登录。"},
                },
                status=401,
            )
        return view(request, *args, **kwargs)

    return wrapped


def api_permission_required(permission: str):
    def decorator(view: Callable):
        @wraps(view)
        @api_login_required
        def wrapped(request: HttpRequest, *args, **kwargs):
            if not has_permission(request.user, permission):
                return JsonResponse(
                    {
                        "success": False,
                        "error": {
                            "code": "forbidden",
                            "message": f"缺少权限：{PERMISSIONS.get(permission, permission)}",
                        },
                    },
                    status=403,
                )
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def page_permission_required(permission: str):
    def decorator(view: Callable):
        @wraps(view)
        @login_required
        def wrapped(request: HttpRequest, *args, **kwargs):
            if not has_permission(request.user, permission):
                raise PermissionDenied("缺少访问权限。")
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def admin_required(view: Callable):
    @wraps(view)
    @login_required
    def wrapped(request: HttpRequest, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied("仅超级管理员可访问。")
        return view(request, *args, **kwargs)

    return wrapped


def redirect_after_login(user, next_url: str | None = None):
    if not user.is_authenticated:
        return redirect(reverse("login"))
    profile = get_profile(user)
    if profile and profile.must_change_password:
        return redirect(reverse("password-change"))
    if next_url:
        return redirect(next_url)
    if user.is_superuser or has_permission(user, "can_view_dashboard"):
        return redirect(reverse("dashboard"))
    if has_permission(user, "can_view_watermark"):
        return redirect(reverse("cluster"))
    return redirect(reverse("password-change"))
