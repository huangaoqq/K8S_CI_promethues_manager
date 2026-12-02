from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, close_old_connections

from pods.agent_health import acquire_lease, release_lease, renew_lease
from pods.collector import (
    cleanup_retention,
    process_due_collections,
    reset_stale_collections,
    sample_running_pods,
)
from pods.cluster_runtime import cluster_kube_client
from pods.config import load_config
from pods.k8s_watcher import start_watchers
from pods.models import Cluster
from pods.watermark import (
    check_all_cluster_alerts,
    ensure_watermark_snapshots,
    sample_due_watermark_snapshots,
)

logger = logging.getLogger("pods.agent")

REQUIRED_TABLES = {
    "dashboard_setting",
    "pod_record",
    "resource_category",
    "alert_setting",
    "agent_lease",
    "cluster",
    "user_profile",
    "watermark_snapshot",
    "watermark_sample",
    "auth_user",
    "django_session",
    "django_content_type",
}


class Command(BaseCommand):
    help = (
        "Run the singleton CI Pod agent: Kubernetes watch, running-Pod peak "
        "sampling, finished-Pod collection, periodic cluster watermark "
        "sampling, retention cleanup, cluster watermark alerts and a "
        "DB-backed leader lease."
    )

    def add_arguments(self, parser):
        parser.add_argument("--no-watch", action="store_true", help="Do not start K8s watcher threads.")
        parser.add_argument("--no-sampler", action="store_true", help="Do not sample running Pods.")
        parser.add_argument("--no-collector", action="store_true", help="Do not collect finished Pods.")
        parser.add_argument("--no-cleanup", action="store_true", help="Do not run retention cleanup.")
        parser.add_argument("--no-alerts", action="store_true", help="Do not run watermark alert checks.")
        parser.add_argument(
            "--no-watermark-sampler",
            action="store_true",
            help="Do not store periodic cluster watermark samples.",
        )
        parser.add_argument(
            "--no-snapshots",
            action="store_true",
            help="Do not generate daily watermark snapshots.",
        )
        parser.add_argument(
            "--once",
            action="store_true",
            help="Acquire the lease, run one sampler/collector/cleanup/alert pass and exit.",
        )

    def handle(self, *args, **options):
        config = load_config()
        if not self._tables_ready():
            raise CommandError("Database is not migrated. Run: python manage.py migrate")

        enabled_clusters = list(Cluster.objects.filter(enabled=True).order_by("id"))
        if not enabled_clusters:
            logger.warning(
                "No enabled Cluster rows found. Add clusters in /manage/clusters/; "
                "watchers will not start."
            )
        for cluster in enabled_clusters:
            if (
                not (cluster.namespaces or [])
                and not (cluster.label_selector or "").strip()
            ):
                logger.warning(
                    "Cluster %s has no namespace and no label selector; "
                    "the agent will watch every Pod in that cluster.",
                    cluster.name,
                )

        instance_id = uuid.uuid4().hex
        hostname = socket.gethostname()
        pid = os.getpid()
        stop_event = threading.Event()
        self._install_signal_handlers(stop_event)

        if options["once"]:
            if not acquire_lease(
                config, instance_id=instance_id, hostname=hostname, pid=pid
            ):
                self.stdout.write(
                    self.style.WARNING(
                        "Another Agent currently holds the leader lease; one-off run skipped."
                    )
                )
                return
            try:
                reset_stale_collections()
                sampled = 0 if options["no_sampler"] else sample_running_pods(config)
                collected = (
                    0 if options["no_collector"] else process_due_collections(config)
                )
                cleaned = 0 if options["no_cleanup"] else cleanup_retention(config)
                alert = (
                    {"state": "skipped"}
                    if options["no_alerts"]
                    else check_all_cluster_alerts(config)
                )
                watermark_samples = (
                    {}
                    if options["no_watermark_sampler"]
                    else sample_due_watermark_snapshots(config)
                )
                snapshots = (
                    {}
                    if options["no_snapshots"]
                    else ensure_watermark_snapshots(config)
                )
                self.stdout.write(
                    self.style.SUCCESS(
                        f"sample={sampled} collected={collected} cleaned={cleaned} "
                        f"alerts={len(alert)} watermark_samples="
                        f"{sum(watermark_samples.values())} "
                        f"snapshots={sum(snapshots.values())}"
                    )
                )
            finally:
                release_lease(instance_id)
                close_old_connections()
            return

        if not self._wait_for_leadership(
            config, stop_event, instance_id, hostname, pid
        ):
            return

        watchers = []
        threads: list[threading.Thread] = []
        try:
            if not options["no_watch"]:
                if not enabled_clusters:
                    logger.warning("Kubernetes watch skipped: no enabled clusters")
                else:
                    for cluster in enabled_clusters:
                        try:
                            cluster_kube_client(cluster)
                        except Exception as exc:  # noqa: BLE001 - isolate clusters
                            logger.error(
                                "Cluster %s client setup failed: %s",
                                cluster.name,
                                exc,
                            )
                            Cluster.objects.filter(pk=cluster.pk).update(
                                last_error=str(exc)[:2000]
                            )
                    watchers = start_watchers(
                        config,
                        stop_event,
                        enabled_clusters,
                    )
                    logger.info(
                        "Kubernetes watchers started for %s enabled clusters",
                        len(enabled_clusters),
                    )
            else:
                logger.warning("Kubernetes watch disabled (--no-watch)")

            reset_stale_collections()
            if not options["no_sampler"]:
                threads.append(
                    self._loop_thread(
                        "running-sampler",
                        stop_event,
                        lambda: sample_running_pods(config),
                        config.running_sample_interval_seconds,
                    )
                )
            if not options["no_collector"]:
                threads.append(
                    self._loop_thread(
                        "finished-collector",
                        stop_event,
                        lambda: process_due_collections(config),
                        15,
                    )
                )
            if not options["no_cleanup"]:
                threads.append(
                    self._loop_thread(
                        "retention-cleanup",
                        stop_event,
                        lambda: cleanup_retention(config),
                        config.cleanup_interval_seconds,
                    )
                )
            if not options["no_alerts"]:
                threads.append(
                    self._loop_thread(
                        "watermark-alert",
                        stop_event,
                        lambda: check_all_cluster_alerts(config),
                        config.watermark_alert_interval_seconds,
                    )
                )
            if not options["no_watermark_sampler"]:
                # Tick frequently and let each cluster's DB interval decide
                # whether a sample is due. The minimum interval is 60s.
                threads.append(
                    self._loop_thread(
                        "watermark-sampler",
                        stop_event,
                        lambda: sample_due_watermark_snapshots(config),
                        15,
                    )
                )
            if (
                not options["no_snapshots"]
                and config.watermark_snapshot_enabled
            ):
                threads.append(
                    self._loop_thread(
                        "watermark-snapshot",
                        stop_event,
                        lambda: ensure_watermark_snapshots(config),
                        config.watermark_snapshot_check_interval_seconds,
                    )
                )

            self.stdout.write(
                self.style.SUCCESS(
                    f"CI Pod agent is running as leader instance={instance_id}. "
                    "Press Ctrl+C to stop."
                )
            )
            last_renew = time.monotonic()
            while not stop_event.is_set():
                stop_event.wait(5)
                if stop_event.is_set():
                    break
                if (
                    time.monotonic() - last_renew
                    >= config.agent_heartbeat_interval_seconds
                ):
                    if not renew_lease(config, instance_id):
                        logger.error(
                            "Agent leader lease lost; stopping instance %s",
                            instance_id,
                        )
                        stop_event.set()
                        break
                    last_renew = time.monotonic()
                for watcher in watchers:
                    if not watcher.is_alive() and not stop_event.is_set():
                        logger.error("Watcher thread died: %s", watcher.name)
                        stop_event.set()
                        break
        except KeyboardInterrupt:
            stop_event.set()
        finally:
            stop_event.set()
            for thread in threads:
                thread.join(timeout=5)
            release_lease(instance_id)
            close_old_connections()
            self.stdout.write(self.style.NOTICE("CI Pod agent stopped."))

    def _wait_for_leadership(
        self,
        config,
        stop_event: threading.Event,
        instance_id: str,
        hostname: str,
        pid: int,
    ) -> bool:
        while not stop_event.is_set():
            if acquire_lease(
                config,
                instance_id=instance_id,
                hostname=hostname,
                pid=pid,
            ):
                logger.info(
                    "Agent acquired leader lease: instance=%s host=%s pid=%s",
                    instance_id,
                    hostname,
                    pid,
                )
                return True
            logger.warning(
                "Agent %s is standby; leader lease is held by another instance. Retrying in %ss",
                instance_id,
                config.agent_leader_retry_seconds,
            )
            stop_event.wait(config.agent_leader_retry_seconds)
        return False

    @staticmethod
    def _install_signal_handlers(stop_event: threading.Event) -> None:
        def _stop(signum, frame):
            logger.info("Received signal %s, stopping agent", signum)
            stop_event.set()

        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is None:
                continue
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):
                pass

    @staticmethod
    def _tables_ready() -> bool:
        tables = set(connection.introspection.table_names())
        return REQUIRED_TABLES.issubset(tables)

    def _loop_thread(self, name, stop_event, fn, interval):
        def run():
            while not stop_event.is_set():
                close_old_connections()
                try:
                    fn()
                except Exception:
                    logger.exception("%s loop failed", name)
                close_old_connections()
                stop_event.wait(interval)

        thread = threading.Thread(target=run, name=name, daemon=True)
        thread.start()
        return thread
