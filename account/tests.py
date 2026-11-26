from django.test import TestCase
from unittest.mock import patch
from rest_framework.test import APIClient
from account.models import User, OTP, OTPPurpose, UserStatus, Role, Permission, RolePermission, UserRole, EmailTemplate
from account.services.email_service import EmailService
from account.services.otp_service import OTPService
from account.services.otp_service import OTPService
from account.services.auth_service import AuthService
from account.serializers.user import (
    PasswordForgotSerializer,
    OTPVerificationSerializer,
    PasswordResetSerializer,
    UserRegistrationSerializer,
    UserLoginSerializer,
)


class OTPVerificationTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="test_user@example.com",
            password="StrongPassword123!",
            first_name="Test",
            last_name="User"
        )
        self.purpose, _ = OTPPurpose.objects.get_or_create(
            slug="forgot_password",
            defaults={
                "name": "Forgot Password",
                "description": "Password reset OTP",
                "expiry_seconds": 900,
                "max_attempts": 3,
                "resend_cooldown_seconds": 60,
                "is_active": True,
            }
        )

    @patch("account.models.otp.OTP.generate_code", return_value="654321")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_otp_incorrect_first_attempt_then_correct_second_attempt(self, mock_email, mock_code):
        # 1. Request forgot password OTP
        s1 = PasswordForgotSerializer(data={"email": self.user.email})
        self.assertTrue(s1.is_valid(), s1.errors)
        reset_token = s1.validated_data.get("reset_token")
        self.assertTrue(bool(reset_token))

        # Retrieve generated OTP record
        otp = OTP.objects.filter(user=self.user, purpose=self.purpose, is_used=False).order_by("-created_at").first()
        self.assertIsNotNone(otp)

        real_code = "654321"

        # 2. First attempt with incorrect OTP
        wrong_code = "000000" if real_code != "000000" else "111111"
        v1 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": wrong_code,
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertFalse(v1.is_valid())
        self.assertIn("non_field_errors", v1.errors)
        err_msg = str(v1.errors["non_field_errors"][0])
        self.assertIn("2 attempts remaining", err_msg)

        # Verify OTP is not consumed
        otp.refresh_from_db()
        self.assertFalse(otp.is_used)
        self.assertEqual(otp.attempts, 1)

        # 3. Second attempt with correct OTP
        v2 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": real_code,
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertTrue(v2.is_valid(), v2.errors)
        self.assertTrue(bool(v2.validated_data.get("confirm_token")))

        # Verify OTP is now marked as used
        otp.refresh_from_db()
        self.assertTrue(otp.is_used)
        self.assertEqual(otp.attempts, 2)

    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_otp_lockout_after_max_attempts(self, mock_email):
        # Request forgot password OTP
        s = PasswordForgotSerializer(data={"email": self.user.email})
        self.assertTrue(s.is_valid(), s.errors)
        reset_token = s.validated_data.get("reset_token")

        otp = OTP.objects.filter(user=self.user, purpose=self.purpose, is_used=False).order_by("-created_at").first()

        # 1st wrong attempt
        v1 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": "000000",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertFalse(v1.is_valid())
        self.assertIn("2 attempts remaining", str(v1.errors["non_field_errors"][0]))

        # 2nd wrong attempt
        v2 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": "000000",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertFalse(v2.is_valid())
        self.assertIn("1 attempt remaining", str(v2.errors["non_field_errors"][0]))

        # 3rd wrong attempt -> Lockout
        v3 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": "000000",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertFalse(v3.is_valid())
        self.assertIn("Maximum verification attempts exceeded", str(v3.errors["non_field_errors"][0]))

        otp.refresh_from_db()
        self.assertTrue(otp.is_used)
        self.assertEqual(otp.attempts, 3)


class PasswordResetReplayProtectionTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="replay_test@example.com",
            password="InitialPassword123!",
            first_name="Replay",
            last_name="Test"
        )
        self.purpose, _ = OTPPurpose.objects.get_or_create(
            slug="forgot_password",
            defaults={
                "name": "Forgot Password",
                "description": "Password reset OTP",
                "expiry_seconds": 900,
                "max_attempts": 3,
                "resend_cooldown_seconds": 60,
                "is_active": True,
            }
        )

    @patch("account.models.otp.OTP.generate_code", return_value="123456")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_reset_token_cannot_be_reused_after_otp_verification(self, mock_email, mock_code):
        # 1. Request forgot password
        s = PasswordForgotSerializer(data={"email": self.user.email})
        self.assertTrue(s.is_valid())
        reset_token = s.validated_data["reset_token"]

        # 2. Verify OTP once
        v1 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": "123456",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertTrue(v1.is_valid(), v1.errors)
        confirm_token = v1.validated_data["confirm_token"]
        self.assertTrue(bool(confirm_token))

        # 3. Attempt to use the same reset_token again (Replay attack on reset_token)
        v2 = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": "123456",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertFalse(v2.is_valid())
        err = str(v2.errors["non_field_errors"][0])
        self.assertIn("Invalid or expired token", err)

    @patch("account.models.otp.OTP.generate_code", return_value="123456")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_confirm_token_cannot_be_reused_after_password_reset(self, mock_email, mock_code):
        # 1. Request forgot password and verify OTP
        s = PasswordForgotSerializer(data={"email": self.user.email})
        self.assertTrue(s.is_valid())
        reset_token = s.validated_data["reset_token"]

        v = OTPVerificationSerializer(data={
            "email": self.user.email,
            "otp_code": "123456",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        })
        self.assertTrue(v.is_valid(), v.errors)
        confirm_token = v.validated_data["confirm_token"]

        # 2. Reset password using confirm_token
        r1 = PasswordResetSerializer(data={
            "email": self.user.email,
            "confirm_token": confirm_token,
            "password": "NewSecretPassword123!",
            "password2": "NewSecretPassword123!",
        })
        self.assertTrue(r1.is_valid(), r1.errors)
        r1.save()

        # Check password actually changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewSecretPassword123!"))

        # 3. Replay attack: attempt to use the same confirm_token again
        r2 = PasswordResetSerializer(data={
            "email": self.user.email,
            "confirm_token": confirm_token,
            "password": "AttackerPassword123!",
            "password2": "AttackerPassword123!",
        })
        self.assertFalse(r2.is_valid())
        err = str(r2.errors["non_field_errors"][0])
        self.assertIn("Invalid or expired token", err)

        # Confirm password remains unchanged by the replayed attempt
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password("AttackerPassword123!"))
        self.assertTrue(self.user.check_password("NewSecretPassword123!"))


