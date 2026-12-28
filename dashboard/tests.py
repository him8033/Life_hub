import json
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from account.models import (
    LoginHistory,
    OTP,
    OTPPurpose,
    Role,
    User,
    UserRole,
    UserSession,
    UserStatus,
)


class DashboardAnalyticsTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.role_admin, _ = Role.objects.get_or_create(
            slug="admin", defaults={"name": "Admin", "is_active": True}
        )
        self.role_user, _ = Role.objects.get_or_create(
            slug="user", defaults={"name": "User", "is_active": True}
        )
        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active", defaults={"name": "Active", "is_active": True}
        )

        self.admin = User.objects.create_superuser(
            email="dash_admin@example.com",
            password="StrongPassword123!",
            first_name="Dash",
            last_name="Admin",
            tc=True,
        )
        self.admin.status = self.active_status
        self.admin.save()

        self.regular_user = User.objects.create_user(
            email="dash_user@example.com",
            password="StrongPassword123!",
            first_name="Regular",
            last_name="User",
            tc=True,
        )
        self.regular_user.status = self.active_status
        self.regular_user.save()

    def test_dashboard_analytics_permissions_and_legacy_account_route_removed(self):
        # Legacy routes under /api/v1/accounts/dashboard/ should no longer exist
        self.client.force_authenticate(user=self.admin)
        legacy_admin = self.client.get("/api/v1/accounts/dashboard/analytics/")
        self.assertEqual(legacy_admin.status_code, 404)
        legacy_my = self.client.get("/api/v1/accounts/dashboard/my-analytics/")
        self.assertEqual(legacy_my.status_code, 404)

        # Unauthenticated rejected on /api/v1/dashboard/analytics/
        self.client.force_authenticate(user=None)
        res_anon = self.client.get("/api/v1/dashboard/analytics/")
        self.assertEqual(res_anon.status_code, 401)

        # Standard user rejected on platform analytics
        self.client.force_authenticate(user=self.regular_user)
        res_user = self.client.get("/api/v1/dashboard/analytics/")
        self.assertEqual(res_user.status_code, 403)

        # User with explicit 'admin' role (even without is_staff) is allowed
        role_admin_user = User.objects.create_user(
            email="role_admin@example.com",
            password="StrongPassword123!",
            first_name="Role",
            last_name="Admin",
            tc=True,
        )
        UserRole.objects.get_or_create(user=role_admin_user, role=self.role_admin)
        self.client.force_authenticate(user=role_admin_user)
        res_role_admin = self.client.get("/api/v1/dashboard/analytics/")
        self.assertEqual(res_role_admin.status_code, 200)

    def test_admin_dashboard_analytics_and_user_my_analytics(self):
        now = timezone.now()
        purpose, _ = OTPPurpose.objects.get_or_create(
            slug="login",
            defaults={
                "name": "Login",
                "expiry_seconds": 300,
                "max_attempts": 3,
                "is_active": True,
            },
        )

        # Seed sessions (1 active, 1 expired, 1 revoked)
        UserSession.objects.create(
            user=self.regular_user,
            session_identifier="dash_s1",
            refresh_token_hash="h1",
            device="desktop",
            browser="Chrome",
            operating_system="Windows",
            expires_at=now + timedelta(days=3),
            is_active=True,
        )
        UserSession.objects.create(
            user=self.regular_user,
            session_identifier="dash_s2",
            refresh_token_hash="h2",
            device="mobile",
            browser="Safari",
            operating_system="iOS",
            expires_at=now - timedelta(days=1),
            is_active=True,
        )
        UserSession.objects.create(
            user=self.admin,
            session_identifier="dash_s3",
            refresh_token_hash="h3",
            device="desktop",
            browser="Firefox",
            operating_system="Linux",
            expires_at=now + timedelta(days=2),
            is_active=False,
            revoked_at=now,
            revoked_reason="logout",
        )

        # Seed logins (2 success for regular_user, 1 failed for admin)
        LoginHistory.objects.create(
            user=self.regular_user,
            login_method="email_password",
            success=True,
            device="desktop",
            browser="Chrome",
            operating_system="Windows",
            ip_address="127.0.0.1",
        )
        LoginHistory.objects.create(
            user=self.regular_user,
            login_method="google",
            success=True,
            device="mobile",
            browser="Safari",
            operating_system="iOS",
            ip_address="127.0.0.2",
        )
        LoginHistory.objects.create(
            user=self.admin,
            login_method="email_password",
            success=False,
            device="desktop",
            browser="Firefox",
            operating_system="Linux",
            ip_address="127.0.0.3",
            failure_reason="Invalid password",
        )

        # Seed OTPs (1 used, 1 expired, 1 pending)
        OTP.objects.create(
            user=self.regular_user,
            purpose=purpose,
            code_hash="c1",
            attempts=1,
            is_used=True,
            used_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        OTP.objects.create(
            user=self.regular_user,
            purpose=purpose,
            code_hash="c2",
            attempts=0,
            is_used=False,
            used_at=None,
            expires_at=now - timedelta(minutes=5),
        )
        OTP.objects.create(
            user=self.admin,
            purpose=purpose,
            code_hash="c3",
            attempts=0,
            is_used=False,
            used_at=None,
            expires_at=now + timedelta(minutes=5),
        )

        # 1. Admin dashboard analytics
        self.client.force_authenticate(user=self.admin)
        res = self.client.get("/api/v1/dashboard/analytics/")
        self.assertEqual(res.status_code, 200, res.content.decode("utf-8"))
        payload = json.loads(res.content.decode("utf-8"))
        self.assertTrue(payload["success"])
        data = payload["data"]

        self.assertEqual(data["overview"]["total_users"], 2)
        self.assertEqual(data["overview"]["new_users_today"], 2)
        self.assertEqual(data["overview"]["total_sessions"], 3)
        self.assertEqual(data["overview"]["active_sessions"], 1)
        self.assertEqual(data["overview"]["total_logins_today"], 3)
        self.assertEqual(data["overview"]["success_logins_today"], 2)
        self.assertEqual(data["overview"]["failed_logins_today"], 1)
        self.assertEqual(len(data["user_growth"]), 30)
        self.assertEqual(len(data["login_activity"]), 14)
        self.assertEqual(
            data["session_status_breakdown"],
            {"active": 1, "expired": 1, "revoked": 1},
        )
        self.assertEqual(data["otp_status_breakdown"]["used"], 1)
        self.assertEqual(data["otp_status_breakdown"]["expired"], 1)
        self.assertEqual(data["otp_status_breakdown"]["pending"], 1)
        self.assertEqual(data["top_users_by_logins"][0]["email"], "dash_user@example.com")
        self.assertEqual(data["top_users_by_logins"][0]["login_count"], 2)
        self.assertIn("os_breakdown", data)
        self.assertIn("recent_logins", data)
        self.assertIn("modules_summary", data)

        # 2. Regular user personal analytics (scoped strictly to regular_user)
        self.client.force_authenticate(user=self.regular_user)
        res_my = self.client.get("/api/v1/dashboard/my-analytics/")
        self.assertEqual(res_my.status_code, 200)
        my_data = json.loads(res_my.content.decode("utf-8"))["data"]
        self.assertEqual(my_data["overview"]["email"], "dash_user@example.com")
        self.assertEqual(my_data["overview"]["active_sessions"], 1)
        self.assertEqual(my_data["overview"]["total_sessions"], 2)
        self.assertEqual(my_data["overview"]["total_logins"], 2)
        self.assertEqual(len(my_data["login_activity"]), 14)
