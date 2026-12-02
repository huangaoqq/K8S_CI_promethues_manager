import django.db.models.deletion
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import migrations, models

DEFAULT_ALERT_TEMPLATE = """{
  "alert": "K8S cluster scheduling watermark exceeded",
  "time": "{time}",
  "date": "{date}",
  "triggered": "{triggered}",
  "cpu_percent": {cpu},
  "memory_percent": {memory},
  "cpu_threshold": {cpu_threshold},
  "memory_threshold": {memory_threshold}
}"""


def backfill_default_cluster_and_admin(apps, schema_editor):
    Cluster = apps.get_model("pods", "Cluster")
    PodRecord = apps.get_model("pods", "PodRecord")
    LegacyAlertSetting = apps.get_model("pods", "LegacyAlertSetting")
    AlertSetting = apps.get_model("pods", "AlertSetting")
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    UserProfile = apps.get_model("pods", "UserProfile")

    cluster = Cluster.objects.order_by("id").first()
    if cluster is None:
        cluster = Cluster.objects.create(
            name="default",
            auth_mode="in_cluster",
            enabled=True,
            namespaces=[],
            pipeline_label="pipeline",
        )
    PodRecord.objects.filter(cluster__isnull=True).update(cluster=cluster)

    legacy = LegacyAlertSetting.objects.order_by("singleton_id").first()
    if legacy is not None and not AlertSetting.objects.filter(cluster=cluster).exists():
        AlertSetting.objects.create(
            cluster=cluster,
            enabled=legacy.enabled,
            cpu_threshold_pct=legacy.cpu_threshold_pct,
            memory_threshold_pct=legacy.memory_threshold_pct,
            webhook_url=legacy.webhook_url,
            message_template=legacy.message_template or DEFAULT_ALERT_TEMPLATE,
            content_type=legacy.content_type,
            repeat_interval_minutes=legacy.repeat_interval_minutes,
            last_state=legacy.last_state,
            last_alert_at=legacy.last_alert_at,
            last_alert_metric=legacy.last_alert_metric,
            last_alert_value=legacy.last_alert_value,
            last_error=legacy.last_error,
        )

    admin, created = User.objects.get_or_create(
        username="admin",
        defaults={
            "password": make_password("123"),
            "is_staff": True,
            "is_superuser": True,
            "is_active": True,
        },
    )
    profile, _ = UserProfile.objects.get_or_create(
        user=admin,
        defaults={
            "can_view_dashboard": True,
            "can_manage_categories": True,
            "can_view_watermark": True,
            "can_manage_alerts": True,
            "can_manage_retention": True,
        },
    )
    if created:
        profile.must_change_password = True
        profile.save(update_fields=["must_change_password"])


class Migration(migrations.Migration):

    dependencies = [
        ("pods", "0004_agentlease"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Cluster",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=128, unique=True)),
                ("auth_mode", models.CharField(choices=[("in_cluster", "In-cluster ServiceAccount"), ("token", "API Server + Bearer Token")], default="token", max_length=16)),
                ("api_server", models.URLField(blank=True, default="", max_length=2048)),
                ("bearer_token_encrypted", models.TextField(blank=True, default="")),
                ("verify_ssl", models.BooleanField(default=True)),
                ("prometheus_url", models.URLField(blank=True, default="", max_length=2048)),
                ("prometheus_cluster_label", models.CharField(blank=True, default="", max_length=128)),
                ("prometheus_cluster_value", models.CharField(blank=True, default="", max_length=256)),
                ("namespaces", models.JSONField(blank=True, default=list)),
                ("label_selector", models.CharField(blank=True, default="", max_length=1024)),
                ("pipeline_label", models.CharField(blank=True, default="pipeline", max_length=128)),
                ("enabled", models.BooleanField(default=True)),
                ("last_watch_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "cluster",
                "ordering": ["name", "id"],
            },
        ),
        migrations.CreateModel(
            name="UserProfile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("can_view_dashboard", models.BooleanField(default=False)),
                ("can_manage_categories", models.BooleanField(default=False)),
                ("can_view_watermark", models.BooleanField(default=False)),
                ("can_manage_alerts", models.BooleanField(default=False)),
                ("can_manage_retention", models.BooleanField(default=False)),
                ("must_change_password", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("allowed_clusters", models.ManyToManyField(blank=True, related_name="users", to="pods.cluster")),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="profile", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "db_table": "user_profile",
            },
        ),
        migrations.AddField(
            model_name="podrecord",
            name="cluster",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="pods", to="pods.cluster"),
        ),
        migrations.AlterField(
            model_name="podrecord",
            name="uid",
            field=models.CharField(db_index=True, max_length=160),
        ),
        migrations.AddConstraint(
            model_name="podrecord",
            constraint=models.UniqueConstraint(fields=("cluster", "uid"), name="pod_cluster_uid_uniq"),
        ),
        migrations.RenameModel(old_name="AlertSetting", new_name="LegacyAlertSetting"),
        migrations.AlterModelTable(name="legacyalertsetting", table="alert_setting_legacy"),
        migrations.CreateModel(
            name="AlertSetting",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("enabled", models.BooleanField(default=False)),
                ("cpu_threshold_pct", models.FloatField(blank=True, default=80, null=True)),
                ("memory_threshold_pct", models.FloatField(blank=True, default=80, null=True)),
                ("webhook_url", models.URLField(blank=True, default="", max_length=2048)),
                ("message_template", models.TextField(default=DEFAULT_ALERT_TEMPLATE)),
                ("content_type", models.CharField(choices=[("application/json", "application/json"), ("text/plain", "text/plain")], default="application/json", max_length=64)),
                ("repeat_interval_minutes", models.PositiveIntegerField(default=30)),
                ("last_state", models.CharField(choices=[("normal", "Normal"), ("alarm", "Alarm")], default="normal", max_length=16)),
                ("last_alert_at", models.DateTimeField(blank=True, null=True)),
                ("last_alert_metric", models.CharField(blank=True, default="", max_length=32)),
                ("last_alert_value", models.FloatField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("cluster", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="alert_setting", to="pods.cluster")),
            ],
            options={
                "db_table": "alert_setting",
            },
        ),
        migrations.RunPython(
            backfill_default_cluster_and_admin,
            migrations.RunPython.noop,
        ),
        migrations.DeleteModel(name="LegacyAlertSetting"),
        migrations.AlterField(
            model_name="podrecord",
            name="cluster",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="pods", to="pods.cluster"),
        ),
    ]
