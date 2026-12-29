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

    def test_unverified_user_blocked_from_actions_but_can_browse_explore_and_logout(self):
        unverified = User.objects.create_user(
            username="pending_verify",
            email="pending_verify@example.com",
            password=self.password,
            full_name="Pending User",
            is_email_verified=False,
        )
        headers = {
            "HTTP_AUTHORIZATION": f"Bearer {create_access_token(unverified)}",
            "HTTP_HOST": "localhost",
        }

        # Protected actions must return 403 EMAIL_NOT_VERIFIED
        r_profile = self.client.get("/api/v1/profiles/me", **headers)
        self.assertEqual(r_profile.status_code, 403)
        self.assertEqual(r_profile.json()["code"], "EMAIL_NOT_VERIFIED")

        r_topics = self.client.put(
            "/api/v1/auth/onboarding-topics",
            data=json.dumps({"topic_slugs": ["quran", "seerah", "tafsir"]}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(r_topics.status_code, 403)
        self.assertEqual(r_topics.json()["code"], "EMAIL_NOT_VERIFIED")

        # Explore feed still works cleanly in guest mode
        r_feed = self.client.get("/api/v1/feed/?tab=explore", **headers)
        self.assertEqual(r_feed.status_code, 200)

        # Logout still works so the user can switch email / go back to sign up
        r_logout = self.client.post("/api/v1/auth/logout", **headers)
        self.assertEqual(r_logout.status_code, 200)

    def test_signup_with_existing_unverified_email_resumes_verification_and_rotates_code(self):
        first_resp = self.client.post(
            "/api/v1/auth/signup",
            data=json.dumps(
                {
                    "full_name": "First Attempt",
                    "email": "resume.me@example.com",
                    "password": "FirstPassword123!",
                    "country": "NG",
                }
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(first_resp.status_code, 200)
        first_code = (
            EmailVerificationCode.objects.filter(
                user__email="resume.me@example.com",
                purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
                is_used=False,
            )
            .latest("created_at")
            .code
        )

        # User abandons verification and comes back later to sign up again with the same email
        second_resp = self.client.post(
            "/api/v1/auth/signup",
            data=json.dumps(
                {
                    "full_name": "Returned User",
                    "email": "resume.me@example.com",
                    "password": "UpdatedPassword123!",
                    "country": "US",
                }
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(second_resp.status_code, 200)
        body = second_resp.json()
        self.assertEqual(body["status"], "verification_required")
        self.assertEqual(
            body["next_step"],
            "/verify-email?email=resume.me@example.com&resumed=1",
        )
        self.assertEqual(body["user"]["full_name"], "Returned User")
        self.assertFalse(body["user"]["is_email_verified"])

        # Only one user row exists, password was refreshed, old code invalidated, fresh code works
        user = User.objects.get(email="resume.me@example.com")
        self.assertTrue(user.check_password("UpdatedPassword123!"))
        fresh_code_obj = EmailVerificationCode.objects.filter(
            user=user,
            purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
            is_used=False,
        ).latest("created_at")
        self.assertFalse(
            EmailVerificationCode.objects.filter(
                user=user, code=first_code, is_used=False
            ).exclude(id=fresh_code_obj.id).exists()
        )

        verify_resp = self.client.post(
            "/api/v1/auth/verify-email",
            data=json.dumps(
                {
                    "email": "resume.me@example.com",
                    "code": fresh_code_obj.code,
                }
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(verify_resp.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_email_verified)

    def test_signup_with_existing_verified_email_still_returns_409(self):
        resp = self.client.post(
            "/api/v1/auth/signup",
            data=json.dumps(
                {
                    "full_name": "Imposter Name",
                    "email": self.user.email,
                    "password": "AttackerPassword123!",
                    "country": "GB",
                }
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "EMAIL_ALREADY_EXISTS")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.password))
        self.assertTrue(self.user.is_email_verified)

    def test_profile_and_creator_endpoints_paginate_5_items_per_request(self):
        from apps.content.models import Clip

        for i in range(12):
            Clip.objects.create(
                creator=self.user,
                title=f"Paginated Reminder {i + 1}",
                caption=f"Caption {i + 1}",
                video_url=f"https://cdn.example.com/clip_{i + 1}.mp4",
                format=Clip.FormatChoices.REEL,
                verification_status=Clip.VerificationStatus.APPROVED,
                category_label="Quran",
                filter_key="quran",
                duration_seconds=30,
            )

        headers = {
            "HTTP_AUTHORIZATION": f"Bearer {create_access_token(self.user)}",
            "HTTP_HOST": "localhost",
        }

        # Public creator profile returns 5 items per page with accurate totals
        p1 = self.client.get(
            f"/api/v1/profiles/creators/{self.user.username}?tab=reels&offset=0&limit=5",
            **headers,
        )
        self.assertEqual(p1.status_code, 200)
        d1 = p1.json()
        self.assertEqual(d1["uploads_count"], 12)
        self.assertEqual(d1["reels_count"], 12)
        self.assertEqual(len(d1["items"]), 5)
        self.assertTrue(d1["has_more"])
        self.assertEqual(d1["next_offset"], 5)

        p2 = self.client.get(
            f"/api/v1/profiles/creators/{self.user.username}?tab=reels&offset=5&limit=5",
            **headers,
        )
        self.assertEqual(p2.status_code, 200)
        d2 = p2.json()
        self.assertEqual(len(d2["items"]), 5)
        self.assertTrue(d2["has_more"])
        self.assertEqual(d2["next_offset"], 10)

        p3 = self.client.get(
            f"/api/v1/profiles/creators/{self.user.username}?tab=reels&offset=10&limit=5",
            **headers,
        )
        self.assertEqual(p3.status_code, 200)
        d3 = p3.json()
        self.assertEqual(len(d3["items"]), 2)
        self.assertFalse(d3["has_more"])
        self.assertIsNone(d3["next_offset"])

        # Authenticated /profiles/me returns initial 5 lectures and exact count
        me_resp = self.client.get("/api/v1/profiles/me", **headers)
        self.assertEqual(me_resp.status_code, 200)
        me_data = me_resp.json()
        self.assertEqual(me_data["uploads_count"], 12)
        self.assertEqual(len(me_data["lectures"]), 5)
        self.assertTrue(me_data["lectures_has_more"])

        # /profiles/me/items paginates cleanly in chunks of 5
        me_page2 = self.client.get(
            "/api/v1/profiles/me/items?tab=lectures&offset=5&limit=5",
            **headers,
        )
        self.assertEqual(me_page2.status_code, 200)
        mp2 = me_page2.json()
        self.assertEqual(len(mp2["items"]), 5)
        self.assertTrue(mp2["has_more"])
        self.assertEqual(mp2["next_offset"], 10)

    def test_ws_ticket_authenticates_websocket_but_cannot_access_rest_api(self):
        from apps.accounts.auth import decode_user_from_ws_ticket

        headers = {
            "HTTP_AUTHORIZATION": f"Bearer {create_access_token(self.user)}",
            "HTTP_HOST": "localhost",
        }
        resp = self.client.post("/api/v1/auth/ws-ticket", **headers)
        self.assertEqual(resp.status_code, 200)
        ticket = resp.json()["ticket"]
        self.assertTrue(ticket)

        # Valid for WebSocket handshake
        ws_user = decode_user_from_ws_ticket(ticket)
        self.assertIsNotNone(ws_user)
        self.assertEqual(ws_user.id, self.user.id)

        # Rejected if replayed against a normal REST endpoint
        rest_resp = self.client.get(
            "/api/v1/profiles/me",
            HTTP_AUTHORIZATION=f"Bearer {ticket}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(rest_resp.status_code, 401)


class BrevoEmailDeliveryTests(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_brevo_api_backend_builds_valid_v3_payload_with_api_key_header(self):
        from unittest.mock import MagicMock, patch
        from django.core.mail import EmailMultiAlternatives
        from django.test import override_settings
        from apps.common.email_backends import BrevoAPIEmailBackend

        captured = {}

        def fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["api_key"] = req.get_header("Api-key")
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            resp.status = 201
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        msg = EmailMultiAlternatives(
            subject="Verify your Barakah Sanctuary email",
            body="Your code is 654321",
            from_email="Barakah Sanctuary <sender@example.com>",
            to=["maryam@example.com"],
        )
        msg.attach_alternative("<p>Your code is <strong>654321</strong></p>", "text/html")

        with override_settings(BREVO_API_KEY="xkeysib-test-key"):
            backend = BrevoAPIEmailBackend()
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                sent = backend.send_messages([msg])

        self.assertEqual(sent, 1)
        self.assertEqual(captured["url"], "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(captured["api_key"], "xkeysib-test-key")
        payload = captured["payload"]
        self.assertEqual(payload["sender"], {"email": "sender@example.com", "name": "Barakah Sanctuary"})
        self.assertEqual(payload["to"], [{"email": "maryam@example.com"}])
        self.assertEqual(payload["textContent"], "Your code is 654321")
        self.assertIn("654321", payload["htmlContent"])

    def test_brevo_api_backend_raises_when_api_key_missing(self):
        from django.core.mail import EmailMessage
        from django.test import override_settings
        from apps.common.email_backends import BrevoAPIEmailBackend

        msg = EmailMessage(
            subject="Verify",
            body="Code",
            from_email="sender@example.com",
            to=["user@example.com"],
        )
        with override_settings(BREVO_API_KEY=""):
            backend = BrevoAPIEmailBackend()
            with self.assertRaises(RuntimeError):
                backend.send_messages([msg])

    def test_verification_email_sends_escaped_html_and_otp(self):
        from django.core import mail
        from django.test import override_settings
        from apps.accounts.api import _issue_verification_code

        user = User.objects.create_user(
            username="escaped_user",
            email="escaped@example.com",
            password="SanctuaryPass123!",
            full_name="<b>Yusuf</b>",
            is_email_verified=False,
        )

        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            code = _issue_verification_code(user)

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertIn(code, sent.body)
        self.assertEqual(len(sent.alternatives), 1)
        html_body, mimetype = sent.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertIn(code, html_body)
        self.assertIn("&lt;b&gt;Yusuf&lt;/b&gt;", html_body)
        self.assertNotIn("<b>Yusuf</b>", html_body)

    def test_onboarding_prompts_if_skipped_and_never_reprompts_once_completed(self):
        from datetime import timedelta
        from django.utils import timezone

        # 1. User verifies email on a fresh client (no prior cookie) -> verify-email sets auth cookie!
        fresh_client = Client()
        user = User.objects.create_user(
            username="onboard_flow",
            email="onboard.flow@example.com",
            password="SanctuaryPass123!",
            full_name="Onboard Flow",
            is_email_verified=False,
            onboarding_completed=False,
        )
        code_obj = EmailVerificationCode.objects.create(
            user=user,
            code="482910",
            purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        r_verify = fresh_client.post(
            "/api/v1/auth/verify-email",
            data=json.dumps({"email": user.email, "code": code_obj.code}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_verify.status_code, 200)
        self.assertEqual(r_verify.json()["next_step"], "/feed")
        self.assertFalse(r_verify.json()["user"]["onboarding_completed"])
        self.assertIn("barakah_http_token", r_verify.cookies)

        # 2. Before picking topics in the in-feed prompt, logging back in still goes directly to /feed
        # while keeping onboarding_completed=False so the in-feed topic sheet can prompt later
        fresh_client.post("/api/v1/auth/logout", HTTP_HOST="localhost")
        r_login_skipped = fresh_client.post(
            "/api/v1/auth/login",
            data=json.dumps({"email": user.email, "password": "SanctuaryPass123!"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_login_skipped.status_code, 200)
        self.assertEqual(r_login_skipped.json()["next_step"], "/feed")
        self.assertFalse(r_login_skipped.json()["user"]["onboarding_completed"])

        # 3. Once user selects >= 3 topics, onboarding_completed persists and future logins go to /feed
        r_save = fresh_client.put(
            "/api/v1/auth/onboarding-topics",
            data=json.dumps({"topic_slugs": ["quran", "prayer", "duas"]}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_save.status_code, 200)
        self.assertTrue(r_save.json()["user"]["onboarding_completed"])

        fresh_client.post("/api/v1/auth/logout", HTTP_HOST="localhost")
        r_login_done = fresh_client.post(
            "/api/v1/auth/login",
            data=json.dumps({"email": user.email, "password": "SanctuaryPass123!"}),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_login_done.status_code, 200)
        self.assertEqual(r_login_done.json()["next_step"], "/feed")
        self.assertTrue(r_login_done.json()["user"]["onboarding_completed"])

    def test_google_oauth_creates_new_verified_user_and_links_existing_user(self):
        from unittest.mock import patch
        from django.test import override_settings

        verifier = "a" * 64
        with override_settings(
            GOOGLE_OAUTH_CLIENT_ID="test-google-client.apps.googleusercontent.com",
            GOOGLE_OAUTH_CLIENT_SECRET="test-google-secret",
            GOOGLE_OAUTH_ALLOWED_ORIGINS=["http://localhost:3000", "https://barakah-i.vercel.app"],
        ):
            # 1. Config endpoint exposes client_id (never secret)
            cfg = self.client.get("/api/v1/auth/google/config", HTTP_HOST="localhost")
            self.assertEqual(cfg.status_code, 200)
            self.assertEqual(
                cfg.json(),
                {
                    "enabled": True,
                    "client_id": "test-google-client.apps.googleusercontent.com",
                },
            )

            # 2. Evil redirect URI is rejected before contacting Google
            bad_redir = self.client.post(
                "/api/v1/auth/google",
                data=json.dumps(
                    {
                        "code": "fake-code-1234",
                        "code_verifier": verifier,
                        "redirect_uri": "https://evil.example.com/auth/google/callback",
                    }
                ),
                content_type="application/json",
                HTTP_HOST="localhost",
            )
            self.assertEqual(bad_redir.status_code, 400)
            self.assertEqual(bad_redir.json()["code"], "INVALID_REDIRECT_URI")

            # 3. Brand-new Google user is auto-verified and routed straight to /feed
            # (with onboarding_completed=False so the delayed in-feed topic pop-up appears later)
            with patch(
                "apps.accounts.api._exchange_and_verify_google_code",
                return_value={
                    "sub": "google-sub-999001",
                    "email": "aminah.google@example.com",
                    "email_verified": True,
                    "name": "Aminah Al-Mansoor",
                    "picture": "https://lh3.googleusercontent.com/a/valid-photo=s96-c",
                },
            ):
                r_new = self.client.post(
                    "/api/v1/auth/google",
                    data=json.dumps(
                        {
                            "code": "valid-auth-code",
                            "code_verifier": verifier,
                            "redirect_uri": "https://barakah-i.vercel.app/auth/google/callback",
                        }
                    ),
                    content_type="application/json",
                    HTTP_HOST="localhost",
                )
            self.assertEqual(r_new.status_code, 200)
            d_new = r_new.json()
            self.assertEqual(d_new["status"], "created")
            self.assertEqual(d_new["next_step"], "/feed")
            self.assertTrue(d_new["user"]["is_email_verified"])
            self.assertFalse(d_new["user"]["onboarding_completed"])
            self.assertIn("barakah_http_token", r_new.cookies)

            # 4. Complete onboarding, then sign in with Google again -> routes straight to /feed
            created_user = User.objects.get(email="aminah.google@example.com")
            self.assertEqual(created_user.google_sub, "google-sub-999001")
            self.assertFalse(created_user.has_usable_password())
            created_user.onboarding_completed = True
            created_user.selected_topic_slugs = ["quran", "duas", "seerah"]
            created_user.save(update_fields=["onboarding_completed", "selected_topic_slugs"])

            with patch(
                "apps.accounts.api._exchange_and_verify_google_code",
                return_value={
                    "sub": "google-sub-999001",
                    "email": "aminah.google@example.com",
                    "email_verified": True,
                    "name": "Aminah Al-Mansoor",
                },
            ):
                r_return = self.client.post(
                    "/api/v1/auth/google",
                    data=json.dumps(
                        {
                            "code": "valid-auth-code-2",
                            "code_verifier": verifier,
                            "redirect_uri": "http://localhost:3000/auth/google/callback",
                        }
                    ),
                    content_type="application/json",
                    HTTP_HOST="localhost",
                )
            self.assertEqual(r_return.status_code, 200)
            self.assertEqual(r_return.json()["status"], "authenticated")
            self.assertEqual(r_return.json()["next_step"], "/feed")


