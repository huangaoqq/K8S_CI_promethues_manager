from decimal import Decimal, InvalidOperation

import django.db.models.deletion
from django.db import migrations, models
from kubernetes.utils.quantity import parse_quantity


def _quantity(value):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(parse_quantity(str(value))))
    except (InvalidOperation, ValueError, TypeError):
        return None


def backfill_requests_and_build_id(apps, schema_editor):
    PodRecord = apps.get_model("pods", "PodRecord")
    changed = []
    for record in PodRecord.objects.all().iterator():
        labels = record.labels if isinstance(record.labels, dict) else {}
        build_id = ""
        for key in (
            "build_id",
            "build-id",
            "ci-build-id",
            "pipeline_run_id",
            "tekton.dev/pipelineRun",
            "github.run_id",
        ):
            if labels.get(key):
                build_id = str(labels[key])[:256]
                break

        containers = (
            record.container_summary
            if isinstance(record.container_summary, list)
            else []
        )
        cpu_requests = []
        memory_requests = []
        for container in containers:
            if not isinstance(container, dict):
                continue
            cpu_requests.append(_quantity(container.get("cpu_request")))
            memory_requests.append(_quantity(container.get("memory_request")))
        cpu_request = (
            float(sum(cpu_requests))
            if cpu_requests and all(value is not None and value > 0 for value in cpu_requests)
            else None
        )
        memory_request = (
            int(sum(memory_requests))
            if memory_requests
            and all(value is not None and value > 0 for value in memory_requests)
            else None
        )
        updates = {}
        if build_id and not record.build_id:
            updates["build_id"] = build_id
        if cpu_request is not None and record.cpu_request_cores is None:
            updates["cpu_request_cores"] = cpu_request
        if memory_request is not None and record.memory_request_bytes is None:
            updates["memory_request_bytes"] = memory_request
        if updates:
            for key, value in updates.items():
                setattr(record, key, value)
            changed.append(record)
        if len(changed) >= 500:
            PodRecord.objects.bulk_update(
                changed,
                ["build_id", "cpu_request_cores", "memory_request_bytes"],
            )
            changed = []
    if changed:
        PodRecord.objects.bulk_update(
            changed,
            ["build_id", "cpu_request_cores", "memory_request_bytes"],
        )


class Migration(migrations.Migration):

    dependencies = [
        ("pods", "0006_backfill_default_cluster_watch"),
    ]

    operations = [
        migrations.AddField(
            model_name="cluster",
            name="build_id_label",
            field=models.CharField(blank=True, default="build_id", max_length=128),
        ),
        migrations.AddField(
            model_name="podrecord",
            name="build_id",
            field=models.CharField(blank=True, db_index=True, default="", max_length=256),
        ),
        migrations.AddField(
            model_name="podrecord",
            name="cpu_request_cores",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="podrecord",
            name="memory_request_bytes",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="WatermarkSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("date", models.DateField(db_index=True)),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("cluster", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="watermark_snapshots", to="pods.cluster")),
            ],
            options={
                "db_table": "watermark_snapshot",
                "ordering": ["-date", "cluster_id"],
            },
        ),
        migrations.AddConstraint(
            model_name="watermarksnapshot",
            constraint=models.UniqueConstraint(
                fields=("cluster", "date"),
                name="watermark_cluster_date_uniq",
            ),
        ),
        migrations.RunPython(
            backfill_requests_and_build_id,
            migrations.RunPython.noop,
        ),
    ]
