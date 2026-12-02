"""Encryption for cluster tokens stored in the database."""
from __future__ import annotations

import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

_warned = False


def _fernet() -> Fernet:
    global _warned
    configured = os.environ.get("CLUSTER_CREDENTIAL_KEY", "").strip()
    if configured:
        key = configured.encode("utf-8")
        try:
            return Fernet(key)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "CLUSTER_CREDENTIAL_KEY 必须是 Fernet key（32 字节 URL-safe base64）。"
            ) from exc
    if not _warned:
        logger.warning(
            "CLUSTER_CREDENTIAL_KEY is not set; deriving cluster credential key "
            "from DJANGO_SECRET_KEY. Set a dedicated key in production."
        )
        _warned = True
    digest = hashlib.sha256(str(settings.SECRET_KEY).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise ValueError(
            "无法解密集群凭证，请确认 CLUSTER_CREDENTIAL_KEY 未被更换。"
        ) from exc
