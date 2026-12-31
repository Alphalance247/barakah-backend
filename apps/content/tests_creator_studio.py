"""Tests for Verified Creator terminal provisioning and /api/v1/creator-studio/ unlimited direct publish."""
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from PIL import Image

from apps.accounts.auth import create_access_token
from apps.accounts.models import User
from apps.content.models import Clip
from apps.moderation.models import ModerationRun, ReviewTask


def _make_test_jpeg(name: str = "slide.jpg") -> SimpleUploadedFile:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(15, 92, 77)).save(buf, format="JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")


class VerifiedCreatorStudioTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._storage_override = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {
                        "location": str(Path(self._tmp_dir.name) / "media"),
                        "base_url": "/media/",
                    },
                },
                "quarantine": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {
                        "location": str(Path(self._tmp_dir.name) / "quarantine"),
                    },
                },
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
                },
            }
        )
        self._storage_override.enable()
        self.addCleanup(self._storage_override.disable)
        self.addCleanup(self._tmp_dir.cleanup)
        self.client = Client()

    def tearDown(self):
        cache.clear()

    def test_management_command_creates_promotes_and_revokes_verified_creator(self):
        out = io.StringIO()
        call_command(
            "create_verified_creator",
            email="studio.creator@example.com",
            username="ustadh_bilal",
            name="Ustadh Bilal",
            password="StudioPassword123!",
            stdout=out,
        )

        creator = User.objects.get(email="studio.creator@example.com")
        self.assertEqual(creator.username, "ustadh_bilal")
        self.assertEqual(creator.full_name, "Ustadh Bilal")
        self.assertTrue(creator.is_verified_creator)
        self.assertEqual(creator.role, User.Role.SCHOLAR)
        self.assertEqual(creator.trust_level, User.TrustLevel.TRUSTED)
        self.assertTrue(creator.is_email_verified)
        self.assertTrue(creator.onboarding_completed)
        self.assertTrue(creator.check_password("StudioPassword123!"))

        # Missing --username when creating a brand-new creator fails cleanly
        with self.assertRaises(CommandError):
            call_command(
                "create_verified_creator",
                email="no.handle@example.com",
                name="No Handle",
                stdout=io.StringIO(),
            )

        # Revoking removes access and bumps token_version
        old_tv = creator.token_version
        call_command(
            "create_verified_creator",
            email="studio.creator@example.com",
            revoke=True,
            stdout=io.StringIO(),
        )
        creator.refresh_from_db()
        self.assertFalse(creator.is_verified_creator)
        self.assertGreater(creator.token_version, old_tv)

    def test_regular_user_is_blocked_from_creator_studio_login_and_endpoints(self):
        regular = User.objects.create_user(
            username="regular_user",
            email="regular@example.com",
            password="RegularPassword123!",
            full_name="Regular User",
            is_email_verified=True,
            is_verified_creator=False,
        )

        # Regular user cannot log into Creator Studio
        r_login = self.client.post(
            "/api/v1/creator-studio/login",
            data=json.dumps(
                {"email": regular.email, "password": "RegularPassword123!"}
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_login.status_code, 401)
        self.assertEqual(r_login.json()["code"], "INVALID_CREDENTIALS")

        # Even with a valid normal Bearer token, regular user gets 403 on studio endpoints
        token = create_access_token(regular)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}", "HTTP_HOST": "localhost"}

        r_sess = self.client.get("/api/v1/creator-studio/session", **headers)
        self.assertEqual(r_sess.status_code, 200)
        self.assertFalse(r_sess.json()["authenticated"])

        r_up = self.client.post(
            "/api/v1/creator-studio/upload-media",
            data={"file": _make_test_jpeg()},
            **headers,
        )
        self.assertEqual(r_up.status_code, 403)
        self.assertEqual(r_up.json()["code"], "VERIFIED_CREATOR_REQUIRED")

        r_pub = self.client.post(
            "/api/v1/creator-studio/publish",
            data=json.dumps(
                {
                    "format": "POST",
                    "caption": "Blocked regular user",
                    "upload_ids": ["00000000-0000-0000-0000-000000000000"],
                    "topics": ["Quran Tadabbur"],
                }
            ),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(r_pub.status_code, 403)
        self.assertEqual(r_pub.json()["code"], "VERIFIED_CREATOR_REQUIRED")

    def test_verified_creator_publishes_directly_bypassing_ai_and_limits(self):
        call_command(
            "create_verified_creator",
            email="verified.beta@example.com",
            username="verinoor_curated",
            name="Verinoor Curated",
            password="BetaCreatorPass123!",
            stdout=io.StringIO(),
        )

        # 1. Login via dedicated studio endpoint
        r_login = self.client.post(
            "/api/v1/creator-studio/login",
            data=json.dumps(
                {
                    "email": "verified.beta@example.com",
                    "password": "BetaCreatorPass123!",
                }
            ),
            content_type="application/json",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_login.status_code, 200)
        self.assertEqual(r_login.json()["creator"]["username"], "verinoor_curated")
        self.assertIn("barakah_http_token", r_login.cookies)

        # 2. Session check returns authenticated creator (without leaking email)
        r_sess = self.client.get("/api/v1/creator-studio/session", HTTP_HOST="localhost")
        self.assertEqual(r_sess.status_code, 200)
        self.assertTrue(r_sess.json()["authenticated"])
        self.assertNotIn("email", r_sess.json()["creator"])

        # 3. Upload + direct publish bypasses Gemini AI completely (assert classify never called!)
        with patch(
            "apps.moderation.ai.client.classify",
            side_effect=AssertionError("AI moderation must NOT run for Creator Studio"),
        ), patch(
            "apps.moderation.ai.client.classify_text_only",
            side_effect=AssertionError("AI text moderation must NOT run for Creator Studio"),
        ):
            r_up = self.client.post(
                "/api/v1/creator-studio/upload-media",
                data={"file": _make_test_jpeg("reminder.jpg")},
                HTTP_HOST="localhost",
            )
            self.assertEqual(r_up.status_code, 200)
            upload_id = r_up.json()["upload_id"]

            r_pub = self.client.post(
                "/api/v1/creator-studio/publish",
                data=json.dumps(
                    {
                        "format": "POST",
                        "caption": "Verily, with hardship comes ease.",
                        "upload_ids": [upload_id],
                        "topics": ["Quran Tadabbur"],
                        "quran_reference": "Surah Ash-Sharh 94:6",
                    }
                ),
                content_type="application/json",
                HTTP_HOST="localhost",
            )

        self.assertEqual(r_pub.status_code, 200)
        data = r_pub.json()
        self.assertEqual(data["status"], "published")
        self.assertEqual(data["verification_status"], Clip.VerificationStatus.APPROVED)
        self.assertEqual(data["creator_username"], "verinoor_curated")

        # Confirm clip is live with zero AI ModerationRun or human ReviewTask rows
        clip = Clip.objects.get(id=data["clip_id"])
        self.assertEqual(clip.verification_status, Clip.VerificationStatus.APPROVED)
        self.assertEqual(ModerationRun.objects.filter(clip=clip).count(), 0)
        self.assertEqual(ReviewTask.objects.filter(clip=clip).count(), 0)

        # 4. Recent list includes the newly published clip
        r_recent = self.client.get("/api/v1/creator-studio/recent", HTTP_HOST="localhost")
        self.assertEqual(r_recent.status_code, 200)
        recent_ids = [item["id"] for item in r_recent.json()]
        self.assertIn(str(clip.id), recent_ids)
