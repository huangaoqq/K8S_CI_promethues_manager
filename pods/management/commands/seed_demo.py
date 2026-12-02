from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from pods.classification import category_key, classify_pod, load_categories
from pods.metrics import usage_percent
from pods.models import Cluster, DashboardSetting, PodRecord

GI = 1024**3
MI = 1024**2

DEMO_PODS = [
    ("ci-build-checkout-7f8c9d-x2m4p", "checkout-service", 1.0, 1 * GI, 0.97, 0.46 * GI, 3000, None),
    ("ci-build-payment-5c6b48-j9q2r", "payment-api", 2.0, 2 * GI, 0.84, 1.94 * GI, 5100, 620),
    ("ci-build-web-console-84d7f6-t7n8k", "web-console", 0.5, 512 * MI, 0.495, 0.31 * GI, 980, None),
    ("ci-build-user-sync-6db9c5-w4x1a", "user-service", 2.0, 2 * GI, 0.31, 0.42 * GI, 5300, 1680),
    ("ci-build-inventory-7c5f8b-k2m9d", "inventory-api", 1.0, 1 * GI, 0.24, 0.33 * GI, 760, None),
    ("ci-build-notify-59b6d8-f3p7s", "notification-worker", 0.5, 512 * MI, 0.105, 0.18 * GI, 4300, 2100),
    ("ci-build-report-6f8d47-m5v2c", "report-generator", 4.0, 4 * GI, 0.72, 1.25 * GI, 670, None),
    ("ci-build-order-7b9c6d-r8w3h", "order-service", 2.0, 2 * GI, 1.43, 0.68 * GI, 3400, 940),
    ("ci-build-auth-8c4e7f-q1z6l", "auth-service", 1.0, 1 * GI, 0.86, 0.38 * GI, 2400, 280),
    ("ci-build-search-5d8f9a-n7t4b", "search-indexer", 4.0, 8 * GI, 1.92, 4.9 * GI, 4700, 1250),
    ("ci-build-legacy-9e2a5c-v6j8p", "legacy-batch", 2.0, 4 * GI, 1.61, 1.32 * GI, 6000, 3100),
    ("ci-build-mobile-4a7d8e-h9k2s", "mobile-gateway", 0.5, 512 * MI, 0.19, 0.295 * GI, 1900, 430),
]


class Command(BaseCommand):
    help = "Create/update a realistic local demo dataset (uid prefix demo-)."

    def handle(self, *args, **options):
        now = timezone.now()
        DashboardSetting.get_solo(30)
        cluster, _ = Cluster.objects.get_or_create(
            name="default",
            defaults={"auth_mode": Cluster.AUTH_IN_CLUSTER, "enabled": True},
        )
        categories = load_categories()

        deleted, _ = PodRecord.objects.filter(uid__startswith="demo-").delete()
        if deleted:
            self.stdout.write(f"removed {deleted} old demo rows")

        created = 0
        for index, item in enumerate(DEMO_PODS, start=1):
            (
                name,
                pipeline,
                cpu_limit,
                mem_limit,
                cpu_peak,
                mem_peak,
                age,
                ended_ago,
            ) = item
            created_at = now - timedelta(seconds=age)
            running = ended_ago is None
            finished_at = None if running else now - timedelta(seconds=ended_ago)
            cpu_pct = usage_percent(cpu_peak, cpu_limit)
            mem_pct = usage_percent(mem_peak, mem_limit)
            record = PodRecord.objects.create(
                cluster=cluster,
                uid=f"demo-{index:03d}",
                namespace="ci-build",
                name=name,
                pipeline=pipeline,
                build_id=f"demo-build-{index:03d}",
                node_name="ci-node-01",
                labels={"env": "ci-build", "pipeline": pipeline, "demo": "true"},
                container_summary=[
                    {
                        "name": "build",
                        "image": "demo/build-runner:latest",
                        "cpu_limit": f"{cpu_limit}",
                        "memory_limit": str(mem_limit),
                        "cpu_request": str(round(cpu_limit * 0.5, 3)),
                        "memory_request": str(int(mem_limit * 0.6)),
                    }
                ],
                created_at=created_at,
                started_at=created_at,
                finished_at=finished_at,
                last_seen_at=finished_at or now,
                phase="Running" if running else "Succeeded",
                status=PodRecord.STATUS_RUNNING if running else PodRecord.STATUS_FINISHED,
                cpu_request_cores=cpu_limit * 0.5,
                memory_request_bytes=int(mem_limit * 0.6),
                cpu_limit_cores=cpu_limit,
                memory_limit_bytes=mem_limit,
                cpu_peak_cores=cpu_peak,
                memory_peak_bytes=int(mem_peak),
                cpu_peak_pct=round(cpu_pct, 2) if cpu_pct is not None else None,
                memory_peak_pct=round(mem_pct, 2) if mem_pct is not None else None,
                cpu_p95_cores=round(cpu_peak * 0.9, 6) if not running else None,
                cpu_p99_cores=round(cpu_peak * 0.98, 6) if not running else None,
                memory_p95_bytes=int(mem_peak * 0.92) if not running else None,
                memory_p99_bytes=int(mem_peak * 0.98) if not running else None,
                cpu_sample_count=(
                    max(1, int((finished_at - created_at).total_seconds() / 30))
                    if not running
                    else 0
                ),
                memory_sample_count=(
                    max(1, int((finished_at - created_at).total_seconds() / 30))
                    if not running
                    else 0
                ),
                last_cpu_cores=cpu_peak * 0.7,
                last_memory_bytes=int(mem_peak * 0.9),
                last_sampled_at=now,
                category=category_key(classify_pod(cpu_pct, mem_pct, categories)),
                collection_status=(
                    PodRecord.COLLECTION_RUNNING
                    if running
                    else PodRecord.COLLECTION_COLLECTED
                ),
                collected_at=None if running else now,
            )
            created += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"seeded {created} demo Pods (running={sum(1 for p in DEMO_PODS if p[7] is None)})"
            )
        )
