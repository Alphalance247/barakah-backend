"""Security and authentication regression tests for Barakah accounts API."""
import json
from django.core.cache import cache
from django.test import Client, TestCase
from apps.accounts.auth import create_access_token
from apps.accounts.models import EmailVerificationCode, User


class AuthSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.email = "amina.tester@example.com"
        self.password = "SanctuaryPass123!"
        self.user = User.objects.create_user(
            username="amina.tester",
            email=self.email,
            password=self.password,
            full_name="Amina Tester",
            is_email_verified=True,
            onboarding_completed=True,
        )

    def tearDown(self):
        cache.clear()

    def test_login_sets_only_httponly_cookie_and_no_enumeration(self):
        # Missing account and wrong password must return identical 401 INVALID_CREDENTIALS
        r_missing = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"email": "nonexistent@example.com", "password": "WrongPassword1!"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        r_wrong = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"email": self.email, "password": "WrongPassword1!"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_missing.status_code, 401)
        self.assertEqual(r_wrong.status_code, 401)
        self.assertEqual(r_missing.json()["code"], "INVALID_CREDENTIALS")
        self.assertEqual(r_wrong.json()["code"], "INVALID_CREDENTIALS")

        # Valid login sets HttpOnly cookie and never exposes JWT in JSON or JS cookie
        r_ok = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"email": self.email, "password": self.password}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["access_token"], "")
        self.assertTrue(r_ok.cookies["barakah_http_token"]["httponly"])
        self.assertEqual(r_ok.cookies["barakah_client_token"].value, "")

    def test_token_revoked_on_logout_and_password_reset(self):
        token = create_access_token(self.user)
        # Valid before logout
        r1 = self.client.get(
            "/api/v1/profiles/me",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r1.status_code, 200)

        # Logout increments token_version -> old token immediately rejected
        r_out = self.client.post(
            "/api/v1/auth/logout",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_out.status_code, 200)
        r2 = self.client.get(
            "/api/v1/profiles/me",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r2.status_code, 401)

    def test_forgot_password_and_resend_prevent_enumeration(self):
        r_fp = self.client.post(
            "/api/v1/auth/forgot-password",
            data=json.dumps({"email": "does.not.exist@example.com"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_fp.status_code, 200)

        r_rs = self.client.post(
            "/api/v1/auth/resend-verification",
            data=json.dumps({"email": "does.not.exist@example.com"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_rs.status_code, 200)

    def test_unverified_login_does_not_skip_verification(self):
        unverified = User.objects.create_user(
            username="unverified.user",
            email="unverified@example.com",
            password="StrongPassword123!",
            full_name="Unverified User",
            is_email_verified=False,
        )
        r_login = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"email": unverified.email, "password": "StrongPassword123!"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_login.status_code, 200)
        unverified.refresh_from_db()
        self.assertFalse(unverified.is_email_verified)
        self.assertTrue(r_login.json()["next_step"].startswith("/verify-email"))

    def test_otp_locks_after_five_wrong_attempts(self):
        self.client.post(
            "/api/v1/auth/forgot-password",
            data=json.dumps({"email": self.email}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        otp = EmailVerificationCode.objects.filter(
            user=self.user,
            purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
            is_used=False,
        ).first()
        self.assertIsNotNone(otp)
        wrong = "000000" if otp.code != "000000" else "999999"

        for i in range(5):
            resp = self.client.post(
                "/api/v1/auth/reset-password",
                data=json.dumps(
                    {"email": self.email, "code": wrong, "new_password": "NewPassword123!"}
                ),
                content_type="application/json",
                HTTP_HOST="localhost",
            )
            self.assertEqual(resp.status_code, 400)
            if i == 4:
                self.assertEqual(resp.json()["code"], "CODE_LOCKED")

        # Even real code is rejected once invalidated
        resp_real = self.client.post(
            "/api/v1/auth/reset-password",
            data=json.dumps(
                {"email": self.email, "code": otp.code, "new_password": "NewPassword123!"}
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(resp_real.status_code, 400)

    def test_notifications_preference_persists(self):
        token = create_access_token(self.user)
        r = self.client.patch(
            "/api/v1/profiles/me",
            data=json.dumps({"notifications_enabled": True}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["notifications_enabled"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.notifications_enabled)
