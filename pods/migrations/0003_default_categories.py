from django.db import migrations


DEFAULT_CATEGORIES = [
    {
        "key": "A",
        "name": "资源紧张",
        "cpu_threshold_pct": 95.0,
        "memory_threshold_pct": 95.0,
        "operator": "gte",
        "logic": "any",
        "priority": 10,
        "color": "#f43f5e",
        "is_fallback": False,
    },
    {
        "key": "B",
        "name": "资源浪费",
        "cpu_threshold_pct": 60.0,
        "memory_threshold_pct": 60.0,
        "operator": "lt",
        "logic": "all",
        "priority": 20,
        "color": "#f59e0b",
        "is_fallback": False,
    },
    {
        "key": "C",
        "name": "普通",
        "cpu_threshold_pct": None,
        "memory_threshold_pct": None,
        "operator": "gte",
        "logic": "any",
        "priority": 999,
        "color": "#38bdf8",
        "is_fallback": True,
    },
]


def seed_categories(apps, schema_editor):
    ResourceCategory = apps.get_model("pods", "ResourceCategory")
    for item in DEFAULT_CATEGORIES:
        ResourceCategory.objects.get_or_create(key=item["key"], defaults=item)


def unseed_categories(apps, schema_editor):
    ResourceCategory = apps.get_model("pods", "ResourceCategory")
    ResourceCategory.objects.filter(key__in=[item["key"] for item in DEFAULT_CATEGORIES]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("pods", "0002_alertsetting_resourcecategory_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_categories, unseed_categories),
    ]
