"""Webhook URL validation with an explicit SSRF policy."""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


def _blocked_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global


def validate_webhook_url(
    url: str,
    *,
    allowed_hosts: tuple[str, ...] | list[str] = (),
    allow_private: bool = False,
    resolve: bool = False,
) -> tuple[bool, str]:
    """Validate scheme/host and optionally resolve DNS for SSRF prevention.

    Policy:
    - http/https only, no URL credentials.
    - If allowed_hosts is non-empty, the hostname must be explicitly listed.
    - Explicitly allowed hosts may resolve to private addresses.
    - Otherwise private, loopback, link-local, reserved and non-global addresses
      are rejected. DNS is resolved again immediately before the request.
    - Redirects must be disabled by the caller.
    """
    value = (url or "").strip()
    if not value:
        return False, "Webhook URL 为空。"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False, "Webhook URL 必须是 http/https 地址。"
    if parsed.username or parsed.password:
        return False, "Webhook URL 不允许包含用户名或密码。"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False, "Webhook URL 端口不合法。"
    host = parsed.hostname.rstrip(".").lower()
    if not host:
        return False, "Webhook URL 缺少主机名。"
    if allowed_hosts and host not in {item.rstrip(".").lower() for item in allowed_hosts}:
        return False, f"Webhook 主机 {host} 不在允许列表中。"
    trusted = bool(allowed_hosts) and host in {
        item.rstrip(".").lower() for item in allowed_hosts
    }

    if not resolve:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if host == "localhost" or host.endswith(".localhost"):
                if not (trusted or allow_private):
                    return False, "Webhook 不允许指向 localhost。"
        else:
            if _blocked_ip(host) and not (trusted or allow_private):
                return False, "Webhook 不允许指向内网、回环或保留地址。"
        return True, ""

    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        }
    except OSError:
        return False, f"无法解析 Webhook 主机 {host}。"
    if not addresses:
        return False, f"无法解析 Webhook 主机 {host}。"
    if not (trusted or allow_private):
        blocked = [address for address in addresses if _blocked_ip(address)]
        if blocked:
            return False, "Webhook 解析到了内网、回环或保留地址。"
    return True, ""
