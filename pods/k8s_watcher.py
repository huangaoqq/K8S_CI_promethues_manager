"""Kubernetes API watch: Pod lifecycle, labels and limits.

This module only observes Kubernetes objects. CPU/Memory utilization comes from
Prometheus and is collected by the background agent after a Pod finishes.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import close_old_connections, transaction
from django.utils import timezone as django_timezone
from kubernetes import client as k8s_client
from kubernetes import watch as k8s_watch
from kubernetes.utils.quantity import parse_quantity

from .cluster_runtime import cluster_kube_client, cluster_prometheus_config
from .config import DashboardConfig
from .models import Cluster, PodRecord

logger = logging.getLogger(__name__)

TERMINAL_PHASES = {"Succeeded", "Failed"}
LIFECYCLE_MESSAGE_MAX = 2000

# Higher priority wins when one Pod has several container reasons. It only
# decides which container's reason/message describes the Pod best; it does not
# change classification or request/limit recommendations.
TERMINATION_REASON_PRIORITY = {
    "OOMKilled": 100,
    "Evicted": 90,
    "Error": 80,
    "ContainerCannotRun": 70,
    "CrashLoopBackOff": 60,
    "Completed": 10,
}


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _utcnow() -> datetime:
    return django_timezone.now()


def _quantity(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(parse_quantity(str(value))))
    except (InvalidOperation, ValueError, TypeError):
        return None


def pod_resources_from_spec(
    pod: Any,
) -> tuple[
    float | None,
    int | None,
    float | None,
    int | None,
    list[dict[str, Any]],
]:
    """Sum regular-container requests/limits and build a per-container summary.

    A Pod-level aggregate is only meaningful when every regular container has
    the corresponding value. If one sidecar is unbounded, summing the others
    would understate the real Pod ceiling.
    """
    spec = getattr(pod, "spec", None)
    containers = getattr(spec, "containers", None) or []
    cpu_request_total = Decimal(0)
    memory_request_total = Decimal(0)
    cpu_limit_total = Decimal(0)
    memory_limit_total = Decimal(0)
    has_cpu_request = False
    has_memory_request = False
    has_cpu_limit = False
    has_memory_limit = False
    all_cpu_requested = bool(containers)
    all_memory_requested = bool(containers)
    all_cpu_limited = bool(containers)
    all_memory_limited = bool(containers)
    summary: list[dict[str, Any]] = []

    for container in containers:
        resources = getattr(container, "resources", None)
        limits = (getattr(resources, "limits", None) or {}) if resources else {}
        requests = (getattr(resources, "requests", None) or {}) if resources else {}
        cpu_request = _quantity(requests.get("cpu"))
        memory_request = _quantity(requests.get("memory"))
        cpu_limit = _quantity(limits.get("cpu"))
        memory_limit = _quantity(limits.get("memory"))

        if cpu_request is not None and cpu_request > 0:
            cpu_request_total += cpu_request
            has_cpu_request = True
        else:
            all_cpu_requested = False
        if memory_request is not None and memory_request > 0:
            memory_request_total += memory_request
            has_memory_request = True
        else:
            all_memory_requested = False
        if cpu_limit is not None and cpu_limit > 0:
            cpu_limit_total += cpu_limit
            has_cpu_limit = True
        else:
            all_cpu_limited = False
        if memory_limit is not None and memory_limit > 0:
            memory_limit_total += memory_limit
            has_memory_limit = True
        else:
            all_memory_limited = False

        summary.append(
            {
                "name": getattr(container, "name", ""),
                "image": getattr(container, "image", ""),
                "cpu_limit": str(limits.get("cpu")) if limits.get("cpu") else None,
                "memory_limit": str(limits.get("memory")) if limits.get("memory") else None,
                "cpu_request": str(requests.get("cpu")) if requests.get("cpu") else None,
                "memory_request": str(requests.get("memory")) if requests.get("memory") else None,
            }
        )

    cpu_request = (
        float(cpu_request_total)
        if has_cpu_request and all_cpu_requested and cpu_request_total > 0
        else None
    )
    memory_request = (
        int(memory_request_total)
        if has_memory_request
        and all_memory_requested
        and memory_request_total > 0
        else None
    )
    cpu_limit = (
        float(cpu_limit_total)
        if has_cpu_limit and all_cpu_limited and cpu_limit_total > 0
        else None
    )
    memory_limit = (
        int(memory_limit_total)
        if has_memory_limit and all_memory_limited and memory_limit_total > 0
        else None
    )
    return cpu_request, memory_request, cpu_limit, memory_limit, summary


def _reason_priority(reason: str) -> int:
    if not reason:
        return 0
    return TERMINATION_REASON_PRIORITY.get(reason, 50)


def _pod_scheduled_at(status: Any) -> datetime | None:
    for condition in getattr(status, "conditions", None) or []:
        if str(getattr(condition, "type", "") or "") != "PodScheduled":
            continue
        if str(getattr(condition, "status", "") or "").lower() != "true":
            continue
        return _aware(getattr(condition, "last_transition_time", None))
    return None


def _container_status_entry(container_status: Any) -> dict[str, Any]:
    """Normalize one container status without losing last_state information."""
    state = getattr(container_status, "state", None)
    last_state = getattr(container_status, "last_state", None)
    terminated = getattr(state, "terminated", None) if state else None
    waiting = getattr(state, "waiting", None) if state else None
    running = getattr(state, "running", None) if state else None
    last_terminated = getattr(last_state, "terminated", None) if last_state else None

    current_reason = str(getattr(terminated, "reason", "") or "")
    waiting_reason = str(getattr(waiting, "reason", "") or "")
    last_reason = str(getattr(last_terminated, "reason", "") or "")
    current_message = str(getattr(terminated, "message", "") or "") or str(
        getattr(waiting, "message", "") or ""
    )
    last_message = str(getattr(last_terminated, "message", "") or "")
    exit_code = getattr(terminated, "exit_code", None)
    last_exit_code = getattr(last_terminated, "exit_code", None)

    if terminated is not None:
        state_name = "terminated"
    elif waiting is not None:
        state_name = "waiting"
    elif running is not None:
        state_name = "running"
    else:
        state_name = "unknown"

    return {
        "name": str(getattr(container_status, "name", "") or ""),
        "restart_count": int(getattr(container_status, "restart_count", 0) or 0),
        "state": state_name,
        "reason": current_reason or waiting_reason,
        "exit_code": exit_code if exit_code is not None else last_exit_code,
        "last_reason": last_reason,
        "last_exit_code": last_exit_code,
        "oom_killed": current_reason == "OOMKilled" or last_reason == "OOMKilled",
        "message": current_message or last_message,
        "current_message": current_message,
        "last_message": last_message,
    }


def _lifecycle_from_status(
    status: Any,
    *,
    created_at: datetime,
    finished_at: datetime | None,
    record_status: str,
    now: datetime,
) -> dict[str, Any]:
    """Aggregate Pod lifecycle fields from ``pod.status``.

    Values are left as ``None``/``""`` when the Watch payload does not carry
    them. In particular, a re-list after a disconnect must not infer OOM or
    Evicted from a missing termination reason.
    """
    raw_statuses = getattr(status, "container_statuses", None)
    summaries = [
        _container_status_entry(item)
        for item in (raw_statuses or [])
    ]
    pod_reason = str(getattr(status, "reason", "") or "")
    phase = str(getattr(status, "phase", "") or "")
    scheduled_at = _pod_scheduled_at(status)

    candidates: list[tuple[int, str, dict[str, Any] | None]] = []
    for item in summaries:
        if item["reason"]:
            candidates.append(
                (_reason_priority(item["reason"]), item["reason"], item)
            )
    if pod_reason:
        candidates.append((_reason_priority(pod_reason), pod_reason, None))
    if not candidates and phase == "Succeeded":
        candidates.append((_reason_priority("Completed"), "Completed", None))

    termination_reason = ""
    chosen: dict[str, Any] | None = None
    if candidates:
        _, termination_reason, chosen = max(
            candidates, key=lambda item: item[0]
        )

    last_candidates = [
        (_reason_priority(item["last_reason"]), item["last_reason"], item)
        for item in summaries
        if item["last_reason"]
    ]
    last_termination_reason = ""
    last_chosen: dict[str, Any] | None = None
    if last_candidates:
        _, last_termination_reason, last_chosen = max(
            last_candidates, key=lambda item: item[0]
        )

    termination_message = ""
    exit_code = None
    if chosen is not None:
        termination_message = chosen["current_message"] or chosen["last_message"]
        exit_code = chosen["exit_code"]
    if not termination_message and last_chosen is not None:
        termination_message = last_chosen["last_message"]
    if not termination_message:
        # Evicted/NodeLost messages often live on pod.status.message rather
        # than on a terminated container.
        termination_message = str(getattr(status, "message", "") or "")
    if exit_code is None and last_chosen is not None:
        exit_code = last_chosen["last_exit_code"]

    if scheduled_at is not None:
        pending_seconds = max(
            0.0, (scheduled_at - created_at).total_seconds()
        )
    elif record_status == PodRecord.STATUS_FINISHED:
        # The Pod never reached PodScheduled. Use its terminal time so the
        # unscheduled waiting time is still visible.
        end = finished_at or now
        pending_seconds = max(0.0, (end - created_at).total_seconds())
    else:
        pending_seconds = None

    return {
        "scheduled_at": scheduled_at,
        "pending_seconds": pending_seconds,
        "termination_reason": termination_reason[:64],
        "termination_message": termination_message[:LIFECYCLE_MESSAGE_MAX],
        "exit_code": exit_code,
        "restart_count": (
            sum(item["restart_count"] for item in summaries)
            if raw_statuses is not None
            else None
        ),
        "oom_killed": (
            any(item["oom_killed"] for item in summaries)
            if raw_statuses is not None
            else None
        ),
        "evicted": pod_reason == "Evicted",
        "last_termination_reason": last_termination_reason[:64],
        "container_status_summary": summaries,
    }


def parse_pod_object(
    pod: Any,
    config: DashboardConfig,
    *,
    event_type: str = "MODIFIED",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Convert a V1Pod into normalized fields without touching the DB."""
    metadata = getattr(pod, "metadata", None)
    if metadata is None:
        return None
    uid = str(getattr(metadata, "uid", "") or "")
    name = str(getattr(metadata, "name", "") or "")
    namespace = str(getattr(metadata, "namespace", "") or "")
    if not uid or not name or not namespace:
        return None

    now = now or _utcnow()
    labels = dict(getattr(metadata, "labels", None) or {})
    pipeline = str(labels.get(config.k8s_pipeline_label, "") or "")
    build_id = str(labels.get(config.k8s_build_id_label, "") or "")
    if not build_id:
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
    build_id = build_id[:256]
    node_name = str(getattr(getattr(pod, "spec", None), "node_name", "") or "")
    created_at = _aware(getattr(metadata, "creation_timestamp", None)) or now
    deletion_timestamp = _aware(getattr(metadata, "deletion_timestamp", None))

    status = getattr(pod, "status", None)
    phase = str(getattr(status, "phase", "") or "")
    started_at = _aware(getattr(status, "start_time", None)) or created_at
    finished_at = _termination_time(status)

    is_terminal = (
        phase in TERMINAL_PHASES
        or event_type.upper() == "DELETED"
    )
    if is_terminal:
        finished_at = finished_at or deletion_timestamp or now
        record_status = PodRecord.STATUS_FINISHED
    else:
        finished_at = None
        record_status = PodRecord.STATUS_RUNNING

    (
        cpu_request,
        memory_request,
        cpu_limit,
        memory_limit,
        containers,
    ) = pod_resources_from_spec(pod)
    lifecycle = _lifecycle_from_status(
        status,
        created_at=created_at,
        finished_at=finished_at,
        record_status=record_status,
        now=now,
    )
    return {
        "uid": uid,
        "namespace": namespace,
        "name": name,
        "pipeline": pipeline,
        "build_id": build_id,
        "node_name": node_name,
        "labels": labels,
        "container_summary": containers,
        "created_at": created_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "last_seen_at": now,
        "phase": phase,
        "status": record_status,
        "cpu_request_cores": cpu_request,
        "memory_request_bytes": memory_request,
        "cpu_limit_cores": cpu_limit,
        "memory_limit_bytes": memory_limit,
        "deletion_timestamp": deletion_timestamp,
        **lifecycle,
    }


