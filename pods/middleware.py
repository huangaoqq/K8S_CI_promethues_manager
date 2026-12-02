"""Application middleware for forced password rotation."""
from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from .models import UserProfile

_EXEMPT_PREFIXES = ("/static/", "/api/auth/")
_EXEMPT_PATHS = {
    "/healthz",
    "/favicon.ico",
    "/login/",
    "/logout/",
    "/password/change/",
}


class ForcePasswordChangeMiddleware:
    """Block normal pages/APIs until a flagged user changes the password."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        user = getattr(request, "user", None)
        if (
            user is not None
            and user.is_authenticated
            and request.path not in _EXEMPT_PATHS
            and not request.path.startswith(_EXEMPT_PREFIXES)
        ):
            profile = (
                UserProfile.objects.filter(user=user)
                .only("must_change_password")
                .first()
            )
            if profile and profile.must_change_password:
                if request.path.startswith("/api/"):
                    return JsonResponse(
                        {
                            "success": False,
                            "error": {
                                "code": "password_change_required",
                                "message": "请先修改初始密码。",
                            },
                        },
                        status=403,
                    )
                return redirect(reverse("password-change"))
        return self.get_response(request)
