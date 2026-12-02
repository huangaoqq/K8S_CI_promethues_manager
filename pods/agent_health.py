"""DB-backed leader lease and heartbeat for the singleton Agent."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import OperationalError, transaction
from django.utils import timezone

from .config import DashboardConfig
from .models import AgentLease

logger = logging.getLogger(__name__)


def acquire_lease(
    config: DashboardConfig,
    *,
    instance_id: str,
    hostname: str,
    pid: int,
) -> bool:
    now = timezone.now()
    try:
        with transaction.atomic():
            AgentLease.objects.get_or_create(singleton_id=1)
            lease = AgentLease.objects.select_for_update().get(singleton_id=1)
            if (
                lease.instance_id
                and lease.instance_id != instance_id
                and lease.expires_at
                and lease.expires_at > now
            ):
                return False
            if lease.instance_id != instance_id:
                lease.acquired_at = now
            lease.instance_id = instance_id
            lease.hostname = hostname
            lease.pid = pid
            lease.heartbeat_at = now
            lease.expires_at = now + timedelta(seconds=config.agent_lease_seconds)
            lease.save()
            return True
    except OperationalError as exc:
        logger.warning("Agent lease acquire failed (database busy): %s", exc)
        return False


def renew_lease(config: DashboardConfig, instance_id: str) -> bool:
    now = timezone.now()
    updated = AgentLease.objects.filter(
        singleton_id=1,
        instance_id=instance_id,
        expires_at__gt=now,
    ).update(
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=config.agent_lease_seconds),
        updated_at=now,
    )
    return updated == 1


def release_lease(instance_id: str) -> None:
    now = timezone.now()
    AgentLease.objects.filter(
        singleton_id=1,
        instance_id=instance_id,
    ).update(expires_at=now, heartbeat_at=now, updated_at=now)


def get_agent_status() -> dict:
    lease = AgentLease.objects.filter(singleton_id=1).first()
    now = timezone.now()
    if lease is None or lease.expires_at is None:
        return {
            "online": False,
            "instance_id": None,
            "hostname": None,
            "last_heartbeat_at": None,
            "last_heartbeat_iso": None,
            "age_seconds": None,
            "expires_in_seconds": None,
        }
    online = lease.expires_at > now
    age = (
        max(0, int((now - lease.heartbeat_at).total_seconds()))
        if lease.heartbeat_at
        else None
    )
    expires_in = int((lease.expires_at - now).total_seconds())
    return {
        "online": online,
        "instance_id": lease.instance_id or None,
        "hostname": lease.hostname or None,
        "last_heartbeat_at": int(lease.heartbeat_at.timestamp()) if lease.heartbeat_at else None,
        "last_heartbeat_iso": lease.heartbeat_at.isoformat() if lease.heartbeat_at else None,
        "age_seconds": age,
        "expires_in_seconds": expires_in if online else 0,
    }