class EmailVerificationAndLoginTestCase(TestCase):
    def setUp(self):
        # Create necessary statuses and roles
        self.pending_status, _ = UserStatus.objects.get_or_create(
            slug="pending",
            defaults={"name": "Pending", "description": "Pending activation", "is_active": True}
        )
        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active",
            defaults={"name": "Active", "description": "Active account", "is_active": True}
        )
        self.user_role, _ = Role.objects.get_or_create(
            slug="user",
            defaults={"name": "User", "description": "Standard user", "is_active": True}
        )
        self.purpose, _ = OTPPurpose.objects.get_or_create(
            slug="email_verification",
            defaults={
                "name": "Email Verification",
                "description": "Email verification OTP",
                "expiry_seconds": 900,
                "max_attempts": 3,
                "resend_cooldown_seconds": 60,
                "is_active": True,
            }
        )

    @patch("account.models.otp.OTP.generate_code", return_value="987654")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_unverified_user_cannot_login_until_email_verified(self, mock_email, mock_code):
        # 1. Register a new user
        reg_serializer = UserRegistrationSerializer(data={
            "email": "newuser@example.com",
            "first_name": "New",
            "last_name": "User",
            "password": "StrongPassword123!",
            "password2": "StrongPassword123!",
            "tc": True,
        })
        self.assertTrue(reg_serializer.is_valid(), reg_serializer.errors)
        result = reg_serializer.save()
        self.assertEqual(result["status"], "pending")
        self.assertFalse(result["email_verified"])

        # 2. Attempt login BEFORE email verification -> MUST FAIL
        login_before = UserLoginSerializer(data={
            "email": "newuser@example.com",
            "password": "StrongPassword123!",
        })
        self.assertFalse(login_before.is_valid())
        self.assertIn("non_field_errors", login_before.errors)
        err = str(login_before.errors["non_field_errors"][0])
        self.assertIn("Please verify your email", err)

        # 3. Verify email with OTP
        v = OTPVerificationSerializer(data={
            "email": "newuser@example.com",
            "otp_code": "987654",
            "purpose": "email_verification",
        })
        self.assertTrue(v.is_valid(), v.errors)
        
        # In OTPVerificationView, on email_verification, it marks user verified and active
        user = v.validated_user
        user.email_verified = True
        user.status = self.active_status
        user.save()

        # 4. Attempt login AFTER email verification -> MUST SUCCEED
        login_after = UserLoginSerializer(data={
            "email": "newuser@example.com",
            "password": "StrongPassword123!",
        })
        self.assertTrue(login_after.is_valid(), login_after.errors)
        self.assertEqual(login_after.validated_user.email, "newuser@example.com")

    @patch("account.models.otp.OTP.generate_code", return_value="112233")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_email_verification_with_empty_or_omitted_reset_token(self, mock_email, mock_code):
        import json
        from rest_framework.test import APIClient
        client = APIClient()

        # 1. Register a new user
        reg_res = client.post("/api/v1/auth/register/", {
            "email": "reg_user@example.com",
            "first_name": "Reg",
            "last_name": "User",
            "password": "StrongPassword123!",
            "password2": "StrongPassword123!",
            "tc": True,
        }, format="json")
        self.assertEqual(reg_res.status_code, 201)

        # 2. Verify with empty string reset_token (as frontend form data previously submitted)
        verify_res = client.post("/api/v1/auth/verify-otp/", {
            "email": "reg_user@example.com",
            "otp_code": "112233",
            "purpose": "email_verification",
            "reset_token": "",
        }, format="json")
        self.assertEqual(verify_res.status_code, 200)
        verify_data = json.loads(verify_res.content.decode("utf-8"))
        self.assertTrue(verify_data["success"])
        self.assertEqual(verify_data["message"], "Email verified successfully")
        self.assertIn("tokens", verify_data["data"])


class TokenRefreshTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="token_user@example.com",
            password="StrongPassword123!",
            first_name="Token",
            last_name="User"
        )

    def test_refresh_token_rotation_succeeds(self):
        from account.services.jwt_service import JWTService
        from rest_framework_simplejwt.settings import api_settings

        # Generate tokens
        tokens = JWTService.generate_tokens(self.user)
        old_refresh = tokens["refresh"]
        self.assertTrue(bool(old_refresh))

        # Rotate tokens with ROTATE_REFRESH_TOKENS=True
        with patch.object(api_settings, "ROTATE_REFRESH_TOKENS", True):
            result = JWTService.refresh_tokens(old_refresh)
            self.assertTrue(result["success"], result.get("error"))
            self.assertIn("access", result)
            self.assertIn("refresh", result)
            self.assertNotEqual(result["refresh"], old_refresh)


class AdminRBACPermissionsTestCase(TestCase):
    def setUp(self):
        from account.models import Role, UserRole, Permission, RolePermission

        self.admin_role, _ = Role.objects.get_or_create(
            slug="admin",
            defaults={"name": "Admin", "description": "Administrator", "is_active": True}
        )
        self.user = User.objects.create_user(
            email="admin_test@example.com",
            password="AdminPassword123!",
            first_name="Admin",
            last_name="Test"
        )
        UserRole.objects.create(user=self.user, role=self.admin_role)

    def test_admin_has_seeded_rbac_permissions(self):
        from account.services.permission_service import PermissionService
        from account.views.user_crud import check_permission

        # Check permission check for user.list and user.view
        err = check_permission(self.user, "user.list")
        self.assertIsNone(err, "admin should have user.list permission")

        err = check_permission(self.user, "user.view")
        self.assertIsNone(err, "admin should have user.view permission")

        err = check_permission(self.user, "user.edit")
        self.assertIsNone(err, "admin should have user.edit permission")

        # Test synonym fallback: user with only user.read can access user.list
        limited_role, _ = Role.objects.get_or_create(
            slug="auditor",
            defaults={"name": "Auditor", "description": "Read only auditor", "is_active": True}
        )
        read_perm, _ = Permission.objects.get_or_create(
            slug="user.read",
            defaults={"name": "Read User", "module": "user", "is_active": True}
        )
        RolePermission.objects.get_or_create(role=limited_role, permission=read_perm)

        auditor = User.objects.create_user(
            email="auditor@example.com",
            password="AuditorPassword123!",
            first_name="Audit",
            last_name="User"
        )
        UserRole.objects.create(user=auditor, role=limited_role)

        auditor_err = check_permission(auditor, "user.list")
        self.assertIsNone(auditor_err, "user with user.read should access user.list via synonym")


class SocialAuthTestCase(TestCase):
    def setUp(self):
        from account.models import SocialProvider
        self.google_provider, _ = SocialProvider.objects.get_or_create(
            slug="google",
            defaults={"name": "Google", "description": "Google OAuth", "is_active": True}
        )
        self.github_provider, _ = SocialProvider.objects.get_or_create(
            slug="github",
            defaults={"name": "GitHub", "description": "GitHub OAuth", "is_active": True}
        )

    def test_social_auth_google_creates_user_and_returns_tokens(self):
        from account.services.social_auth_service import SocialAuthService
        from account.models import User, SocialAccount

        mock_token_info = {
            "sub": "google-uid-12345",
            "email": "google_user@example.com",
            "given_name": "Google",
            "family_name": "Tester",
            "picture": "https://example.com/photo.jpg",
        }

        with patch("requests.get") as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = mock_token_info

            result = SocialAuthService.authenticate_google("dummy-id-token")

            self.assertTrue(result["success"], result.get("error"))
            self.assertIn("tokens", result)
            self.assertIn("user", result)
            self.assertTrue(result.get("is_new_user"))

            # Check User and SocialAccount created
            user = User.objects.get(email="google_user@example.com")
            self.assertTrue(user.email_verified)
            self.assertEqual(user.first_name, "Google")
            self.assertEqual(user.last_name, "Tester")

            social_acc = SocialAccount.objects.get(user=user, provider=self.google_provider)
            self.assertEqual(social_acc.provider_user_id, "google-uid-12345")

    def test_social_auth_view_endpoint(self):
        from rest_framework.test import APIClient
        client = APIClient()

        mock_token_info = {
            "sub": "google-uid-67890",
            "email": "api_google@example.com",
            "given_name": "Api",
            "family_name": "Google",
            "picture": "https://example.com/api.jpg",
        }

        with patch("requests.get") as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = mock_token_info

            resp = client.post(
                "/api/v1/auth/social/login/",
                {"provider": "google", "token": "valid-token"},
                format="json"
            )
            self.assertEqual(resp.status_code, 200, resp.data)
            self.assertIn("data", resp.data)
            self.assertTrue(resp.data["data"]["success"])
            self.assertIn("tokens", resp.data["data"])


class UserProfileAndSocialLinkTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="profile_test@example.com",
            password="StrongPassword123!",
            first_name="Profile",
            last_name="Test"
        )
        self.client.force_authenticate(user=self.user)

    def test_user_profile_id_uses_prf_prefix(self):
        from account.models.user_profile import UserProfile
        profile = UserProfile.objects.create(user=self.user)
        self.assertTrue(profile.profile_id.startswith("prf_"), f"profile_id {profile.profile_id} should start with prf_")

    def test_missing_profile_auto_created_without_500(self):
        from account.models.user_profile import UserProfile
        # Ensure user has no profile
        UserProfile.objects.filter(user=self.user).delete()

        # Call profile endpoint
        resp = self.client.get("/api/v1/profile/social-links/")
        self.assertEqual(resp.status_code, 200, resp.data)

        # Call me endpoint
        resp_me = self.client.get("/api/v1/me/")
        self.assertEqual(resp_me.status_code, 200, resp_me.data)

    def test_nonexistent_social_link_returns_404_not_500(self):
        # Update non-existent link
        resp_put = self.client.put(
            "/api/v1/profile/social-links/non-existent-id/",
            {"platform_name": "Twitter", "url": "https://twitter.com/test"},
            format="json"
        )
        self.assertEqual(resp_put.status_code, 404, resp_put.data)

        # Delete non-existent link via direct DELETE and via /delete/
        resp_del1 = self.client.delete("/api/v1/profile/social-links/non-existent-id/")
        self.assertEqual(resp_del1.status_code, 404, resp_del1.data)

        resp_del2 = self.client.delete("/api/v1/profile/social-links/non-existent-id/delete/")
        self.assertEqual(resp_del2.status_code, 404, resp_del2.data)


class UserChangePasswordTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="changepass@example.com",
            password="OriginalPassword123!",
            first_name="Change",
            last_name="Pass"
        )
        self.client.force_authenticate(user=self.user)

    def test_password_not_mutated_on_validate_only_on_save(self):
        from account.serializers.user import UserChangePasswordSerializer

        serializer = UserChangePasswordSerializer(
            data={
                "old_password": "OriginalPassword123!",
                "password": "NewChangedPassword123!",
                "password2": "NewChangedPassword123!",
            },
            context={"user": self.user}
        )

        # Validation should succeed
        self.assertTrue(serializer.is_valid(), serializer.errors)

        # Before save() is called, database password MUST NOT be changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("OriginalPassword123!"))
        self.assertFalse(self.user.check_password("NewChangedPassword123!"))

        # Now call save() -> database password MUST be changed
        serializer.save()
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password("OriginalPassword123!"))
        self.assertTrue(self.user.check_password("NewChangedPassword123!"))


class ErrorRendererTestCase(TestCase):
    def test_renderer_unwraps_nested_errors_object(self):
        import json
        from account.renderers import UserRenderer as AccountUserRenderer
        from life_hub.renderers import UserRenderer as LifeHubUserRenderer

        for RendererCls in [AccountUserRenderer, LifeHubUserRenderer]:
            renderer = RendererCls()
            class MockResponse:
                status_code = 400

            context = {"response": MockResponse()}

            # Test 1: Views returning {"errors": serializer.errors}
            data = {"errors": {"email": ["Email already exists."]}}
            rendered = json.loads(renderer.render(data, renderer_context=context))
            self.assertFalse(rendered["success"])
            self.assertEqual(rendered["statusCode"], 400)
            self.assertIn("field_errors", rendered["errors"])
            # Must NOT be double-nested under field_errors["errors"]
            self.assertNotIn("errors", rendered["errors"]["field_errors"])
            self.assertEqual(rendered["errors"]["field_errors"]["email"], ["Email already exists."])

            # Test 2: Views returning string error
            data_str = {"errors": "Invalid OTP code"}
            rendered_str = json.loads(renderer.render(data_str, renderer_context=context))
            self.assertIn("Invalid OTP code", rendered_str["errors"]["non_field_errors"])

            # Test 3: DRF detail error
            data_detail = {"detail": "Authentication credentials were not provided."}
            rendered_detail = json.loads(renderer.render(data_detail, renderer_context=context))
            self.assertEqual(rendered_detail["message"], "Authentication credentials were not provided.")
            self.assertIn("Authentication credentials were not provided.", rendered_detail["errors"]["non_field_errors"])


class OTPResendResetTokenTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="resend_test@example.com",
            password="StrongPassword123!",
            first_name="Resend",
            last_name="Tester"
        )
        self.purpose_fp, _ = OTPPurpose.objects.get_or_create(
            slug="forgot_password",
            defaults={"name": "Forgot Password", "code_length": 6, "expiry_minutes": 10, "max_attempts": 3, "cooldown_seconds": 60}
        )
        self.purpose_ev, _ = OTPPurpose.objects.get_or_create(
            slug="email_verification",
            defaults={"name": "Email Verification", "code_length": 6, "expiry_minutes": 10, "max_attempts": 3, "cooldown_seconds": 60}
        )

    @patch("account.models.otp.OTP.generate_code", return_value="654321")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_resend_otp_forgot_password_issues_reset_token_and_verifies(self, mock_email, mock_code):
        import json
        from account.models import OTP

        # 1. Call OTP Resend for forgot_password
        response = self.client.post("/api/v1/auth/resend-otp/", {
            "email": "resend_test@example.com",
            "purpose": "forgot_password"
        }, format="json")

        self.assertEqual(response.status_code, 200)
        res_data = json.loads(response.content.decode("utf-8"))
        self.assertTrue(res_data["success"])
        self.assertIsNotNone(res_data["data"])
        self.assertIn("reset_token", res_data["data"])
        reset_token = res_data["data"]["reset_token"]

        # 2. Get the generated OTP
        otp_obj = OTP.objects.filter(
            user=self.user,
            purpose=self.purpose_fp
        ).order_by("-created_at").first()
        self.assertIsNotNone(otp_obj)

        # 3. Verify OTP using the renewed reset_token and generated code
        verify_response = self.client.post("/api/v1/auth/verify-otp/", {
            "email": "resend_test@example.com",
            "otp_code": "654321",
            "purpose": "forgot_password",
            "reset_token": reset_token
        }, format="json")

        self.assertEqual(verify_response.status_code, 200)
        verify_data = json.loads(verify_response.content.decode("utf-8"))
        self.assertTrue(verify_data["success"])
        self.assertIn("confirm_token", verify_data["data"])

    def test_resend_otp_email_verification_does_not_issue_reset_token(self):
        import json

        response = self.client.post("/api/v1/auth/resend-otp/", {
            "email": "resend_test@example.com",
            "purpose": "email_verification"
        }, format="json")

        self.assertEqual(response.status_code, 200)
        res_data = json.loads(response.content.decode("utf-8"))
        self.assertTrue(res_data["success"])
        self.assertNotIn("reset_token", res_data.get("data") or {})


class ForgotPasswordEmailVerificationTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.pending_status, _ = UserStatus.objects.get_or_create(
            slug="pending",
            defaults={"name": "Pending", "is_active": True}
        )
        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active",
            defaults={"name": "Active", "is_active": True}
        )
        self.role_user, _ = Role.objects.get_or_create(
            slug="user",
            defaults={"name": "User", "is_active": True}
        )
        self.user = User.objects.create_user(
            email="forgot_verify@example.com",
            password="OldPassword123!",
            first_name="Forgot",
            last_name="Verify",
        )
        self.user.email_verified = False
        self.user.status = self.pending_status
        self.user.save(update_fields=["email_verified", "status"])

        self.purpose_fp, _ = OTPPurpose.objects.get_or_create(
            slug="forgot_password",
            defaults={"name": "Forgot Password", "code_length": 6, "expiry_minutes": 10, "max_attempts": 3, "cooldown_seconds": 60}
        )

    @patch("account.models.otp.OTP.generate_code", return_value="123456")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_unverified_user_can_login_after_forgot_password_reset(self, mock_email, mock_code):
        import json

        # 1. User tries to log in with old password -> should fail due to unverified email
        login_res1 = self.client.post("/api/v1/auth/login/", {
            "email": "forgot_verify@example.com",
            "password": "OldPassword123!",
        }, format="json")
        self.assertEqual(login_res1.status_code, 400)
        login_data1 = json.loads(login_res1.content.decode("utf-8"))
        self.assertIn("Please verify your email", str(login_data1["errors"]["non_field_errors"]))

        # 2. User requests forgot password OTP
        fp_res = self.client.post("/api/v1/auth/forgot-password/", {
            "email": "forgot_verify@example.com",
        }, format="json")
        self.assertEqual(fp_res.status_code, 200)
        fp_data = json.loads(fp_res.content.decode("utf-8"))
        reset_token = fp_data["data"]["reset_token"]

        # 3. User verifies OTP sent to their email
        verify_res = self.client.post("/api/v1/auth/verify-otp/", {
            "email": "forgot_verify@example.com",
            "otp_code": "123456",
            "purpose": "forgot_password",
            "reset_token": reset_token,
        }, format="json")
        self.assertEqual(verify_res.status_code, 200)
        verify_data = json.loads(verify_res.content.decode("utf-8"))
        confirm_token = verify_data["data"]["confirm_token"]

        # User's email should now be verified and status active
        self.user.refresh_from_db()
        self.assertTrue(self.user.email_verified)
        self.assertEqual(self.user.status.slug, "active")

        # 4. User resets password
        reset_res = self.client.post("/api/v1/auth/reset-password/", {
            "email": "forgot_verify@example.com",
            "confirm_token": confirm_token,
            "password": "NewSecretPassword123!",
            "password2": "NewSecretPassword123!",
        }, format="json")
        self.assertEqual(reset_res.status_code, 200)

        # 5. User logs in with newly reset password -> MUST succeed!
        login_res2 = self.client.post("/api/v1/auth/login/", {
            "email": "forgot_verify@example.com",
            "password": "NewSecretPassword123!",
        }, format="json")
        self.assertEqual(login_res2.status_code, 200)
        login_data2 = json.loads(login_res2.content.decode("utf-8"))
        self.assertTrue(login_data2["success"])
        self.assertIn("tokens", login_data2["data"])
        self.assertTrue(login_data2["data"]["user"]["email_verified"])


class RoleAccessControlTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()

        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active",
            defaults={"name": "Active", "is_active": True}
        )
        self.role_user, _ = Role.objects.get_or_create(
            slug="user",
            defaults={"name": "User", "is_active": True}
        )
        self.role_admin, _ = Role.objects.get_or_create(
            slug="admin",
            defaults={"name": "Admin", "is_active": True}
        )

        # Standard non-admin user
        self.normal_user = User.objects.create_user(
            email="regular_user@example.com",
            password="UserPass123!",
            first_name="Regular",
            last_name="User",
        )
        self.normal_user.email_verified = True
        self.normal_user.status = self.active_status
        self.normal_user.is_superuser = False
        self.normal_user.save()
        UserRole.objects.get_or_create(user=self.normal_user, role=self.role_user)

        # Admin user
        self.admin_user = User.objects.create_user(
            email="admin_user@example.com",
            password="AdminPass123!",
            first_name="Admin",
            last_name="User",
        )
        self.admin_user.email_verified = True
        self.admin_user.status = self.active_status
        self.admin_user.is_superuser = True
        self.admin_user.save()
        UserRole.objects.get_or_create(user=self.admin_user, role=self.role_admin)

    def test_normal_user_denied_access_to_user_list_api(self):
        import json
        self.client.force_authenticate(user=self.normal_user)
        res = self.client.get("/api/v1/accounts/users/")
        self.assertEqual(res.status_code, 403)
        data = json.loads(res.content.decode("utf-8"))
        self.assertIn("You do not have permission to perform this action.", str(data["errors"]["non_field_errors"]))

    def test_admin_user_granted_access_to_user_list_api(self):
        import json
        self.client.force_authenticate(user=self.admin_user)
        res = self.client.get("/api/v1/accounts/users/")
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode("utf-8"))
        self.assertTrue(data["success"])
        self.assertIn("results", data["data"])
        self.assertEqual(data["data"]["count"], 2)

    def test_login_response_contains_role_and_superuser_flags(self):
        import json
        # Normal user login
        res = self.client.post("/api/v1/auth/login/", {
            "email": "regular_user@example.com",
            "password": "UserPass123!",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode("utf-8"))
        user_info = data["data"]["user"]
        self.assertEqual(user_info["role"], "user")
        self.assertIn("user", user_info["roles"])
        self.assertFalse(user_info["is_superuser"])

        # Admin user login
        res_admin = self.client.post("/api/v1/auth/login/", {
            "email": "admin_user@example.com",
            "password": "AdminPass123!",
        }, format="json")
        self.assertEqual(res_admin.status_code, 200)
        admin_data = json.loads(res_admin.content.decode("utf-8"))
        admin_info = admin_data["data"]["user"]
        self.assertEqual(admin_info["role"], "admin")
        self.assertIn("admin", admin_info["roles"])
        self.assertTrue(admin_info["is_superuser"])

    def test_user_me_endpoint_contains_role_and_superuser_flags(self):
        import json
        self.client.force_authenticate(user=self.normal_user)
        res = self.client.get("/api/v1/me/")
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode("utf-8"))
        user_info = data["data"]["user"]
        self.assertEqual(user_info["role"], "user")
        self.assertIn("user", user_info["roles"])
        self.assertFalse(user_info["is_superuser"])


class AdminUserActivationAndLoginTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()

        self.pending_status, _ = UserStatus.objects.get_or_create(
            slug="pending",
            defaults={"name": "Pending", "is_active": True}
        )
        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active",
            defaults={"name": "Active", "is_active": True}
        )
        self.blocked_status, _ = UserStatus.objects.get_or_create(
            slug="blocked",
            defaults={"name": "Blocked", "is_active": True}
        )
        self.role_admin, _ = Role.objects.get_or_create(
            slug="admin",
            defaults={"name": "Admin", "is_active": True}
        )
        self.role_user, _ = Role.objects.get_or_create(
            slug="user",
            defaults={"name": "User", "is_active": True}
        )

        # Admin user
        self.admin = User.objects.create_user(
            email="admin_activator@example.com",
            password="AdminPassword123!",
            first_name="Admin",
            last_name="Activator",
        )
        self.admin.email_verified = True
        self.admin.status = self.active_status
        self.admin.is_superuser = True
        self.admin.save()
        UserRole.objects.get_or_create(user=self.admin, role=self.role_admin)

    def test_admin_created_user_activation_and_login_flow(self):
        import json
        self.client.force_authenticate(user=self.admin)

        # 1. Admin creates new user via API
        create_res = self.client.post("/api/v1/accounts/users/create/", {
            "email": "newly_created@example.com",
            "first_name": "New",
            "last_name": "User",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "roles": ["user"],
            "send_email": False,
        }, format="json")
        self.assertEqual(create_res.status_code, 201)
        created_data = json.loads(create_res.content.decode("utf-8"))
        user_id = created_data["data"]["user_id"]

        new_user = User.objects.get(user_id=user_id)
        self.assertEqual(new_user.status.slug, "pending")
        self.assertFalse(new_user.email_verified)

        # 2. User attempts to login while in pending status -> Should fail with email verification prompt
        self.client.logout()
        login_res_pending = self.client.post("/api/v1/auth/login/", {
            "email": "newly_created@example.com",
            "password": "StrongPassword123!",
        }, format="json")
        self.assertEqual(login_res_pending.status_code, 400)
        pending_data = json.loads(login_res_pending.content.decode("utf-8"))
        self.assertIn("Please verify your email", str(pending_data["errors"]["non_field_errors"]))

        # 3. Admin updates status to active
        self.client.force_authenticate(user=self.admin)
        status_update_res = self.client.patch(f"/api/v1/accounts/users/{user_id}/status/", {
            "status_slug": "active",
            "reason": "Admin approved and activated user",
            "send_email": False,
        }, format="json")
        self.assertEqual(status_update_res.status_code, 200)

        new_user.refresh_from_db()
        self.assertEqual(new_user.status.slug, "active")
        self.assertTrue(new_user.email_verified)
        self.assertIsNotNone(new_user.email_verified_at)

        # 4. User logs in with correct credentials now that they are active -> MUST SUCCEED!
        self.client.logout()
        login_res_active = self.client.post("/api/v1/auth/login/", {
            "email": "newly_created@example.com",
            "password": "StrongPassword123!",
        }, format="json")
        self.assertEqual(login_res_active.status_code, 200)
        active_data = json.loads(login_res_active.content.decode("utf-8"))
        self.assertTrue(active_data["success"])
        self.assertIn("tokens", active_data["data"])
        self.assertEqual(active_data["data"]["user"]["status"], "active")
        self.assertTrue(active_data["data"]["user"]["email_verified"])

        # 5. Admin updates status to blocked
        self.client.force_authenticate(user=self.admin)
        block_res = self.client.patch(f"/api/v1/accounts/users/{user_id}/status/", {
            "action": "block",
            "reason": "Policy violation",
            "send_email": False,
        }, format="json")
        self.assertEqual(block_res.status_code, 200)

        # 6. User attempts to login while blocked -> MUST fail with Account is blocked
        self.client.logout()
        login_res_blocked = self.client.post("/api/v1/auth/login/", {
            "email": "newly_created@example.com",
            "password": "StrongPassword123!",
        }, format="json")
        self.assertEqual(login_res_blocked.status_code, 400)
        blocked_data = json.loads(login_res_blocked.content.decode("utf-8"))
        self.assertIn("Account is blocked", str(blocked_data["errors"]["non_field_errors"]))

    @patch("account.models.otp.OTP.generate_code", return_value="654321")
    @patch("account.services.email_service.EmailService.send_otp_email", return_value=True)
    def test_pending_user_verification_otp_flow_and_auto_login(self, mock_email, mock_code):
        import json
        from account.models import OTP

        # 1. Admin creates a user in pending status
        self.client.force_authenticate(user=self.admin)
        create_res = self.client.post("/api/v1/accounts/users/create/", {
            "email": "pending_verify@example.com",
            "first_name": "Pending",
            "last_name": "Verify",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "roles": ["user"],
            "send_email": False,
        }, format="json")
        self.assertEqual(create_res.status_code, 201)
        created_data = json.loads(create_res.content.decode("utf-8"))
        user_id = created_data["data"]["user_id"]

        user = User.objects.get(user_id=user_id)
        self.assertEqual(user.status.slug, "pending")
        self.assertFalse(user.email_verified)

        # 2. User attempts to login while pending -> must fail with email verification prompt
        self.client.logout()
        login_res_pending = self.client.post("/api/v1/auth/login/", {
            "email": "pending_verify@example.com",
            "password": "StrongPassword123!",
        }, format="json")
        self.assertEqual(login_res_pending.status_code, 400)
        pending_data = json.loads(login_res_pending.content.decode("utf-8"))
        self.assertIn("Please verify your email", str(pending_data["errors"]["non_field_errors"]))

        # 3. User clicks Verify Email, which triggers resend-otp
        resend_res = self.client.post("/api/v1/auth/resend-otp/", {
            "email": "pending_verify@example.com",
            "purpose": "email_verification",
        }, format="json")
        self.assertEqual(resend_res.status_code, 200)
        resend_data = json.loads(resend_res.content.decode("utf-8"))
        self.assertTrue(resend_data["success"])
        self.assertEqual(resend_data["data"]["cooldown_seconds"], 60)

        # 4. User verifies OTP with 654321 -> MUST succeed, activate user, and return tokens + session for auto-login
        verify_res = self.client.post("/api/v1/auth/verify-otp/", {
            "email": "pending_verify@example.com",
            "otp_code": "654321",
            "purpose": "email_verification",
        }, format="json")
        self.assertEqual(verify_res.status_code, 200)
        verify_data = json.loads(verify_res.content.decode("utf-8"))
        self.assertTrue(verify_data["success"])
        self.assertEqual(verify_data["message"], "Email verified successfully")

        # Verify auto-login payload is present
        self.assertIsNotNone(verify_data["data"])
        self.assertIn("tokens", verify_data["data"])
        self.assertIn("access", verify_data["data"]["tokens"])
        self.assertIn("refresh", verify_data["data"]["tokens"])
        self.assertIn("user", verify_data["data"])
        self.assertIn("session", verify_data["data"])

        # Verify user state in DB
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertEqual(user.status.slug, "active")
        self.assertIsNotNone(user.email_verified_at)

