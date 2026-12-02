"""Custom resource-category evaluation shared by web and agent code."""
from __future__ import annotations

from typing import Iterable

from .models import ResourceCategory

UNCATEGORIZED_KEY = "__uncategorized__"
UNCATEGORIZED_COLOR = "#64748b"


def load_categories() -> list[ResourceCategory]:
    return list(ResourceCategory.objects.order_by("priority", "id"))


def rule_text(category: ResourceCategory) -> str:
    if category.is_fallback:
        return "兜底分类：未命中其他规则时匹配"
    parts: list[str] = []
    symbol = "≥" if category.operator == ResourceCategory.OPERATOR_GTE else "<"
    if category.cpu_threshold_pct is not None:
        parts.append(f"CPU {symbol} {category.cpu_threshold_pct:g}%")
    if category.memory_threshold_pct is not None:
        parts.append(f"Memory {symbol} {category.memory_threshold_pct:g}%")
    if not parts:
        return "无有效阈值"
    joiner = " 且 " if category.logic == ResourceCategory.LOGIC_ALL else " 或 "
    return joiner.join(parts)


def _condition_matches(
    value: float | None,
    threshold: float | None,
    operator: str,
) -> bool | None:
    if threshold is None:
        return None
    if value is None:
        return False
    if operator == ResourceCategory.OPERATOR_GTE:
        return value >= threshold
    return value < threshold


def category_matches(
    category: ResourceCategory,
    cpu_pct: float | None,
    mem_pct: float | None,
) -> bool:
    if category.is_fallback:
        return False
    checks = [
        check
        for check in (
            _condition_matches(cpu_pct, category.cpu_threshold_pct, category.operator),
            _condition_matches(mem_pct, category.memory_threshold_pct, category.operator),
        )
        if check is not None
    ]
    if not checks:
        return False
    if category.logic == ResourceCategory.LOGIC_ALL:
        return all(checks)
    return any(checks)


def classify_pod(
    cpu_pct: float | None,
    mem_pct: float | None,
    categories: Iterable[ResourceCategory] | None = None,
) -> ResourceCategory | None:
    items = list(categories) if categories is not None else load_categories()
    non_fallback = [item for item in items if not item.is_fallback]
    for category in non_fallback:
        if category_matches(category, cpu_pct, mem_pct):
            return category
    for category in items:
        if category.is_fallback:
            return category
    return None


def category_key(category: ResourceCategory | None) -> str:
    return category.key if category is not None else UNCATEGORIZED_KEY


def serialize_category(category: ResourceCategory) -> dict:
    return {
        "id": category.id,
        "key": category.key,
        "name": category.name,
        "cpu_threshold_pct": category.cpu_threshold_pct,
        "memory_threshold_pct": category.memory_threshold_pct,
        "operator": category.operator,
        "operator_label": dict(ResourceCategory.OPERATOR_CHOICES).get(
            category.operator, category.operator
        ),
        "logic": category.logic,
        "logic_label": dict(ResourceCategory.LOGIC_CHOICES).get(
            category.logic, category.logic
        ),
        "priority": category.priority,
        "color": category.color,
        "is_fallback": category.is_fallback,
        "rule_text": rule_text(category),
    }


def uncategorized_payload() -> dict:
    return {
        "id": None,
        "key": UNCATEGORIZED_KEY,
        "name": "未分类",
        "cpu_threshold_pct": None,
        "memory_threshold_pct": None,
        "operator": None,
        "logic": None,
        "priority": None,
        "color": UNCATEGORIZED_COLOR,
        "is_fallback": False,
        "rule_text": "未命中任何分类规则",
    }
