"""CRUD and validation for user-defined resource categories."""
from __future__ import annotations

import re
from typing import Any

from django.db import transaction

from .classification import serialize_category
from .exceptions import AppError
from .models import ResourceCategory

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def list_categories() -> list[dict]:
    return [serialize_category(item) for item in ResourceCategory.objects.order_by("priority", "id")]


def _optional_float(payload: dict, key: str, label: str) -> float | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{label}必须是数字。", code="invalid_category") from exc
    if not 0 <= number <= 1000:
        raise AppError(f"{label}必须在 0~1000 之间。", code="invalid_category")
    return round(number, 4)


def _priority(payload: dict, key: str, default: int) -> int:
    value = payload.get(key, default)
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise AppError("优先级必须是整数。", code="invalid_category") from exc
    if not 0 <= number <= 10000:
        raise AppError("优先级必须在 0~10000 之间。", code="invalid_category")
    return number


def _boolean(payload: dict, key: str, default: bool) -> bool:
    value = payload.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    if value in (0, 1):
        return bool(value)
    raise AppError("兜底分类标记必须是布尔值。", code="invalid_category")


def _name(payload: dict, key: str, default: str) -> str:
    value = payload.get(key, default)
    value = str(value or "").strip()
    if not value:
        raise AppError("分类名称不能为空。", code="invalid_category")
    if len(value) > 64:
        raise AppError("分类名称不能超过 64 个字符。", code="invalid_category")
    return value


def _choice(payload: dict, key: str, choices: set[str], default: str, label: str) -> str:
    value = str(payload.get(key, default) or default)
    if value not in choices:
        raise AppError(f"{label}不合法。", code="invalid_category")
    return value


def _color(payload: dict, key: str, default: str) -> str:
    value = str(payload.get(key, default) or default).strip()
    if re.fullmatch(r"#[0-9a-fA-F]{3}", value):
        value = "#" + "".join(char * 2 for char in value[1:])
    if not _HEX_COLOR_RE.fullmatch(value):
        raise AppError("颜色必须是 #RRGGBB 格式。", code="invalid_category")
    return value.lower()


def _validate_name_unique(name: str, instance_id: int | None = None) -> None:
    qs = ResourceCategory.objects.filter(name__iexact=name)
    if instance_id is not None:
        qs = qs.exclude(pk=instance_id)
    if qs.exists():
        raise AppError("分类名称已存在。", code="category_name_exists")


def _build_values(payload: dict, *, instance: ResourceCategory | None = None) -> dict[str, Any]:
    current = instance or ResourceCategory()
    name = _name(payload, "name", current.name)
    _validate_name_unique(name, instance.id if instance else None)
    operator = _choice(
        payload,
        "operator",
        {choice[0] for choice in ResourceCategory.OPERATOR_CHOICES},
        current.operator,
        "比较方式",
    )
    logic = _choice(
        payload,
        "logic",
        {choice[0] for choice in ResourceCategory.LOGIC_CHOICES},
        current.logic,
        "匹配逻辑",
    )
    cpu = _optional_float(payload, "cpu_threshold_pct", "CPU 阈值")
    memory = _optional_float(payload, "memory_threshold_pct", "Memory 阈值")
    if "cpu_threshold_pct" not in payload and instance is not None:
        cpu = instance.cpu_threshold_pct
    if "memory_threshold_pct" not in payload and instance is not None:
        memory = instance.memory_threshold_pct
    is_fallback = _boolean(payload, "is_fallback", current.is_fallback)
    if not is_fallback and cpu is None and memory is None:
        raise AppError(
            "普通分类至少需要配置一个 CPU 或 Memory 阈值；无条件匹配请使用兜底分类。",
            code="invalid_category",
        )
    return {
        "name": name,
        "cpu_threshold_pct": cpu,
        "memory_threshold_pct": memory,
        "operator": operator,
        "logic": logic,
        "priority": _priority(payload, "priority", current.priority),
        "color": _color(payload, "color", current.color),
        "is_fallback": is_fallback,
    }


@transaction.atomic
def create_category(payload: dict) -> dict:
    values = _build_values(payload)
    if values["is_fallback"] and ResourceCategory.objects.filter(is_fallback=True).exists():
        raise AppError(
            "已存在兜底分类，请先删除或修改原兜底分类。",
            code="fallback_exists",
        )
    category = ResourceCategory.objects.create(**values)
    return serialize_category(category)


@transaction.atomic
def update_category(category_id: int, payload: dict) -> dict:
    try:
        category = ResourceCategory.objects.select_for_update().get(pk=category_id)
    except ResourceCategory.DoesNotExist as exc:
        raise AppError("分类不存在。", code="category_not_found", status=404) from exc
    values = _build_values(payload, instance=category)
    if (
        values["is_fallback"]
        and ResourceCategory.objects.exclude(pk=category.pk)
        .filter(is_fallback=True)
        .exists()
    ):
        raise AppError(
            "已存在兜底分类，请先删除或修改原兜底分类。",
            code="fallback_exists",
        )
    for key, value in values.items():
        setattr(category, key, value)
    category.save()
    return serialize_category(category)


@transaction.atomic
def delete_category(category_id: int) -> dict:
    try:
        category = ResourceCategory.objects.select_for_update().get(pk=category_id)
    except ResourceCategory.DoesNotExist as exc:
        raise AppError("分类不存在。", code="category_not_found", status=404) from exc
    result = {"id": category.id, "key": category.key, "name": category.name}
    category.delete()
    return result
