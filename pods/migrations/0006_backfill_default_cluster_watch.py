"""Seed the default cluster's watch filters from the legacy config.yaml."""
from __future__ import annotations

import os
from pathlib import Path

import yaml
from django.db import migrations


def _config_path() -> Path:
    configured = os.environ.get("CI_DASHBOARD_CONFIG", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "config.yaml"


def backfill_default_cluster_watch(apps, schema_editor):
    Cluster = apps.get_model("pods", "Cluster")
    cluster = Cluster.objects.filter(name="default").first()
    if cluster is None:
        return
    if cluster.namespaces or cluster.label_selector:
        return

    path = _config_path()
    if not path.exists():
        return
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return
    watch = raw.get("K8S_WATCH") or {}
    namespaces = [
        str(item).strip()
        for item in (watch.get("NAMESPACES") or [])
        if str(item).strip()
    ]
    selector = str(watch.get("LABEL_SELECTOR") or "").strip()
    pipeline_label = str(watch.get("PIPELINE_LABEL") or "").strip()
    changed = []
    if namespaces:
        cluster.namespaces = namespaces
        changed.append("namespaces")
    if selector:
        cluster.label_selector = selector
        changed.append("label_selector")
    if pipeline_label:
        cluster.pipeline_label = pipeline_label
        changed.append("pipeline_label")
    if changed:
        cluster.save(update_fields=changed)


class Migration(migrations.Migration):

    dependencies = [
        ("pods", "0005_multi_cluster_auth"),
    ]

    operations = [
        migrations.RunPython(
            backfill_default_cluster_watch,
            migrations.RunPython.noop,
        ),
    ]
