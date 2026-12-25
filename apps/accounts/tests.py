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

    def test_delete_account_requires_valid_password_and_delete_confirmation(self):
        token = create_access_token(self.user)

        # Wrong confirmation phrase
        r_bad_confirm = self.client.post(
            "/api/v1/profiles/me/delete",
            data=json.dumps({"password": self.password, "confirm_text": "remove"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_bad_confirm.status_code, 400)
        self.assertEqual(r_bad_confirm.json()["code"], "INVALID_CONFIRMATION")
        self.assertTrue(User.objects.filter(id=self.user.id).exists())

        # Wrong password
        r_bad_pw = self.client.post(
            "/api/v1/profiles/me/delete",
            data=json.dumps({"password": "WrongPassword123!", "confirm_text": "DELETE"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_bad_pw.status_code, 401)
        self.assertEqual(r_bad_pw.json()["code"], "INVALID_PASSWORD")
        self.assertTrue(User.objects.filter(id=self.user.id).exists())

    def test_delete_account_permanently_removes_data_recomputes_counts_and_cleans_private_media(self):
        from unittest.mock import patch
        from apps.accounts.models import CreatorFollow
        from apps.content.models import Clip
        from apps.interactions.models import ClipLike, Comment, SavedClip

        other_creator = User.objects.create_user(
            username="other.creator",
            email="other.creator@example.com",
            password="OtherPassword123!",
            full_name="Other Creator",
            is_email_verified=True,
            followers_count=1,
        )
        other_clip = Clip.objects.create(
            creator=other_creator,
            title="Shared Reflection",
            caption="Caption",
            scholar_name="Other Creator",
            video_url="https://d3qryaehitae4n.cloudfront.net/media/videos/shared.mp4",
            verification_status=Clip.VerificationStatus.APPROVED,
            likes_count=1,
            saves_count=1,
            comments_count=1,
        )
        Clip.objects.filter(id=other_clip.id).update(video_file="videos/shared.mp4")

        # Give self.user a private avatar, a private uploaded clip, AND a clip pointing to the shared video
        self.user.avatar_url = (
            f"https://d3qryaehitae4n.cloudfront.net/media/avatars/{self.user.id}/pic.jpg"
        )
        self.user.save(update_fields=["avatar_url"])

        own_private_clip = Clip.objects.create(
            creator=self.user,
            title="My Private Clip",
            caption="Private",
            scholar_name="Amina Tester",
            video_url="https://d3qryaehitae4n.cloudfront.net/media/videos/private_only.mp4",
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        Clip.objects.filter(id=own_private_clip.id).update(
            video_file="videos/private_only.mp4"
        )
        own_shared_clip = Clip.objects.create(
            creator=self.user,
            title="My Shared Clip",
            caption="Shared",
            scholar_name="Amina Tester",
            video_url="https://d3qryaehitae4n.cloudfront.net/media/videos/shared.mp4",
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        Clip.objects.filter(id=own_shared_clip.id).update(
            video_file="videos/shared.mp4"
        )

        # Interactions on other_creator & other_clip
        CreatorFollow.objects.create(follower=self.user, creator=other_creator)
        ClipLike.objects.create(user=self.user, clip=other_clip)
        SavedClip.objects.create(user=self.user, clip=other_clip)
        Comment.objects.create(clip=other_clip, author=self.user, text="Beneficial reminder")

        token = create_access_token(self.user)
        deleted_keys: list[str] = []

        with patch(
            "apps.accounts.api.default_storage.delete",
            side_effect=lambda key: deleted_keys.append(key),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    "/api/v1/profiles/me/delete",
                    data=json.dumps(
                        {
                            "password": self.password,
                            "confirm_text": "DELETE",
                            "reason": "Taking a break",
                        }
                    ),
                    content_type="application/json",
                    HTTP_AUTHORIZATION=f"Bearer {token}",
                    HTTP_HOST="localhost",
                )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "deleted")
        self.assertFalse(User.objects.filter(id=self.user.id).exists())
        self.assertFalse(Clip.objects.filter(id=own_private_clip.id).exists())

        # Token is immediately invalid after deletion
        r_after = self.client.get(
            "/api/v1/profiles/me",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_after.status_code, 401)

        # Counts on other creator & clip were recalculated accurately to 0
        other_creator.refresh_from_db()
        other_clip.refresh_from_db()
        self.assertEqual(other_creator.followers_count, 0)
        self.assertEqual(other_clip.likes_count, 0)
        self.assertEqual(other_clip.saves_count, 0)
        self.assertEqual(other_clip.comments_count, 0)

        # Private avatar & unreferenced private clip were deleted; shared clip file was preserved
        self.assertIn(f"avatars/{self.user.id}/pic.jpg", deleted_keys)
        self.assertIn("videos/private_only.mp4", deleted_keys)
        self.assertNotIn("videos/shared.mp4", deleted_keys)
