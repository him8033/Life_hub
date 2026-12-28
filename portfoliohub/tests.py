from django.test import TestCase
from rest_framework.test import APIClient

from account.models import Role, User, UserRole


class PortfolioHubAdminGuardTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.role_admin, _ = Role.objects.get_or_create(
            slug="admin", defaults={"name": "Admin", "is_active": True}
        )
        self.regular_user = User.objects.create_user(
            email="ph_user@example.com",
            password="StrongPassword123!",
            first_name="Portfolio",
            last_name="User",
            tc=True,
        )
        self.role_admin_user = User.objects.create_user(
            email="ph_role_admin@example.com",
            password="StrongPassword123!",
            first_name="Portfolio",
            last_name="Admin",
            tc=True,
        )
        UserRole.objects.get_or_create(user=self.role_admin_user, role=self.role_admin)

    def test_portfoliohub_admin_guard_uses_user_is_admin(self):
        # Standard user is blocked with 403 (not AttributeError)
        self.client.force_authenticate(user=self.regular_user)
        res = self.client.post(
            "/api/v1/portfoliohub/master-languages/",
            {"name": "Hindi", "code": "hi"},
            format="json",
        )
        self.assertEqual(res.status_code, 403)

        # Role-based admin passes permission check cleanly
        self.client.force_authenticate(user=self.role_admin_user)
        res_admin = self.client.post(
            "/api/v1/portfoliohub/master-languages/",
            {"name": "Hindi", "code": "hi"},
            format="json",
        )
        self.assertIn(res_admin.status_code, (200, 201))
