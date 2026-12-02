from __future__ import annotations

import os
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from .config import load_config
from .agent_health import acquire_lease, get_agent_status, release_lease, renew_lease
from .models import Cluster


class AuthenticationTests(TestCase):
    def setUp(self):
        self.cluster = Cluster.objects.create(name="cluster-a")
        self.user = User.objects.create_user("alice", password="s3cret")
        self.profile = self.user.profile
        self.profile.can_view_dashboard = True
        self.profile.must_change_password = False
        self.profile.save()

    def test_unauthenticated_page_redirects_and_api_returns_401(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.json()["success"])

        self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_login_and_logout(self):
        response = self.client.post(
            "/login/",
            {"username": "alice", "password": "s3cret"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        self.assertEqual(self.client.get("/").status_code, 200)

        response = self.client.post("/logout/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_login_rejects_wrong_password(self):
        response = self.client.post(
            "/login/",
            {"username": "alice", "password": "wrong"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "用户名或密码不正确")

    def test_must_change_password_blocks_pages_and_apis(self):
        self.profile.must_change_password = True
        self.profile.save(update_fields=["must_change_password"])
        self.client.force_login(self.user)

        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/password/change/", response["Location"])

        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["error"]["code"],
            "password_change_required",
        )

    def test_password_change_clears_forced_flag(self):
        self.profile.must_change_password = True
        self.profile.save(update_fields=["must_change_password"])
        self.client.force_login(self.user)
        response = self.client.post(
            "/password/change/",
            {
                "old_password": "s3cret",
                "new_password1": "new-s3cret",
                "new_password2": "new-s3cret",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.must_change_password)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_permissions_are_enforced(self):
        self.profile.can_view_dashboard = False
        self.profile.can_manage_categories = False
        self.profile.can_view_watermark = False
        self.profile.save()
        self.client.force_login(self.user)

        self.assertEqual(self.client.get("/").status_code, 403)
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 403)

        response = self.client.post(
            "/api/categories",
            data='{"name": "no-permission"}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "forbidden")

    def test_user_cannot_access_unassigned_cluster(self):
        other = Cluster.objects.create(name="cluster-b")
        self.profile.can_view_watermark = True
        self.profile.allowed_clusters.set([self.cluster])
        self.profile.save()
        self.client.force_login(self.user)

        response = self.client.get(
            f"/api/cluster_watermark?cluster_id={other.id}&date=2026-11-30"
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(response.json()["success"])

    @patch("pods.views.get_pod_summary")
    def test_summary_api_only_passes_allowed_clusters(self, summary):
        other = Cluster.objects.create(name="cluster-b")
        self.profile.allowed_clusters.set([self.cluster])
        self.profile.save()
        self.client.force_login(self.user)
        summary.return_value = {
            "counts": {"total": 0},
            "categories": [],
            "range": {"start": 1, "end": 2},
            "warnings": [],
            "clusters": [],
        }
        response = self.client.get("/api/pod_summary?start=1&end=2")
        self.assertEqual(response.status_code, 200)
        args, kwargs = summary.call_args
        self.assertEqual(kwargs["clusters"], [self.cluster])
        self.assertNotIn(other, kwargs["clusters"])

class AdminPagesTests(TestCase):
    def setUp(self):
        self.cluster, _ = Cluster.objects.get_or_create(
            name="default",
            defaults={"auth_mode": "in_cluster"},
        )
        self.admin = User.objects.create_superuser("root", "", "root-pass")
        self.client.force_login(self.admin)

    def test_admin_pages_render(self):
        self.assertEqual(self.client.get("/manage/users/").status_code, 200)
        self.assertEqual(self.client.get("/manage/clusters/").status_code, 200)

    def test_only_one_default_cluster_can_be_checked(self):
        response = self.client.post(
            "/manage/clusters/",
            {
                "action": "create",
                "name": "cluster-default-a",
                "auth_mode": "in_cluster",
                "enabled": "1",
                "is_default": "1",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        first = Cluster.objects.get(name="cluster-default-a")
        self.assertTrue(first.is_default)

        response = self.client.post(
            "/manage/clusters/",
            {
                "action": "create",
                "name": "cluster-default-b",
                "auth_mode": "in_cluster",
                "enabled": "1",
                "is_default": "1",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        first.refresh_from_db()
        second = Cluster.objects.get(name="cluster-default-b")
        self.assertFalse(first.is_default)
        self.assertTrue(second.is_default)
        self.assertEqual(
            Cluster.objects.filter(is_default=True).count(), 1
        )

    def test_cluster_admin_page_has_no_pipeline_label_fields(self):
        response = self.client.get("/manage/clusters/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="label_selector"')
        self.assertNotContains(response, 'name="pipeline_label"')
        self.assertNotContains(response, 'name="build_id_label"')

    def test_non_superuser_cannot_open_admin_pages(self):
        user = User.objects.create_user("bob", password="bob-pass")
        self.client.force_login(user)
        self.assertEqual(self.client.get("/manage/users/").status_code, 403)
        self.assertEqual(self.client.get("/manage/clusters/").status_code, 403)

    def test_cluster_token_is_encrypted_and_not_rendered(self):
        response = self.client.post(
            "/manage/clusters/",
            {
                "action": "create",
                "name": "remote-prod",
                "auth_mode": "token",
                "api_server": "https://10.0.0.10:6443",
                "bearer_token": "super-secret-token",
                "verify_ssl": "1",
                "enabled": "1",
                "namespaces": "ci-build,ci-test",
                "prometheus_url": "https://prometheus.example",
                "prometheus_cluster_label": "cluster",
                "prometheus_cluster_value": "prod",
                "prometheus_username": "prom-user",
                "prometheus_password": "prom-secret-pass",
                "label_selector": "env=ci-build",
                "pipeline_label": "pipeline",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        cluster = Cluster.objects.get(name="remote-prod")
        self.assertTrue(cluster.has_token)
        self.assertEqual(cluster.get_token(), "super-secret-token")
        self.assertEqual(cluster.prometheus_username, "prom-user")
        self.assertEqual(
            cluster.get_prometheus_password(), "prom-secret-pass"
        )
        self.assertNotIn(b"super-secret-token", response.content)
        self.assertNotIn(b"prom-secret-pass", response.content)
        self.assertEqual(cluster.namespaces, ["ci-build", "ci-test"])

    def test_create_user_with_permissions_and_clusters(self):
        response = self.client.post(
            "/manage/users/",
            {
                "action": "create",
                "username": "builder",
                "password": "builder-pass",
                "can_view_dashboard": "on",
                "can_view_watermark": "on",
                "allowed_clusters": [str(self.cluster.id)],
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        user = User.objects.get(username="builder")
        self.assertTrue(user.profile.can_view_dashboard)
        self.assertTrue(user.profile.can_view_watermark)
        self.assertFalse(user.profile.can_manage_categories)
        self.assertTrue(user.profile.must_change_password)
        self.assertEqual(list(user.profile.allowed_clusters.all()), [self.cluster])


class AgentLeaseTests(TestCase):
    def setUp(self):
        self.config = load_config()

    def test_lease_is_exclusive_and_renewable(self):
        acquired = acquire_lease(
            self.config, instance_id="agent-a", hostname="host-a", pid=1
        )
        self.assertTrue(acquired)
        second = acquire_lease(
            self.config, instance_id="agent-b", hostname="host-b", pid=2
        )
        self.assertFalse(second)

        status = get_agent_status()
        self.assertTrue(status["online"])
        self.assertEqual(status["instance_id"], "agent-a")

        self.assertTrue(renew_lease(self.config, "agent-a"))
        self.assertFalse(renew_lease(self.config, "agent-b"))

        release_lease("agent-a")
        self.assertFalse(get_agent_status()["online"])
        self.assertTrue(
            acquire_lease(self.config, instance_id="agent-b", hostname="host-b", pid=2)
        )

    def test_expired_lease_can_be_taken_over(self):
        acquire_lease(self.config, instance_id="agent-a", hostname="host-a", pid=1)
        from .models import AgentLease
        from django.utils import timezone
        from datetime import timedelta

        AgentLease.objects.filter(singleton_id=1).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertFalse(get_agent_status()["online"])
        self.assertTrue(
            acquire_lease(self.config, instance_id="agent-b", hostname="host-b", pid=2)
        )