def _termination_time(status: Any) -> datetime | None:
    candidates: list[datetime] = []
    for attr in ("container_statuses", "init_container_statuses"):
        for container_status in getattr(status, attr, None) or []:
            state = getattr(container_status, "state", None)
            terminated = getattr(state, "terminated", None) if state else None
            finished = _aware(getattr(terminated, "finished_at", None)) if terminated else None
            if finished:
                candidates.append(finished)
    return max(candidates) if candidates else None


def apply_pod_event(
    pod: Any,
    config: DashboardConfig,
    cluster: Cluster,
    *,
    event_type: str = "MODIFIED",
) -> PodRecord | None:
    parsed = parse_pod_object(pod, config, event_type=event_type)
    if parsed is None:
        return None

    uid = parsed["uid"]
    with transaction.atomic():
        record = (
            PodRecord.objects.select_for_update()
            .filter(cluster=cluster, uid=uid)
            .first()
        )
        created = record is None
        if record is None:
            record = PodRecord(uid=uid, cluster=cluster)
        was_finished = record.status == PodRecord.STATUS_FINISHED
        incoming_finished = parsed["status"] == PodRecord.STATUS_FINISHED

        # Metadata/spec fields are safe to refresh on every event.
        record.namespace = parsed["namespace"]
        record.name = parsed["name"]
        record.pipeline = parsed["pipeline"]
        record.build_id = parsed["build_id"]
        record.node_name = parsed["node_name"]
        record.labels = parsed["labels"]
        record.container_summary = parsed["container_summary"]
        record.created_at = parsed["created_at"]
        record.started_at = parsed["started_at"]
        record.last_seen_at = parsed["last_seen_at"]
        record.phase = parsed["phase"]
        record.cpu_request_cores = parsed["cpu_request_cores"]
        record.memory_request_bytes = parsed["memory_request_bytes"]
        record.cpu_limit_cores = parsed["cpu_limit_cores"]
        record.memory_limit_bytes = parsed["memory_limit_bytes"]

        # Lifecycle data is merge-only. A Pod that already reached a terminal
        # event must not lose its termination details because a stale,
        # replayed MODIFIED event arrives after a watch reconnect.
        if parsed.get("scheduled_at") and not record.scheduled_at:
            record.scheduled_at = parsed["scheduled_at"]
        if parsed.get("pending_seconds") is not None:
            record.pending_seconds = parsed["pending_seconds"]

        if incoming_finished or not was_finished:
            if parsed.get("termination_reason"):
                record.termination_reason = parsed["termination_reason"]
            if parsed.get("termination_message"):
                record.termination_message = parsed["termination_message"]
            if parsed.get("exit_code") is not None:
                record.exit_code = parsed["exit_code"]
            if parsed.get("last_termination_reason"):
                record.last_termination_reason = parsed["last_termination_reason"]

            restart_count = parsed.get("restart_count")
            if restart_count is not None:
                record.restart_count = (
                    restart_count
                    if record.restart_count is None
                    else max(record.restart_count, restart_count)
                )

            oom_killed = parsed.get("oom_killed")
            if oom_killed is not None:
                record.oom_killed = bool(oom_killed or record.oom_killed)

            evicted = parsed.get("evicted")
            if evicted is not None:
                record.evicted = bool(evicted or record.evicted)

            if parsed.get("container_status_summary"):
                record.container_status_summary = parsed[
                    "container_status_summary"
                ]

        if parsed["status"] == PodRecord.STATUS_FINISHED:
            was_running = record.status != PodRecord.STATUS_FINISHED
            record.status = PodRecord.STATUS_FINISHED
            if not record.finished_at:
                record.finished_at = parsed["finished_at"] or parsed["last_seen_at"]
            if was_running or record.collection_status == PodRecord.COLLECTION_RUNNING:
                # Do not clobber an already collected/error record if duplicate
                # terminal events are received.
                if record.collection_status != PodRecord.COLLECTION_COLLECTED:
                    record.collection_status = PodRecord.COLLECTION_PENDING
                    if not record.next_collection_at:
                        record.next_collection_at = _utcnow() + timedelta(
                            seconds=config.collection_delay_seconds
                        )
        else:
            # Never regress a finished record from a stale MODIFIED event.
            if record.status != PodRecord.STATUS_FINISHED:
                record.status = PodRecord.STATUS_RUNNING
                record.finished_at = None
                if record.collection_status != PodRecord.COLLECTION_COLLECTED:
                    record.collection_status = PodRecord.COLLECTION_RUNNING

        record.save()
        if parsed["status"] == PodRecord.STATUS_FINISHED and (
            created or record.collection_status == PodRecord.COLLECTION_PENDING
        ):
            logger.info(
                "Pod finished: cluster=%s %s/%s uid=%s phase=%s collection=pending",
                cluster.name,
                record.namespace,
                record.name,
                record.uid,
                record.phase,
            )
        return record