class UserHardDeleteTestCase(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()

        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active",
            defaults={"name": "Active", "is_active": True}
        )
        self.role_admin, _ = Role.objects.get_or_create(
            slug="admin",
            defaults={"name": "Admin", "is_active": True}
        )
        self.role_user, _ = Role.objects.get_or_create(
            slug="user",
            defaults={"name": "User", "is_active": True}
        )
        self.perm_user_delete, _ = Permission.objects.get_or_create(
            slug="user.delete",
            defaults={"name": "Delete User", "module": "user", "action": "delete", "is_active": True}
        )
        RolePermission.objects.get_or_create(role=self.role_admin, permission=self.perm_user_delete)

        self.admin = User.objects.create_superuser(
            email="admin_delete_tester@example.com",
            password="StrongPassword123!",
            first_name="Admin",
            last_name="Tester"
        )
        self.admin.status = self.active_status
        self.admin.save()
        UserRole.objects.get_or_create(user=self.admin, role=self.role_admin)

    def test_admin_hard_deletes_user_without_permanent_flag(self):
        import json
        self.client.force_authenticate(user=self.admin)

        # 1. Create user
        target_user = User.objects.create_user(
            email="to_be_deleted@example.com",
            password="StrongPassword123!",
            first_name="Target",
            last_name="User"
        )
        user_id = target_user.user_id

        # 2. Delete user without permanent flag
        del_res = self.client.delete(f"/api/v1/accounts/users/{user_id}/delete/", {
            "reason": "Account removal test",
            "send_email": False
        }, format="json")

        self.assertEqual(del_res.status_code, 200)
        del_data = json.loads(del_res.content.decode("utf-8"))
        self.assertTrue(del_data["success"])
        self.assertEqual(del_data["message"], "User deleted successfully.")

        # 3. Assert user is completely removed (hard deleted) from database
        self.assertFalse(User.objects.filter(user_id=user_id).exists())

    def test_admin_cannot_delete_self(self):
        import json
        self.client.force_authenticate(user=self.admin)

        del_res = self.client.delete(f"/api/v1/accounts/users/{self.admin.user_id}/delete/", {}, format="json")
        self.assertEqual(del_res.status_code, 400)
        del_data = json.loads(del_res.content.decode("utf-8"))
        self.assertIn("You cannot delete your own account.", del_data["message"])

        # Admin must still exist
        self.assertTrue(User.objects.filter(user_id=self.admin.user_id).exists())

    def test_delete_user_empty_payload(self):
        import json
        self.client.force_authenticate(user=self.admin)

        target_user = User.objects.create_user(
            email="empty_payload_delete@example.com",
            password="StrongPassword123!",
            first_name="Empty",
            last_name="Payload"
        )
        user_id = target_user.user_id

        # Delete with empty payload
        del_res = self.client.delete(f"/api/v1/accounts/users/{user_id}/delete/", {}, format="json")
        self.assertEqual(del_res.status_code, 200)

        # User is hard deleted
        self.assertFalse(User.objects.filter(user_id=user_id).exists())


