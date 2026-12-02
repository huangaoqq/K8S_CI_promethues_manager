"""Formatting helpers for server-rendered Pod/category pages."""
from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

from django import template
from django.utils import timezone

register = template.Library()


@register.filter
def fmt_cpu(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    digits = 3 if abs(number) < 1 else 2
    return f"{number:,.{digits}f} core"


@register.filter
def fmt_bytes(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    index = 0
    while abs(number) >= 1024 and index < len(units) - 1:
        number /= 1024
        index += 1
    digits = 0 if index == 0 or number >= 100 else (1 if number >= 10 else 2)
    return f"{number:,.{digits}f} {units[index]}"


@register.filter
def fmt_pct(value) -> str:
    if value is None or value == "":
        return "N/A"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "N/A"
    return f"{number:.1f}%"


@register.filter
def fmt_epoch(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    try:
        dt = datetime.fromtimestamp(number, tz=dt_timezone.utc)
        return timezone.localtime(dt).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return "—"
