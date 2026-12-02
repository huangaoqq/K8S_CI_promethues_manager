from __future__ import annotations

import uuid
from datetime import timedelta

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .credential_crypto import decrypt_secret, encrypt_secret

DEFAULT_ALERT_MESSAGE_TEMPLATE = """{
  "alert": "K8S cluster scheduling watermark exceeded",
  "time": "{time}",
  "date": "{date}",
  "triggered": "{triggered}",
  "cpu_percent": {cpu},
  "memory_percent": {memory},
  "cpu_threshold": {cpu_threshold},
  "memory_threshold": {memory_threshold}
}"""


def generate_category_key() -> str:
    return f"cat-{uuid.uuid4().hex[:12]}"


class ResourceCategory(models.Model):
    """Mutable classification rule evaluated in priority order."""

    OPERATOR_GTE = "gte"
    OPERATOR_LT = "lt"
    OPERATOR_CHOICES = [
        (OPERATOR_GTE, ">="),
        (OPERATOR_LT, "<"),
    ]

    LOGIC_ANY = "any"
    LOGIC_ALL = "all"
    LOGIC_CHOICES = [
        (LOGIC_ANY, "任一资源满足"),
        (LOGIC_ALL, "全部资源满足"),
    ]

    key = models.CharField(
        max_length=64,
        unique=True,
        default=generate_category_key,
        editable=False,
    )
    name = models.CharField(max_length=64, unique=True)
    cpu_threshold_pct = models.FloatField(null=True, blank=True)
    memory_threshold_pct = models.FloatField(null=True, blank=True)
    operator = models.CharField(
        max_length=8,
        choices=OPERATOR_CHOICES,
        default=OPERATOR_GTE,
    )
    logic = models.CharField(
        max_length=8,
        choices=LOGIC_CHOICES,
        default=LOGIC_ANY,
    )
    priority = models.PositiveIntegerField(default=100)
    color = models.CharField(max_length=16, default="#38bdf8")
    is_fallback = models.BooleanField(
        default=False,
        help_text="Fallback rules ignore thresholds and are evaluated after all normal rules.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "resource_category"
        ordering = ["priority", "id"]

    def __str__(self) -> str:
        return self.name


class Cluster(models.Model):
    """A K8S cluster that the Agent can watch and the Web can display."""

    AUTH_IN_CLUSTER = "in_cluster"
    AUTH_TOKEN = "token"
    AUTH_CHOICES = [
        (AUTH_IN_CLUSTER, "In-cluster ServiceAccount"),
        (AUTH_TOKEN, "API Server + Bearer Token"),
    ]

    name = models.CharField(max_length=128, unique=True)
    auth_mode = models.CharField(
        max_length=16,
        choices=AUTH_CHOICES,
        default=AUTH_TOKEN,
    )
    api_server = models.URLField(max_length=2048, blank=True, default="")
    bearer_token_encrypted = models.TextField(blank=True, default="")
    verify_ssl = models.BooleanField(default=True)

    prometheus_url = models.URLField(max_length=2048, blank=True, default="")
    prometheus_cluster_label = models.CharField(max_length=128, blank=True, default="")
    prometheus_cluster_value = models.CharField(max_length=256, blank=True, default="")
    prometheus_username = models.CharField(max_length=256, blank=True, default="")
    prometheus_password_encrypted = models.TextField(blank=True, default="")

    namespaces = models.JSONField(default=list, blank=True)
    label_selector = models.CharField(max_length=1024, blank=True, default="")
    pipeline_label = models.CharField(max_length=128, blank=True, default="pipeline")
    build_id_label = models.CharField(max_length=128, blank=True, default="build_id")

    enabled = models.BooleanField(default=True)
    is_default = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Default cluster selected by the dashboard and subpages.",
    )
    # Per-cluster background watermark sampling period. The Web lets operators
    # change it from the cluster watermark page; the Agent reads it from DB on
    # every due check, so no restart is required.
    watermark_sample_interval_seconds = models.PositiveIntegerField(
        default=600,
        validators=[MinValueValidator(60), MaxValueValidator(86400)],
        help_text="How often the Agent stores an all-Pod scheduling watermark sample.",
    )
    # Chart-only thresholds. They are independent from AlertSetting so chart
    # highlighting never changes backend alert behavior.
    watermark_cpu_threshold_pct = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    watermark_memory_threshold_pct = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    last_watch_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cluster"
        ordering = ["name", "id"]

    def set_token(self, token: str) -> None:
        self.bearer_token_encrypted = encrypt_secret(token or "")

    def get_token(self) -> str:
        return decrypt_secret(self.bearer_token_encrypted or "")

    @property
    def has_token(self) -> bool:
        return bool(self.bearer_token_encrypted)

    def set_prometheus_password(self, password: str) -> None:
        self.prometheus_password_encrypted = encrypt_secret(password or "")

    def get_prometheus_password(self) -> str:
        return decrypt_secret(self.prometheus_password_encrypted or "")

    @property
    def has_prometheus_password(self) -> bool:
        return bool(self.prometheus_password_encrypted)

    @classmethod
    def ensure_default(cls) -> "Cluster | None":
        """Keep exactly one enabled default cluster when possible."""
        cls.objects.filter(enabled=False, is_default=True).update(
            is_default=False
        )
        enabled = cls.objects.filter(enabled=True)
        default = enabled.filter(is_default=True).order_by("name", "id").first()
        if default is not None:
            enabled.exclude(pk=default.pk).update(is_default=False)
            return default
        default = enabled.order_by("name", "id").first()
        if default is not None:
            default.is_default = True
            default.save(update_fields=["is_default", "updated_at"])
        return default

    def __str__(self) -> str:
        return self.name


