"""Runtime clients and per-cluster Prometheus configuration."""
from __future__ import annotations

import json
from dataclasses import replace

from kubernetes import client as k8s_client
from kubernetes import config as k8s_config

from .config import DashboardConfig
from .models import Cluster


def cluster_prometheus_config(
    base_config: DashboardConfig,
    cluster: Cluster,
) -> DashboardConfig:
    url = (cluster.prometheus_url or "").strip().rstrip("/") or base_config.prometheus_url
    extra = ""
    label = (cluster.prometheus_cluster_label or "").strip()
    value = (cluster.prometheus_cluster_value or "").strip()
    if label and value:
        extra = f"{label}={json.dumps(value, ensure_ascii=False)}"
    namespaces = tuple(
        str(item).strip()
        for item in (cluster.namespaces or [])
        if str(item).strip()
    )
    prometheus_username = (
        (cluster.prometheus_username or "").strip()
        or base_config.prometheus_username
    )
    prometheus_password = (
        cluster.get_prometheus_password()
        if cluster.has_prometheus_password
        else base_config.prometheus_password
    )
    return replace(
        base_config,
        prometheus_url=url,
        prometheus_username=prometheus_username,
        prometheus_password=prometheus_password,
        prometheus_extra_matcher=extra,
        k8s_namespaces=namespaces,
        k8s_label_selector=(cluster.label_selector or "").strip(),
        k8s_pipeline_label=(
            (cluster.pipeline_label or "").strip()
            or base_config.k8s_pipeline_label
        ),
        k8s_build_id_label=(
            (cluster.build_id_label or "").strip()
            or base_config.k8s_build_id_label
        ),
    )


def cluster_kube_client(cluster: Cluster) -> k8s_client.CoreV1Api:
    if cluster.auth_mode == Cluster.AUTH_IN_CLUSTER:
        try:
            k8s_config.load_incluster_config()
        except Exception as exc:
            raise RuntimeError(
                f"加载集群 {cluster.name} 的 in-cluster 配置失败：{exc}"
            ) from exc
        return k8s_client.CoreV1Api()

    token = cluster.get_token()
    if not cluster.api_server or not token:
        raise RuntimeError(
            f"集群 {cluster.name} 缺少 API Server 地址或 Bearer Token。"
        )
    configuration = k8s_client.Configuration()
    configuration.host = cluster.api_server.rstrip("/")
    configuration.api_key["authorization"] = f"Bearer {token}"
    configuration.verify_ssl = cluster.verify_ssl
    if not cluster.verify_ssl:
        # kube client accepts this flag via the urllib3 pool; the configuration
        # attribute is intentionally explicit for private/self-signed clusters.
        configuration.assert_hostname = False
    api_client = k8s_client.ApiClient(configuration)
    return k8s_client.CoreV1Api(api_client)