def _reconcile_namespace(
    namespace: str | None,
    config: DashboardConfig,
    cluster: Cluster,
    seen_uids: set[str],
) -> None:
    """Finalize DB-running Pods that disappeared from the API during a watch gap."""
    qs = PodRecord.objects.filter(
        cluster=cluster,
        status=PodRecord.STATUS_RUNNING,
    )
    if namespace:
        qs = qs.filter(namespace=namespace)
    if seen_uids:
        qs = qs.exclude(uid__in=seen_uids)
    now = _utcnow()
    for record in qs.iterator():
        if record.uid in seen_uids:
            continue
        record.status = PodRecord.STATUS_FINISHED
        if not record.finished_at:
            record.finished_at = now
        if record.collection_status != PodRecord.COLLECTION_COLLECTED:
            record.collection_status = PodRecord.COLLECTION_PENDING
            if not record.next_collection_at:
                record.next_collection_at = now + timedelta(
                    seconds=config.collection_delay_seconds
                )
        record.save()
        logger.warning(
            "Pod %s/%s in cluster %s disappeared while watch was disconnected; marked finished",
            record.namespace,
            record.name,
            cluster.name,
        )


@dataclass
class WatcherStatus:
    namespace: str
    connected: bool = False
    last_event_at: datetime | None = None
    last_error: str = ""