class EmailTemplateTests(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        from account.services.email_service import EmailService
        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            email="admin_template@example.com",
            password="AdminPassword123!",
            first_name="Admin",
            last_name="User"
        )
        self.user = User.objects.create_user(
            email="regular_template@example.com",
            password="UserPassword123!",
            first_name="Regular",
            last_name="User"
        )

    def test_email_service_render_template(self):
        template = "Hello {{user_name}}, welcome to {{app_name}}! Your OTP is {{otp_code}}."
        context = {"user_name": "Alice", "otp_code": "987654"}
        rendered = EmailService.render_template(template, context)
        self.assertEqual(rendered, "Hello Alice, welcome to Life Hub! Your OTP is 987654.")

    @patch("django.core.mail.EmailMessage.send", return_value=1)
    def test_send_templated_email_with_active_template(self, mock_send):
        from account.models import EmailTemplate
        template = EmailTemplate.objects.create(
            name="Custom Test Template",
            slug="custom_test_slug",
            subject="Special Subject for {{user_name}}",
            body="<p>Special Body: {{otp_code}}</p>",
            from_email="custom@example.com",
            cc="cc1@example.com, cc2@example.com",
            is_active=True
        )

        sent = EmailService.send_templated_email(
            slug="custom_test_slug",
            to_email="recipient@example.com",
            context={"user_name": "Bob", "otp_code": "112233"},
            default_subject="Default Subject",
            default_body="Default Body"
        )
        self.assertTrue(sent)
        self.assertTrue(mock_send.called)

    @patch("django.core.mail.EmailMessage.send", return_value=1)
    def test_send_templated_email_fallback_when_inactive(self, mock_send):
        from account.models import EmailTemplate
        EmailTemplate.objects.create(
            name="Inactive Template",
            slug="inactive_test_slug",
            subject="Inactive Subject",
            body="<p>Inactive Body</p>",
            is_active=False
        )

        sent = EmailService.send_templated_email(
            slug="inactive_test_slug",
            to_email="recipient@example.com",
            context={},
            default_subject="Fallback Subject",
            default_body="<p>Fallback Body</p>"
        )
        self.assertTrue(sent)
        self.assertTrue(mock_send.called)

    def test_email_template_admin_crud_workflow(self):
        import json
        self.client.force_authenticate(user=self.admin)

        # 1. Create Template
        create_payload = {
            "name": "Order Shipped Notification",
            "slug": "order_shipped",
            "subject": "Your order #{{order_id}} has shipped!",
            "body": "<p>Hello {{user_name}}, tracking number is {{tracking_no}}.</p>",
            "from_email": "orders@example.com",
            "cc": "orders-audit@example.com",
            "description": "Triggered when shipment leaves warehouse",
            "variables": ["user_name", "order_id", "tracking_no"],
            "is_active": True,
        }
        res = self.client.post("/api/v1/accounts/emailtemplates/create/", create_payload, format="json")
        self.assertEqual(res.status_code, 201)
        data = json.loads(res.content.decode("utf-8"))
        template_id = data["data"]["emailtemplate_id"]
        self.assertTrue(template_id.startswith("emt_"))

        # 2. List Templates
        list_res = self.client.get("/api/v1/accounts/emailtemplates/?search=Order Shipped")
        self.assertEqual(list_res.status_code, 200)
        list_data = json.loads(list_res.content.decode("utf-8"))
        self.assertGreaterEqual(len(list_data["data"]["results"]), 1)

        # 3. Retrieve Template Detail
        detail_res = self.client.get(f"/api/v1/accounts/emailtemplates/{template_id}/")
        self.assertEqual(detail_res.status_code, 200)
        detail_data = json.loads(detail_res.content.decode("utf-8"))
        self.assertEqual(detail_data["data"]["slug"], "order_shipped")

        # 4. Edit Template
        edit_res = self.client.put(f"/api/v1/accounts/emailtemplates/{template_id}/edit/", {
            "subject": "Updated: Order #{{order_id}} is on the way!"
        }, format="json")
        self.assertEqual(edit_res.status_code, 200)
        edit_data = json.loads(edit_res.content.decode("utf-8"))
        self.assertEqual(edit_data["data"]["subject"], "Updated: Order #{{order_id}} is on the way!")

        # 5. Test Send Email
        with patch("django.core.mail.EmailMessage.send", return_value=1):
            test_res = self.client.post(f"/api/v1/accounts/emailtemplates/{template_id}/test/", {
                "to_email": "tester@example.com",
                "variables": {"user_name": "Tester", "order_id": "999"}
            }, format="json")
            self.assertEqual(test_res.status_code, 200)

        # 6. Delete Template
        del_res = self.client.delete(f"/api/v1/accounts/emailtemplates/{template_id}/delete/")
        self.assertEqual(del_res.status_code, 200)
        self.assertFalse(EmailTemplate.objects.filter(emailtemplate_id=template_id).exists())

    def test_required_variables_validation(self):
        import json
        self.client.force_authenticate(user=self.admin)

        template = EmailTemplate.objects.create(
            name="Password Reset Notification",
            slug="test_password_reset_strict",
            subject="Reset your password",
            body="<p>Use code {{otp_code}} to reset your password.</p>",
            variables=["user_name", "otp_code"],
            required_variables=["otp_code"],
            is_active=True
        )

        bad_edit_res = self.client.put(
            f"/api/v1/accounts/emailtemplates/{template.emailtemplate_id}/edit/",
            {
                "body": "<p>Hello! Click here to reset your password without code.</p>"
            },
            format="json"
        )
        self.assertEqual(bad_edit_res.status_code, 400)
        bad_data = json.loads(bad_edit_res.content.decode("utf-8"))
        self.assertIn("errors", bad_data)
        field_errors = bad_data["errors"].get("field_errors", bad_data["errors"])
        self.assertIn("body", field_errors)
        self.assertIn("otp_code", field_errors["body"][0])

        good_edit_res = self.client.put(
            f"/api/v1/accounts/emailtemplates/{template.emailtemplate_id}/edit/",
            {
                "body": "<p>Your new verification code is {{ otp_code }}.</p>"
            },
            format="json"
        )
        self.assertEqual(good_edit_res.status_code, 200)
        good_data = json.loads(good_edit_res.content.decode("utf-8"))
        self.assertIn("{{ otp_code }}", good_data["data"]["body"])


class TokenRefreshAndSessionTests(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        from account.models import User
        from account.services.session_service import SessionService
        from rest_framework_simplejwt.tokens import RefreshToken
        from datetime import timedelta

        self.client = APIClient()
        self.user = User.objects.create_user(
            email="refresh_tester@example.com",
            password="StrongPassword123!",
            first_name="Refresh",
            last_name="Tester"
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.session = SessionService.create_session(
            user=self.user,
            refresh_token=str(self.refresh)
        )

    def test_token_refresh_successful_with_active_session(self):
        import json
        initial_activity = self.session.last_activity_at

        res = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(self.refresh)},
            format="json",
            HTTP_HOST="localhost"
        )
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode("utf-8"))
        self.assertTrue(data.get("success"))
        self.assertIn("access", data.get("data", {}))

        self.session.refresh_from_db()
        self.assertGreaterEqual(self.session.last_activity_at, initial_activity)

    def test_token_refresh_blocked_when_session_revoked(self):
        import json
        self.session.revoke(reason="Security compromise")

        res = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(self.refresh)},
            format="json",
            HTTP_HOST="localhost"
        )
        self.assertEqual(res.status_code, 401)
        data = json.loads(res.content.decode("utf-8"))
        self.assertFalse(data.get("success"))
        self.assertIn("revoked", data.get("message", "").lower())

    def test_token_refresh_blocked_when_session_expired(self):
        from django.utils import timezone
        from datetime import timedelta
        self.session.expires_at = timezone.now() - timedelta(days=1)
        self.session.save(update_fields=["expires_at"])

        res = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(self.refresh)},
            format="json",
            HTTP_HOST="localhost"
        )
        self.assertEqual(res.status_code, 401)


class SessionAuthenticationRevocationTests(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        from account.models import User
        from account.services.session_service import SessionService
        from rest_framework_simplejwt.tokens import RefreshToken

        self.client = APIClient()
        self.user = User.objects.create_user(
            email="session_auth_tester@example.com",
            password="StrongPassword123!",
            first_name="Session",
            last_name="Tester"
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.access = str(self.refresh.access_token)
        self.session = SessionService.create_session(
            user=self.user,
            refresh_token=str(self.refresh)
        )

    def test_protected_api_access_allowed_with_active_session(self):
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.access}",
            HTTP_X_SESSION_ID=self.session.usersession_id
        )
        res = self.client.get("/api/v1/auth/me/", HTTP_HOST="localhost")
        self.assertEqual(res.status_code, 200)

    def test_protected_api_access_blocked_immediately_when_session_revoked(self):
        import json
        self.session.revoke(reason="Administrator forced logout")

        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.access}",
            HTTP_X_SESSION_ID=self.session.usersession_id
        )
        res = self.client.get("/api/v1/auth/me/", HTTP_HOST="localhost")
        self.assertEqual(res.status_code, 401)
        data = json.loads(res.content.decode("utf-8"))
        self.assertIn("revoked", str(data).lower())

    def test_protected_api_access_blocked_when_session_expired(self):
        from django.utils import timezone
        from datetime import timedelta
        self.session.expires_at = timezone.now() - timedelta(days=2)
        self.session.save(update_fields=["expires_at"])

        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.access}",
            HTTP_X_SESSION_ID=self.session.usersession_id
        )
        res = self.client.get("/api/v1/auth/me/", HTTP_HOST="localhost")
        self.assertEqual(res.status_code, 401)


class AdminUserPhoneValidationTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        from account.models import Role, UserRole, UserStatus
        self.role_admin, _ = Role.objects.get_or_create(slug="admin", defaults={"name": "Admin", "is_active": True})
        self.role_user, _ = Role.objects.get_or_create(slug="user", defaults={"name": "User", "is_active": True})
        self.active_status, _ = UserStatus.objects.get_or_create(slug="active", defaults={"name": "Active", "is_active": True})
        self.pending_status, _ = UserStatus.objects.get_or_create(slug="pending", defaults={"name": "Pending", "is_active": True})

        self.admin = User.objects.create_superuser(
            email="admin_phone_test@example.com",
            password="StrongPassword123!",
            first_name="Admin",
            last_name="Tester",
            tc=True
        )
        self.admin.status = self.active_status
        self.admin.save()
        UserRole.objects.get_or_create(user=self.admin, role=self.role_admin)

    def test_phone_number_indian_10_digit_validation(self):
        from account.serializers.user_crud import AdminUserCreateSerializer, UserEditSerializer

        # Invalid formats: not 10 digits, or starting with invalid digit (< 6), or containing non-digits
        invalid_phones = [
            "1234567890",
            "5987654321",
            "987654321",
            "98765432101",
            "+919876543210",
            "abcdefghij",
            "98765 4321",
        ]
        for phone in invalid_phones:
            serializer = AdminUserCreateSerializer(data={
                "email": "invalid_phone_user@example.com",
                "first_name": "Test",
                "last_name": "User",
                "phone_number": phone,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!"
            })
            self.assertFalse(serializer.is_valid(), f"Phone {phone} should be rejected")
            self.assertIn("phone_number", serializer.errors)

        # Valid formats: 10 digits starting with 6, 7, 8, or 9
        valid_phones = ["9876543210", "8123456789", "7000000000", "6999999999", ""]
        for phone in valid_phones:
            serializer = AdminUserCreateSerializer(data={
                "email": f"valid_{phone or 'empty'}@example.com",
                "first_name": "Valid",
                "last_name": "User",
                "phone_number": phone,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!"
            })
            self.assertTrue(serializer.is_valid(), f"Phone {phone} should be accepted: {serializer.errors}")

    def test_user_creation_and_edit_phone_sync(self):
        import json
        self.client.force_authenticate(user=self.admin)

        # Create user with valid 10-digit phone
        create_res = self.client.post("/api/v1/accounts/users/create/", {
            "email": "phone_sync_user@example.com",
            "first_name": "Sync",
            "last_name": "Tester",
            "phone_number": "9876543210",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "roles": ["user"],
            "send_email": False
        }, format="json")
        self.assertEqual(create_res.status_code, 201)
        created_data = json.loads(create_res.content.decode("utf-8"))["data"]
        self.assertEqual(created_data["phone_number"], "9876543210")

        user = User.objects.get(user_id=created_data["user_id"])
        self.assertEqual(user.phone_number, "9876543210")
        if hasattr(user, "profile"):
            self.assertEqual(user.profile.phone_number, "9876543210")

        # Edit user phone
        edit_res = self.client.put(f"/api/v1/accounts/users/{user.user_id}/edit/", {
            "phone_number": "8765432109"
        }, format="json")
        self.assertEqual(edit_res.status_code, 200)
        edited_data = json.loads(edit_res.content.decode("utf-8"))["data"]
        self.assertEqual(edited_data["phone_number"], "8765432109")

        user.refresh_from_db()
        self.assertEqual(user.phone_number, "8765432109")
        if hasattr(user, "profile"):
            user.profile.refresh_from_db()
            self.assertEqual(user.profile.phone_number, "8765432109")

    def test_user_analytics_endpoint(self):
        import json
        from account.models import LoginHistory, UserSession
        from django.utils import timezone
        from datetime import timedelta

        self.client.force_authenticate(user=self.admin)

        # Create target user with sessions and login history
        target = User.objects.create_user(
            email="analytics_target@example.com",
            first_name="Analytics",
            last_name="Target",
            password="StrongPassword123!"
        )

        # Add a login history
        LoginHistory.objects.create(
            user=target,
            login_method="email_password",
            success=True,
            ip_address="127.0.0.1",
            device="Desktop",
            browser="Chrome",
            operating_system="Windows"
        )

        # Add an active session, an expired session, and a revoked+expired session
        UserSession.objects.create(
            user=target,
            session_identifier="sess_analytics_1",
            refresh_token_hash="hash_dummy",
            device="Desktop",
            browser="Chrome",
            operating_system="Windows",
            ip_address="127.0.0.1",
            expires_at=timezone.now() + timedelta(days=7),
            is_active=True
        )
        UserSession.objects.create(
            user=target,
            session_identifier="sess_analytics_2",
            refresh_token_hash="hash_dummy_2",
            device="Mobile",
            browser="Chrome",
            operating_system="Android",
            ip_address="127.0.0.1",
            expires_at=timezone.now() - timedelta(days=1),
            is_active=True
        )
        UserSession.objects.create(
            user=target,
            session_identifier="sess_analytics_3",
            refresh_token_hash="hash_dummy_3",
            device="Desktop",
            browser="Firefox",
            operating_system="Windows",
            ip_address="127.0.0.1",
            expires_at=timezone.now() - timedelta(days=2),
            is_active=False,
            revoked_at=timezone.now() - timedelta(days=3),
            revoked_reason="logout"
        )

        # Add a connected social account
        from account.models import SocialProvider, SocialAccount
        provider, _ = SocialProvider.objects.get_or_create(slug="google", defaults={"name": "Google", "is_active": True})
        SocialAccount.objects.create(
            user=target,
            provider=provider,
            provider_user_id="google_12345"
        )

        # Call analytics endpoint
        res = self.client.get(f"/api/v1/accounts/users/{target.user_id}/analytics/")
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode("utf-8"))["data"]

        self.assertIn("user", data)
        self.assertIn("login_summary", data)
        self.assertIn("session_summary", data)
        self.assertIn("security_summary", data)

        self.assertEqual(data["user"]["email"], "analytics_target@example.com")
        self.assertEqual(data["login_summary"]["total_logins"], 1)
        self.assertEqual(data["login_summary"]["successful_logins"], 1)
        self.assertEqual(data["session_summary"]["total_sessions"], 3)
        self.assertEqual(data["session_summary"]["active_sessions_count"], 1)
        self.assertEqual(data["session_summary"]["expired_sessions_count"], 1)
        self.assertEqual(data["session_summary"]["revoked_sessions_count"], 1)
        self.assertEqual(len(data["session_summary"]["active_sessions"]), 1)
        active_item = data["session_summary"]["active_sessions"][0]
        self.assertEqual(active_item["status"], "active")
        self.assertTrue(active_item["is_active"])
        self.assertFalse(active_item["is_expired"])
        self.assertFalse(active_item["is_revoked"])
        self.assertEqual(len(data["session_summary"]["all_sessions"]), 3)
        self.assertEqual(len(data["security_summary"]["social_accounts"]), 1)
        self.assertEqual(data["security_summary"]["social_accounts"][0]["provider_slug"], "google")

    def test_usersession_status_and_filtering(self):
        import json
        from datetime import timedelta
        from django.utils import timezone
        from account.models import UserSession
        self.client.force_authenticate(user=self.admin)

        # Clear existing sessions for clean count
        UserSession.objects.filter(user=self.admin).delete()

        # 1. Active session
        s_active = UserSession.objects.create(
            user=self.admin,
            session_identifier="sess_test_active",
            refresh_token_hash="hash_act",
            device="Desktop",
            browser="Chrome",
            expires_at=timezone.now() + timedelta(days=7),
            is_active=True
        )

        # 2. Expired session (is_active in DB is True, but expired)
        s_expired = UserSession.objects.create(
            user=self.admin,
            session_identifier="sess_test_expired",
            refresh_token_hash="hash_exp",
            device="Mobile",
            browser="Chrome",
            expires_at=timezone.now() - timedelta(days=2),
            is_active=True
        )

        # 3. Revoked session
        s_revoked = UserSession.objects.create(
            user=self.admin,
            session_identifier="sess_test_revoked",
            refresh_token_hash="hash_rev",
            device="Desktop",
            browser="Firefox",
            expires_at=timezone.now() + timedelta(days=5),
            is_active=False,
            revoked_at=timezone.now(),
            revoked_reason="admin_revoke"
        )

        # Query all
        res_all = self.client.get("/api/v1/accounts/usersessions/")
        self.assertEqual(res_all.status_code, 200)
        data_all = json.loads(res_all.content.decode("utf-8"))["data"]
        results = data_all.get("results", data_all)
        self.assertEqual(len(results), 3)

        # Check status field in serializer
        status_map = {item["usersession_id"]: item["status"] for item in results}
        self.assertEqual(status_map[s_active.usersession_id], "active")
        self.assertEqual(status_map[s_expired.usersession_id], "expired")
        self.assertEqual(status_map[s_revoked.usersession_id], "revoked")

        # Filter: status=active
        res_act = self.client.get("/api/v1/accounts/usersessions/?status=active")
        data_act = json.loads(res_act.content.decode("utf-8"))["data"]
        results_act = data_act.get("results", data_act)
        self.assertEqual(len(results_act), 1)
        self.assertEqual(results_act[0]["usersession_id"], s_active.usersession_id)

        # Filter: status=expired
        res_exp = self.client.get("/api/v1/accounts/usersessions/?status=expired")
        data_exp = json.loads(res_exp.content.decode("utf-8"))["data"]
        results_exp = data_exp.get("results", data_exp)
        self.assertEqual(len(results_exp), 1)
        self.assertEqual(results_exp[0]["usersession_id"], s_expired.usersession_id)

        # Filter: status=revoked
        res_rev = self.client.get("/api/v1/accounts/usersessions/?status=revoked")
        data_rev = json.loads(res_rev.content.decode("utf-8"))["data"]
        results_rev = data_rev.get("results", data_rev)
        self.assertEqual(len(results_rev), 1)
        self.assertEqual(results_rev[0]["usersession_id"], s_revoked.usersession_id)

    def test_otp_status_dynamic_max_attempts_and_filtering(self):
        import json
        from datetime import timedelta
        from django.utils import timezone
        from account.models import OTP, OTPPurpose
        self.client.force_authenticate(user=self.admin)

        purpose_3, _ = OTPPurpose.objects.get_or_create(
            slug="forgot_password",
            defaults={"name": "Forgot Password", "expiry_seconds": 300, "max_attempts": 3, "is_active": True},
        )
        purpose_3.max_attempts = 3
        purpose_3.save()

        purpose_7, _ = OTPPurpose.objects.get_or_create(
            slug="custom_otp_seven",
            defaults={"name": "Custom Seven", "expiry_seconds": 300, "max_attempts": 7, "is_active": True},
        )
        purpose_7.max_attempts = 7
        purpose_7.save()

        OTP.objects.filter(user=self.admin).delete()
        now = timezone.now()

        # 1. Verified / Used (reached 3/3 right on last attempt)
        otp_used = OTP.objects.create(
            user=self.admin, purpose=purpose_3, code_hash="h1",
            attempts=3, is_used=True, used_at=now - timedelta(minutes=1),
            expires_at=now - timedelta(minutes=2),
        )
        # 2. Failed due to max wrong attempts (7/7), expired later (still failed)
        otp_failed_max = OTP.objects.create(
            user=self.admin, purpose=purpose_7, code_hash="h2",
            attempts=7, is_used=True, used_at=None,
            expires_at=now - timedelta(minutes=2),
        )
        # 3. Failed after wrong attempt + invalidated before expiry
        otp_failed_early = OTP.objects.create(
            user=self.admin, purpose=purpose_7, code_hash="h3",
            attempts=2, is_used=True, used_at=None,
            expires_at=now + timedelta(minutes=4),
        )
        # 4. Expired without max attempts (unverified)
        otp_expired = OTP.objects.create(
            user=self.admin, purpose=purpose_3, code_hash="h4",
            attempts=1, is_used=False, used_at=None,
            expires_at=now - timedelta(minutes=1),
        )
        # 5. Invalidated (0 attempts, superseded before expiry)
        otp_invalidated = OTP.objects.create(
            user=self.admin, purpose=purpose_3, code_hash="h5",
            attempts=0, is_used=True, used_at=None,
            expires_at=now + timedelta(minutes=4),
        )
        # 6. Pending (active)
        otp_pending = OTP.objects.create(
            user=self.admin, purpose=purpose_7, code_hash="h6",
            attempts=1, is_used=False, used_at=None,
            expires_at=now + timedelta(minutes=4),
        )

        res_all = self.client.get("/api/v1/accounts/otps/?page_size=50")
        self.assertEqual(res_all.status_code, 200)
        results = json.loads(res_all.content.decode("utf-8"))["data"]["results"]
        by_id = {item["otp_id"]: item for item in results}

        self.assertEqual(by_id[otp_used.otp_id]["status"], "used")
        self.assertEqual(by_id[otp_used.otp_id]["max_attempts"], 3)
        self.assertEqual(by_id[otp_failed_max.otp_id]["status"], "failed")
        self.assertEqual(by_id[otp_failed_max.otp_id]["max_attempts"], 7)
        self.assertEqual(by_id[otp_failed_early.otp_id]["status"], "failed")
        self.assertEqual(by_id[otp_expired.otp_id]["status"], "expired")
        self.assertEqual(by_id[otp_invalidated.otp_id]["status"], "invalidated")
        self.assertEqual(by_id[otp_pending.otp_id]["status"], "pending")
        self.assertEqual(by_id[otp_pending.otp_id]["max_attempts"], 7)

        # Verify status filters match exact counts
        expected_ids_by_filter = {
            "used": {otp_used.otp_id},
            "failed": {otp_failed_max.otp_id, otp_failed_early.otp_id},
            "expired": {otp_expired.otp_id},
            "invalidated": {otp_invalidated.otp_id},
            "pending": {otp_pending.otp_id},
        }
        for st, expected_ids in expected_ids_by_filter.items():
            res_f = self.client.get(f"/api/v1/accounts/otps/?status={st}")
            self.assertEqual(res_f.status_code, 200)
            f_results = json.loads(res_f.content.decode("utf-8"))["data"]["results"]
            self.assertEqual({item["otp_id"] for item in f_results}, expected_ids, f"Mismatch for status={st}")

        # Verify UserAnalytics counts only used_at!=None as used
        analytics_res = self.client.get(f"/api/v1/accounts/users/{self.admin.user_id}/analytics/")
        sec = json.loads(analytics_res.content.decode("utf-8"))["data"]["security_summary"]
        self.assertEqual(sec["total_otps_requested"], 6)
        self.assertEqual(sec["used_otps_count"], 1)


class DashboardAnalyticsTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.role_admin, _ = Role.objects.get_or_create(slug="admin", defaults={"name": "Admin", "is_active": True})
        self.role_user, _ = Role.objects.get_or_create(slug="user", defaults={"name": "User", "is_active": True})
        self.active_status, _ = UserStatus.objects.get_or_create(slug="active", defaults={"name": "Active", "is_active": True})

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

    def test_dashboard_analytics_permissions(self):
        # Unauthenticated rejected
        res_anon = self.client.get("/api/v1/accounts/dashboard/analytics/")
        self.assertEqual(res_anon.status_code, 401)

        # Standard user rejected on platform analytics
        self.client.force_authenticate(user=self.regular_user)
        res_user = self.client.get("/api/v1/accounts/dashboard/analytics/")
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
        res_role_admin = self.client.get("/api/v1/accounts/dashboard/analytics/")
        self.assertEqual(res_role_admin.status_code, 200)

    def test_admin_dashboard_analytics_and_user_my_analytics(self):
        import json
        from datetime import timedelta
        from django.utils import timezone
        from account.models import LoginHistory, UserSession

        now = timezone.now()
        purpose, _ = OTPPurpose.objects.get_or_create(
            slug="login",
            defaults={"name": "Login", "expiry_seconds": 300, "max_attempts": 3, "is_active": True},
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
            user=self.regular_user, login_method="email_password", success=True,
            device="desktop", browser="Chrome", operating_system="Windows", ip_address="127.0.0.1"
        )
        LoginHistory.objects.create(
            user=self.regular_user, login_method="google", success=True,
            device="mobile", browser="Safari", operating_system="iOS", ip_address="127.0.0.2"
        )
        LoginHistory.objects.create(
            user=self.admin, login_method="email_password", success=False,
            device="desktop", browser="Firefox", operating_system="Linux", ip_address="127.0.0.3",
            failure_reason="Invalid password"
        )

        # Seed OTPs (1 used, 1 expired, 1 pending)
        OTP.objects.create(
            user=self.regular_user, purpose=purpose, code_hash="c1",
            attempts=1, is_used=True, used_at=now, expires_at=now + timedelta(minutes=5)
        )
        OTP.objects.create(
            user=self.regular_user, purpose=purpose, code_hash="c2",
            attempts=0, is_used=False, used_at=None, expires_at=now - timedelta(minutes=5)
        )
        OTP.objects.create(
            user=self.admin, purpose=purpose, code_hash="c3",
            attempts=0, is_used=False, used_at=None, expires_at=now + timedelta(minutes=5)
        )

        # 1. Admin dashboard analytics
        self.client.force_authenticate(user=self.admin)
        res = self.client.get("/api/v1/accounts/dashboard/analytics/")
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
        self.assertEqual(data["session_status_breakdown"], {"active": 1, "expired": 1, "revoked": 1})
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
        res_my = self.client.get("/api/v1/accounts/dashboard/my-analytics/")
        self.assertEqual(res_my.status_code, 200)
        my_data = json.loads(res_my.content.decode("utf-8"))["data"]
        self.assertEqual(my_data["overview"]["email"], "dash_user@example.com")
        self.assertEqual(my_data["overview"]["active_sessions"], 1)
        self.assertEqual(my_data["overview"]["total_sessions"], 2)
        self.assertEqual(my_data["overview"]["total_logins"], 2)
        self.assertEqual(len(my_data["login_activity"]), 14)