class UserProfile(models.Model):
    """Application-level permissions for a Django user."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    can_view_dashboard = models.BooleanField(default=False)
    can_manage_categories = models.BooleanField(default=False)
    can_view_watermark = models.BooleanField(default=False)
    can_manage_alerts = models.BooleanField(default=False)
    can_manage_retention = models.BooleanField(default=False)
    must_change_password = models.BooleanField(default=False)
    allowed_clusters = models.ManyToManyField(
        Cluster,
        blank=True,
        related_name="users",
    )
    # Per-user rules for the pipeline spec optimization list. All values are
    # percentages of (Pod lifetime peak / current request).
    pipeline_cpu_max_pct = models.FloatField(
        default=80,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    pipeline_cpu_min_pct = models.FloatField(
        default=30,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    pipeline_cpu_suggested_pct = models.FloatField(
        default=60,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    pipeline_memory_max_pct = models.FloatField(
        default=80,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    pipeline_memory_min_pct = models.FloatField(
        default=30,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    pipeline_memory_suggested_pct = models.FloatField(
        default=60,
        validators=[MinValueValidator(0), MaxValueValidator(1000)],
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "user_profile"

    @classmethod
    def get_or_create_for_user(cls, user) -> "UserProfile":
        profile, _ = cls.objects.get_or_create(user=user)
        return profile

    def __str__(self) -> str:
        return f"profile for {self.user_id}"


class AlertSetting(models.Model):
    """Per-cluster webhook alert settings for the scheduling watermark."""

    CONTENT_JSON = "application/json"
    CONTENT_TEXT = "text/plain"
    CONTENT_TYPE_CHOICES = [
        (CONTENT_JSON, "application/json"),
        (CONTENT_TEXT, "text/plain"),
    ]

    STATE_NORMAL = "normal"
    STATE_ALARM = "alarm"
    STATE_CHOICES = [
        (STATE_NORMAL, "Normal"),
        (STATE_ALARM, "Alarm"),
    ]

    cluster = models.OneToOneField(
        Cluster,
        on_delete=models.CASCADE,
        related_name="alert_setting",
    )
    enabled = models.BooleanField(default=False)
    cpu_threshold_pct = models.FloatField(null=True, blank=True, default=80)
    memory_threshold_pct = models.FloatField(null=True, blank=True, default=80)
    webhook_url = models.URLField(max_length=2048, blank=True, default="")
    message_template = models.TextField(default=DEFAULT_ALERT_MESSAGE_TEMPLATE)
    content_type = models.CharField(
        max_length=64,
        choices=CONTENT_TYPE_CHOICES,
        default=CONTENT_JSON,
    )
    repeat_interval_minutes = models.PositiveIntegerField(default=30)
    last_state = models.CharField(
        max_length=16,
        choices=STATE_CHOICES,
        default=STATE_NORMAL,
    )
    last_alert_at = models.DateTimeField(null=True, blank=True)
    last_alert_metric = models.CharField(max_length=32, blank=True, default="")
    last_alert_value = models.FloatField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "alert_setting"

    @classmethod
    def get_for_cluster(cls, cluster: Cluster) -> "AlertSetting":
        setting, _ = cls.objects.get_or_create(cluster=cluster)
        return setting

    def __str__(self) -> str:
        return f"alert for {self.cluster_id}: {'on' if self.enabled else 'off'}"


class WatermarkSnapshot(models.Model):
    """Persisted daily cluster scheduling-watermark payload."""

    cluster = models.ForeignKey(
        Cluster,
        on_delete=models.CASCADE,
        related_name="watermark_snapshots",
    )
    date = models.DateField(db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "watermark_snapshot"
        ordering = ["-date", "cluster_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["cluster", "date"],
                name="watermark_cluster_date_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.cluster_id}/{self.date}"


class WatermarkSample(models.Model):
    """One periodic all-Pod scheduling-watermark point.

    Unlike WatermarkSnapshot (a daily payload used by capacity planning), this
    table is the source for the cluster watermark detail curves. Only the
    all-Pod scope (Pending + Running) is sampled; the running-only view was
    removed.
    """

    cluster = models.ForeignKey(
        Cluster,
        on_delete=models.CASCADE,
        related_name="watermark_samples",
    )
    sampled_at = models.DateTimeField(db_index=True)
    cpu_pct = models.FloatField(null=True, blank=True)
    memory_pct = models.FloatField(null=True, blank=True)
    metric_style = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "watermark_sample"
        ordering = ["-sampled_at"]
        indexes = [
            models.Index(
                fields=["cluster", "sampled_at"],
                name="wm_sample_cluster_time_idx",
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["cluster", "sampled_at"],
                name="watermark_sample_cluster_time_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.cluster_id}/{self.sampled_at.isoformat()}"


class LLMSetting(models.Model):
    """Singleton settings for the supported OpenAI-compatible providers."""

    PROVIDER_DEEPSEEK = "deepseek"
    PROVIDER_QWEN = "qwen"
    PROVIDER_CHOICES = [
        (PROVIDER_DEEPSEEK, "DeepSeek"),
        (PROVIDER_QWEN, "千问"),
    ]

    singleton_id = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False
    )
    active_provider = models.CharField(
        max_length=16,
        choices=PROVIDER_CHOICES,
        default=PROVIDER_DEEPSEEK,
    )

    # Blank/None means "fall back to config.yaml LLM.DEEPSEEK / LLM.QWEN".
    deepseek_base_url = models.URLField(
        max_length=2048,
        blank=True,
        default="",
    )
    deepseek_api_key_encrypted = models.TextField(blank=True, default="")
    deepseek_model = models.CharField(
        max_length=128, blank=True, default=""
    )
    deepseek_timeout_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=None,
        validators=[MinValueValidator(5), MaxValueValidator(300)],
    )

    qwen_base_url = models.URLField(
        max_length=2048,
        blank=True,
        default="",
    )
    qwen_api_key_encrypted = models.TextField(blank=True, default="")
    qwen_model = models.CharField(
        max_length=128, blank=True, default=""
    )
    qwen_timeout_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=None,
        validators=[MinValueValidator(5), MaxValueValidator(300)],
    )

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "llm_setting"

    def save(self, *args, **kwargs):
        self.singleton_id = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "LLMSetting":
        setting, _ = cls.objects.get_or_create(singleton_id=1)
        return setting

    def get_provider_config(self, provider: str) -> dict:
        if provider == self.PROVIDER_QWEN:
            return {
                "base_url": self.qwen_base_url,
                "model": self.qwen_model,
                "timeout_seconds": self.qwen_timeout_seconds,
            }
        return {
            "base_url": self.deepseek_base_url,
            "model": self.deepseek_model,
            "timeout_seconds": self.deepseek_timeout_seconds,
        }

    def set_provider_config(
        self,
        provider: str,
        *,
        base_url: str,
        model: str,
        timeout_seconds: int,
    ) -> None:
        if provider == self.PROVIDER_QWEN:
            self.qwen_base_url = base_url
            self.qwen_model = model
            self.qwen_timeout_seconds = timeout_seconds
        else:
            self.deepseek_base_url = base_url
            self.deepseek_model = model
            self.deepseek_timeout_seconds = timeout_seconds

    def set_api_key(self, provider: str, api_key: str) -> None:
        if provider == self.PROVIDER_QWEN:
            self.qwen_api_key_encrypted = encrypt_secret(api_key or "")
        else:
            self.deepseek_api_key_encrypted = encrypt_secret(api_key or "")

    def get_api_key(self, provider: str) -> str:
        encrypted = (
            self.qwen_api_key_encrypted
            if provider == self.PROVIDER_QWEN
            else self.deepseek_api_key_encrypted
        )
        return decrypt_secret(encrypted or "")

    def has_api_key(self, provider: str) -> bool:
        encrypted = (
            self.qwen_api_key_encrypted
            if provider == self.PROVIDER_QWEN
            else self.deepseek_api_key_encrypted
        )
        return bool(encrypted)

    def __str__(self) -> str:
        return f"{self.active_provider}"


class CapacityAnalysis(models.Model):
    """Persisted LLM capacity analysis for one cluster."""

    STATUS_SUCCESS = "success"
    STATUS_ERROR = "error"
    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_ERROR, "Error"),
    ]

    cluster = models.ForeignKey(
        Cluster,
        on_delete=models.CASCADE,
        related_name="capacity_analyses",
    )
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_SUCCESS,
        db_index=True,
    )
    provider = models.CharField(
        max_length=16,
        choices=LLMSetting.PROVIDER_CHOICES,
        default=LLMSetting.PROVIDER_DEEPSEEK,
    )
    model = models.CharField(max_length=128, blank=True, default="")
    snapshot_count = models.PositiveIntegerField(default=0)
    base_url = models.CharField(max_length=2048, blank=True, default="")
    result = models.TextField(blank=True, default="")
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "capacity_analysis"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["cluster", "created_at"],
                name="capacity_analysis_cluster_idx",
            )
        ]

    def __str__(self) -> str:
        return f"{self.cluster_id}/{self.status}/{self.created_at}"


class DashboardSetting(models.Model):
    """Singleton row for mutable settings controlled from the web UI."""

    singleton_id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    retention_days = models.PositiveIntegerField(
        default=30,
        validators=[MinValueValidator(1), MaxValueValidator(3650)],
        help_text="How many days finished Pod records are kept.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "dashboard_setting"

    def save(self, *args, **kwargs):
        self.singleton_id = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls, default_retention_days: int = 30) -> "DashboardSetting":
        setting, _ = cls.objects.get_or_create(
            singleton_id=1,
            defaults={"retention_days": max(1, int(default_retention_days))},
        )
        return setting

    @classmethod
    def current_retention_days(cls, default_retention_days: int = 30) -> int:
        return cls.get_solo(default_retention_days).retention_days

    def __str__(self) -> str:
        return f"retention={self.retention_days}d"


class AgentLease(models.Model):
    """Singleton DB lease proving which Agent instance is the active leader."""

    singleton_id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    instance_id = models.CharField(max_length=64, blank=True, default="")
    hostname = models.CharField(max_length=253, blank=True, default="")
    pid = models.PositiveIntegerField(null=True, blank=True)
    acquired_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agent_lease"

    def save(self, *args, **kwargs):
        self.singleton_id = 1
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"agent={self.instance_id or '-'}"


class PodRecord(models.Model):
    STATUS_RUNNING = "running"
    STATUS_FINISHED = "finished"
    STATUS_CHOICES = [
        (STATUS_RUNNING, "Running"),
        (STATUS_FINISHED, "Finished"),
    ]

    COLLECTION_RUNNING = "running"
    COLLECTION_PENDING = "pending"
    COLLECTION_COLLECTING = "collecting"
    COLLECTION_COLLECTED = "collected"
    COLLECTION_ERROR = "error"
    COLLECTION_CHOICES = [
        (COLLECTION_RUNNING, "Running / live sampling"),
        (COLLECTION_PENDING, "Pending collection"),
        (COLLECTION_COLLECTING, "Collecting"),
        (COLLECTION_COLLECTED, "Collected"),
        (COLLECTION_ERROR, "Collection error"),
    ]

    cluster = models.ForeignKey(
        Cluster,
        on_delete=models.PROTECT,
        related_name="pods",
    )
    uid = models.CharField(max_length=160, db_index=True)
    namespace = models.CharField(max_length=253)
    name = models.CharField(max_length=253)
    pipeline = models.CharField(max_length=512, blank=True, default="")
    build_id = models.CharField(max_length=256, blank=True, default="", db_index=True)
    node_name = models.CharField(max_length=253, blank=True, default="")

    labels = models.JSONField(default=dict, blank=True)
    container_summary = models.JSONField(default=list, blank=True)

    # Lifecycle signals observed from the Kubernetes Watch. These fields are
    # nullable/blank because records written before this feature existed have
    # no lifecycle data; "unknown" must never be rendered as 0 or False.
    scheduled_at = models.DateTimeField(null=True, blank=True)
    pending_seconds = models.FloatField(null=True, blank=True)
    termination_reason = models.CharField(max_length=64, blank=True, default="")
    termination_message = models.TextField(blank=True, default="")
    exit_code = models.IntegerField(null=True, blank=True)
    restart_count = models.IntegerField(null=True, blank=True)
    oom_killed = models.BooleanField(null=True, blank=True)
    evicted = models.BooleanField(null=True, blank=True)
    last_termination_reason = models.CharField(max_length=64, blank=True, default="")
    container_status_summary = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    phase = models.CharField(max_length=32, blank=True, default="")

    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_RUNNING,
        db_index=True,
    )
    cpu_request_cores = models.FloatField(null=True, blank=True)
    memory_request_bytes = models.BigIntegerField(null=True, blank=True)
    cpu_limit_cores = models.FloatField(null=True, blank=True)
    memory_limit_bytes = models.BigIntegerField(null=True, blank=True)

    cpu_peak_cores = models.FloatField(null=True, blank=True)
    memory_peak_bytes = models.BigIntegerField(null=True, blank=True)
    cpu_peak_pct = models.FloatField(null=True, blank=True)
    memory_peak_pct = models.FloatField(null=True, blank=True)

    # Percentiles are computed from the finalized lifecycle curve. They are
    # the basis for request/limit recommendations; running Pods only have
    # incremental peaks until collection finishes.
    cpu_p95_cores = models.FloatField(null=True, blank=True)
    cpu_p99_cores = models.FloatField(null=True, blank=True)
    memory_p95_bytes = models.BigIntegerField(null=True, blank=True)
    memory_p99_bytes = models.BigIntegerField(null=True, blank=True)
    cpu_sample_count = models.PositiveIntegerField(default=0)
    memory_sample_count = models.PositiveIntegerField(default=0)

    last_cpu_cores = models.FloatField(null=True, blank=True)
    last_memory_bytes = models.BigIntegerField(null=True, blank=True)
    last_sampled_at = models.DateTimeField(null=True, blank=True)

    # Key of the ResourceCategory. It is a point-in-time value written by the
    # agent; the web re-evaluates current category rules when reading.
    category = models.CharField(max_length=64, default="C", db_index=True)

    collection_status = models.CharField(
        max_length=16,
        choices=COLLECTION_CHOICES,
        default=COLLECTION_RUNNING,
        db_index=True,
    )
    collection_attempts = models.PositiveSmallIntegerField(default=0)
    collection_error = models.TextField(blank=True, default="")
    collection_warning = models.TextField(blank=True, default="")
    collection_started_at = models.DateTimeField(null=True, blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    next_collection_at = models.DateTimeField(null=True, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pod_record"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["namespace", "name", "created_at"], name="pod_ns_name_created_idx"),
            models.Index(fields=["status", "category"], name="pod_status_category_idx"),
            models.Index(
                fields=["collection_status", "next_collection_at"],
                name="pod_collection_due_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["cluster", "uid"],
                name="pod_cluster_uid_uniq",
            )
        ]

    @property
    def is_running(self) -> bool:
        return self.status == self.STATUS_RUNNING

    @property
    def effective_finished_at(self):
        return self.finished_at or self.last_seen_at

    @property
    def lifetime_seconds(self) -> float:
        end = self.effective_finished_at
        if not end or not self.created_at:
            return 0.0
        return max(0.0, (end - self.created_at).total_seconds())

    def mark_finished(self, finished_at, *, delay_seconds: int = 30) -> None:
        if self.status == self.STATUS_FINISHED and self.finished_at:
            return
        self.status = self.STATUS_FINISHED
        self.finished_at = finished_at
        if self.collection_status == self.COLLECTION_RUNNING:
            self.collection_status = self.COLLECTION_PENDING
            self.next_collection_at = timezone.now() + timedelta(seconds=delay_seconds)

    def __str__(self) -> str:
        return f"{self.cluster_id}/{self.namespace}/{self.name}"