class PodWatcher(threading.Thread):
    """One watch stream for one namespace, or cluster-wide when None."""

    def __init__(
        self,
        config: DashboardConfig,
        stop_event: threading.Event,
        namespace: str | None,
        cluster: Cluster,
    ) -> None:
        super().__init__(
            name=f"pod-watch-{cluster.name}-{namespace or 'all'}",
            daemon=True,
        )
        self.config = config
        self.stop_event = stop_event
        self.namespace = namespace
        self.cluster = cluster
        self.status = WatcherStatus(namespace=namespace or "")

    def run(self) -> None:
        logger.info(
            "Starting Kubernetes Pod watch cluster=%s namespace=%s selector=%s",
            self.cluster.name,
            self.namespace or "<all>",
            self.config.k8s_label_selector or "<none>",
        )
        while not self.stop_event.is_set():
            close_old_connections()
            try:
                api = cluster_kube_client(self.cluster)
                seen: set[str] = set()
                self._reconcile(api, seen)
                self._watch(api, seen)
            except Exception as exc:
                self.status.connected = False
                self.status.last_error = str(exc)
                Cluster.objects.filter(pk=self.cluster.pk).update(
                    last_error=str(exc)[:2000]
                )
                logger.warning(
                    "Kubernetes watch cluster=%s namespace=%s failed: %s; reconnecting in %ss",
                    self.cluster.name,
                    self.namespace or "<all>",
                    exc,
                    self.config.k8s_reconnect_seconds,
                )
                self.stop_event.wait(self.config.k8s_reconnect_seconds)
        logger.info("Kubernetes Pod watch stopped namespace=%s", self.namespace or "<all>")

    def _list_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "label_selector": self.config.k8s_label_selector or None,
            "timeout_seconds": self.config.k8s_resync_seconds,
        }
        return kwargs

    def _list_pods(self, api: k8s_client.CoreV1Api):
        if self.namespace:
            return api.list_namespaced_pod(namespace=self.namespace, **_non_none(self._list_kwargs()))
        return api.list_pod_for_all_namespaces(**_non_none(self._list_kwargs()))

    def _reconcile(self, api: k8s_client.CoreV1Api, seen: set[str]) -> None:
        response = self._list_pods(api)
        current: set[str] = set()
        for pod in response.items or []:
            uid = str(getattr(getattr(pod, "metadata", None), "uid", "") or "")
            if uid:
                current.add(uid)
            try:
                apply_pod_event(
                    pod,
                    self.config,
                    self.cluster,
                    event_type="LIST",
                )
            except Exception:
                logger.exception("Failed to persist Pod from reconcile list")
        _reconcile_namespace(
            self.namespace,
            self.config,
            self.cluster,
            current,
        )
        seen.clear()
        seen.update(current)
        self.status.connected = True
        self.status.last_error = ""
        Cluster.objects.filter(pk=self.cluster.pk).update(
            last_watch_at=_utcnow(),
            last_error="",
        )

    def _watch(self, api: k8s_client.CoreV1Api, seen: set[str]) -> None:
        watcher = k8s_watch.Watch()
        kwargs: dict[str, Any] = {
            "label_selector": self.config.k8s_label_selector or None,
            "timeout_seconds": self.config.k8s_resync_seconds,
        }
        if self.namespace:
            stream = watcher.stream(
                api.list_namespaced_pod,
                namespace=self.namespace,
                **_non_none(kwargs),
            )
        else:
            stream = watcher.stream(
                api.list_pod_for_all_namespaces,
                **_non_none(kwargs),
            )

        for event in stream:
            if self.stop_event.is_set():
                watcher.stop()
                break
            payload = event.get("object")
            event_type = str(event.get("type", "MODIFIED")).upper()
            if payload is None:
                continue
            uid = str(getattr(getattr(payload, "metadata", None), "uid", "") or "")
            if uid:
                if event_type == "DELETED":
                    seen.discard(uid)
                else:
                    seen.add(uid)
            try:
                apply_pod_event(
                    payload,
                    self.config,
                    self.cluster,
                    event_type=event_type,
                )
                self.status.last_event_at = _utcnow()
            except Exception:
                logger.exception("Failed to persist Kubernetes watch event")
        # Stream ended (timeout/server reconnect): reconcile missed changes.
        self._reconcile(api, seen)


def _non_none(mapping: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in mapping.items() if value is not None}


def start_watchers(
    config: DashboardConfig,
    stop_event: threading.Event,
    clusters,
) -> list[PodWatcher]:
    watchers: list[PodWatcher] = []
    for cluster in clusters:
        cluster_config = cluster_prometheus_config(config, cluster)
        namespaces: list[str | None] = (
            list(cluster_config.k8s_namespaces)
            if cluster_config.k8s_namespaces
            else [None]
        )
        for namespace in namespaces:
            watcher = PodWatcher(
                cluster_config,
                stop_event,
                namespace,
                cluster,
            )
            watcher.start()
            watchers.append(watcher)
    return watchers
