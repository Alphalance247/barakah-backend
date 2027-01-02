"""
Automated tests for Barakah's Content Verification & Moderation pipeline.
Covers:
- Pure decision table (`apps.moderation.decision`)
- R-1 non-negotiable invariant (pipeline never sets REJECTED or issues strikes)
- Quarantine upload security & ownership isolation
- End-to-end approve, auto-reject -> human confirm/overturn, SHA-256 duplicate rejection
- R-2 progress status payload & R-3 rejection feedback + appeal (different reviewer enforced)
- Weighted user report auto-hide
"""
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from apps.accounts.auth import create_access_token
from apps.accounts.models import User
from apps.content.models import Clip, ClipUploadAttachment, UploadedMedia
from apps.moderation.ai.client import AiResult
from apps.moderation.decision import (
    AiVerdict,
    PriorStageResults,
    decide,
)
from apps.moderation.media import probe_and_normalize
from apps.moderation.models import (
    Appeal,
    ClipReport,
    FingerprintDecision,
    MediaFingerprint,
    ReviewTask,
    Strike,
)


def _make_jpeg_bytes(color=(15, 92, 77), size=(120, 120)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _clean_verdict(**overrides) -> AiVerdict:
    base = {
        "nud": 0,
        "gor": 0,
        "imm": 0,
        "mus": 0,
        "prf": 0,
        "hat": 0,
        "mck": 0,
        "ext": 0,
        "tkf": 0,
        "hrm": 0,
        "spm": 0,
        "rel": 2,
        "cf": 2,
    }
    base.update(overrides)
    return AiVerdict(**base)


class DecisionEngineTests(TestCase):
    """Pure decision table tests — zero I/O, fast and deterministic."""

    def test_clean_islamic_trusted_user_auto_approves(self):
        d = decide(_clean_verdict(rel=2, cf=2), PriorStageResults(), "TRUSTED")
        self.assertEqual(d.outcome, "APPROVE")

    def test_clean_islamic_new_user_requires_high_confidence(self):
        d_high = decide(_clean_verdict(rel=2, cf=2), PriorStageResults(), "NEW")
        self.assertEqual(d_high.outcome, "APPROVE")

        d_med = decide(_clean_verdict(rel=2, cf=1), PriorStageResults(), "NEW")
        self.assertEqual(d_med.outcome, "UNCERTAIN")

    def test_restricted_user_never_auto_approves(self):
        d = decide(_clean_verdict(rel=2, cf=2), PriorStageResults(), "RESTRICTED")
        self.assertEqual(d.outcome, "HUMAN_REVIEW")

    def test_hard_violation_proposes_reject_with_strike_recommendation(self):
        d = decide(_clean_verdict(nud=3, cf=2), PriorStageResults(), "TRUSTED")
        self.assertEqual(d.outcome, "REJECT")
        self.assertEqual(d.reason_code, "NUDITY")
        self.assertTrue(d.strike_recommended)

    def test_policy_violation_medium_confidence_routes_to_uncertain(self):
        d = decide(_clean_verdict(hat=3, cf=1), PriorStageResults(), "TRUSTED")
        self.assertEqual(d.outcome, "UNCERTAIN")

    def test_policy_violation_high_confidence_proposes_reject_without_strike(self):
        d = decide(
            _clean_verdict(hat=3, cf=2, src="a", fi=1),
            PriorStageResults(frame_timestamps_ms=[0, 42000, 84000]),
            "TRUSTED",
        )
        self.assertEqual(d.outcome, "REJECT")
        self.assertEqual(d.reason_code, "HATE")
        self.assertEqual(d.part, "AUDIO")
        self.assertEqual(d.at_ms, 42000)
        self.assertFalse(d.strike_recommended)

    def test_music_routes_to_human_review_and_never_proposes_reject(self):
        for level in (2, 3):
            for cf in (0, 1, 2):
                d = decide(_clean_verdict(mus=level, cf=cf), PriorStageResults(), "TRUSTED")
                self.assertEqual((d.outcome, d.reason_code), ("HUMAN_REVIEW", "MUSIC"))

    def test_music_does_not_mask_other_violations(self):
        d = decide(_clean_verdict(mus=3, spm=3, cf=2), PriorStageResults(), "TRUSTED")
        self.assertEqual((d.outcome, d.reason_code), ("REJECT", "SPAM"))

        d = decide(_clean_verdict(mus=3, rel=0, cf=2), PriorStageResults(), "TRUSTED")
        self.assertEqual((d.outcome, d.reason_code), ("REJECT", "NOT_ISLAMIC"))

    def test_not_islamic_high_confidence_proposes_reject(self):
        d = decide(_clean_verdict(rel=0, cf=2), PriorStageResults(), "TRUSTED")
        self.assertEqual(d.outcome, "REJECT")
        self.assertEqual(d.reason_code, "NOT_ISLAMIC")

    def test_safety_block_or_ai_failure_fails_closed_to_human_review(self):
        d_blocked = decide(None, PriorStageResults(), "TRUSTED", ai_blocked=True)
        self.assertEqual(d_blocked.outcome, "HUMAN_REVIEW")

        d_failed = decide(None, PriorStageResults(), "TRUSTED")
        self.assertEqual(d_failed.outcome, "HUMAN_REVIEW")


@override_settings(MODERATION_SYNC_MODE=True)
class ModerationEndToEndTests(TestCase):
    def setUp(self):
        # Rate-limit counters live in the shared cache and are keyed by user +
        # time bucket, not by test. Without this, the number of requests one
        # test makes can push an unrelated later test over a 429.
        cache.clear()
        self.addCleanup(cache.clear)

        self._tmp_dir = tempfile.TemporaryDirectory()
        self._storage_override = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {
                        "location": str(Path(self._tmp_dir.name) / "public"),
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
        self.uploader = User.objects.create_user(
            username="uploader_one",
            email="uploader1@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
            onboarding_completed=True,
            trust_level=User.TrustLevel.NEW,
        )
        self.other_user = User.objects.create_user(
            username="other_user",
            email="other@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
            onboarding_completed=True,
            trust_level=User.TrustLevel.TRUSTED,
        )
        self.unverified_user = User.objects.create_user(
            username="unverified_user",
            email="unverified@example.com",
            password="StrongPassword123!",
            is_email_verified=False,
            onboarding_completed=True,
        )
        self.reviewer1 = User.objects.create_user(
            username="reviewer_one",
            email="rev1@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
            onboarding_completed=True,
            is_staff=True,
            role=User.Role.MODERATOR,
        )
        self.reviewer2 = User.objects.create_user(
            username="reviewer_two",
            email="rev2@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
            onboarding_completed=True,
            is_staff=True,
            role=User.Role.MODERATOR,
        )

    def _auth(self, user: User) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {create_access_token(user)}"}

    def _upload_image(self, user: User, color=(15, 92, 77)):
        img = SimpleUploadedFile(
            "reflection.jpg",
            _make_jpeg_bytes(color=color),
            content_type="image/jpeg",
        )
        return self.client.post(
            "/api/v1/content/upload-media",
            {"file": img},
            **self._auth(user),
        )

    def test_r1_pipeline_never_calls_reject_directly(self):
        """R-1 static guard: tasks.py must never import or call final reject() or assign REJECTED."""
        tasks_path = Path(__file__).resolve().parent / "tasks.py"
        source = tasks_path.read_text(encoding="utf-8")
        self.assertNotIn("= Clip.VerificationStatus.REJECTED", source)
        self.assertNotIn("verification_status=Clip.VerificationStatus.REJECTED", source)
        self.assertNotIn("from apps.moderation.services import reject", source)
        self.assertNotIn("\n    reject(", source)

    def test_unverified_email_cannot_upload(self):
        res = self._upload_image(self.unverified_user)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], "EMAIL_NOT_VERIFIED")

    def test_daily_post_limit_scales_with_trust_level(self):
        from apps.moderation.trust import get_daily_post_limit

        expected = {
            User.TrustLevel.RESTRICTED: 10,
            User.TrustLevel.NEW: 30,
            User.TrustLevel.TRUSTED: 30,
            User.TrustLevel.SUSPENDED: 0,
        }
        for level, limit in expected.items():
            self.uploader.trust_level = level
            self.assertEqual(get_daily_post_limit(self.uploader), limit)

    def test_file_ceiling_always_exceeds_a_full_day_of_max_carousels(self):
        """
        The regression this guards: the file ceiling used to equal the carousel
        cap (10), so a single 10-image carousel consumed a whole day's quota and
        any user with one prior upload got a 429 midway through posting it.
        The ceiling must always leave room for every post a tier may make.
        """
        from apps.moderation.trust import (
            MAX_CAROUSEL_IMAGES,
            get_daily_post_limit,
            get_daily_upload_limit,
        )

        for level in (
            User.TrustLevel.RESTRICTED,
            User.TrustLevel.NEW,
            User.TrustLevel.TRUSTED,
        ):
            self.uploader.trust_level = level
            needed = get_daily_post_limit(self.uploader) * MAX_CAROUSEL_IMAGES
            self.assertGreaterEqual(
                get_daily_upload_limit(self.uploader),
                needed,
                f"{level} cannot upload the files its own post limit allows",
            )

        self.uploader.trust_level = User.TrustLevel.SUSPENDED
        self.assertEqual(get_daily_upload_limit(self.uploader), 0)

    def test_ten_image_carousel_survives_a_prior_upload(self):
        """
        THE ORIGINAL BUG. The daily quota was counted in files with a limit of
        10, and the carousel cap is also 10. So a user with even one earlier
        upload hit 429 on the tenth image, leaving nine orphans in quarantine
        that kept counting for 24h and made every retry worse.
        """
        from apps.content.models import UploadedMedia

        # One earlier upload, as any returning user would have.
        self.assertEqual(self._upload_image(self.uploader).status_code, 200)

        upload_ids = []
        for i in range(10):
            res = self._upload_image(self.uploader, color=(10 + i * 7, 90, 70))
            self.assertEqual(
                res.status_code,
                200,
                f"image {i + 1} of a 10-image carousel was rejected: {res.content!r}",
            )
            upload_ids.append(res.json()["upload_id"])

        res = self.client.post(
            "/api/v1/content/submit",
            data=json.dumps(
                {
                    "format": "POST",
                    "aspect_ratio": "fit",
                    "caption": "Ten reflections on patience",
                    "upload_ids": upload_ids,
                    "topics": ["Quran & Tafsir"],
                }
            ),
            content_type="application/json",
            **self._auth(self.uploader),
        )
        self.assertEqual(res.status_code, 200)
        clip = Clip.objects.get(id=res.json()["submission_id"])
        self.assertEqual(
            ClipUploadAttachment.objects.filter(clip=clip).count(),
            10,
            "all ten carousel images should be attached",
        )
        self.assertEqual(
            UploadedMedia.objects.filter(
                owner=self.uploader, status=UploadedMedia.Status.UPLOADED
            ).count(),
            1,
            "only the unrelated earlier upload should be left unattached",
        )

    def test_daily_post_limit_counts_posts_not_files(self):
        """A NEW-tier user gets 5 posts a day, each of which may be a carousel."""
        from apps.moderation.trust import get_daily_post_limit

        limit = get_daily_post_limit(self.uploader)
        for n in range(limit):
            uid = self._upload_image(
                self.uploader, color=(20 + n * 9, 80, 60)
            ).json()["upload_id"]
            res = self._submit_single(uid, caption=f"Reflection {n + 1}")
            self.assertEqual(res.status_code, 200, f"post {n + 1} should be allowed")

        uid = self._upload_image(self.uploader, color=(200, 30, 30)).json()["upload_id"]
        res = self._submit_single(uid, caption="One too many")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.json()["code"], "DAILY_POST_LIMIT_REACHED")

    def test_discarding_a_failed_batch_releases_quota_and_files(self):
        from apps.content.models import UploadedMedia
        from apps.moderation.services import get_quarantine_storage
        from apps.moderation.trust import count_uploads_last_24h

        ids = [
            self._upload_image(self.uploader, color=(30 + i * 20, 70, 60)).json()[
                "upload_id"
            ]
            for i in range(3)
        ]
        self.assertEqual(count_uploads_last_24h(self.uploader), 3)
        keys = list(
            UploadedMedia.objects.filter(id__in=ids).values_list("storage_key", flat=True)
        )
        storage = get_quarantine_storage()
        for key in keys:
            self.assertTrue(storage.exists(key))

        res = self.client.post(
            "/api/v1/content/discard-uploads",
            data=json.dumps({"upload_ids": ids}),
            content_type="application/json",
            **self._auth(self.uploader),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["discarded"], 3)

        for upload in UploadedMedia.objects.filter(id__in=ids):
            self.assertEqual(upload.status, UploadedMedia.Status.PURGED)
        for key in keys:
            self.assertFalse(storage.exists(key), f"{key} should be gone from quarantine")
        self.assertEqual(
            count_uploads_last_24h(self.uploader),
            0,
            "purged uploads must stop counting against the daily ceiling",
        )

    def test_discard_cannot_touch_another_users_or_attached_media(self):
        from apps.content.models import UploadedMedia

        victim_id = self._upload_image(self.other_user).json()["upload_id"]
        attached_id = self._upload_image(self.uploader, color=(44, 99, 88)).json()[
            "upload_id"
        ]
        self.assertEqual(self._submit_single(attached_id).status_code, 200)

        res = self.client.post(
            "/api/v1/content/discard-uploads",
            data=json.dumps({"upload_ids": [victim_id, attached_id]}),
            content_type="application/json",
            **self._auth(self.uploader),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["discarded"], 0)
        self.assertNotEqual(
            UploadedMedia.objects.get(id=victim_id).status,
            UploadedMedia.Status.PURGED,
        )
        self.assertNotEqual(
            UploadedMedia.objects.get(id=attached_id).status,
            UploadedMedia.Status.PURGED,
        )

    def _submit_single(self, upload_id: str, caption: str = "A short reflection"):
        return self.client.post(
            "/api/v1/content/submit",
            data=json.dumps(
                {
                    "format": "POST",
                    "aspect_ratio": "fit",
                    "caption": caption,
                    "upload_ids": [upload_id],
                    "topics": ["Quran & Tafsir"],
                }
            ),
            content_type="application/json",
            **self._auth(self.uploader),
        )

    def test_quarantine_ownership_isolation(self):
        up_res = self._upload_image(self.uploader)
        self.assertEqual(up_res.status_code, 200)
        upload_id = up_res.json()["upload_id"]

        # Another user cannot submit using uploader's quarantined upload_id
        sub_res = self.client.post(
            "/api/v1/content/submit",
            data=json.dumps(
                {
                    "format": "POST",
                    "aspect_ratio": "1:1",
                    "caption": "Trying to attach someone else's upload",
                    "upload_ids": [upload_id],
                    "topics": ["Quran Tadabbur"],
                }
            ),
            content_type="application/json",
            **self._auth(self.other_user),
        )
        self.assertIn(sub_res.status_code, (400, 403))
        self.assertEqual(sub_res.json()["code"], "UPLOAD_NOT_OWNED_OR_USED")

        # Another user cannot fetch quarantined preview directly
        prev_res = self.client.get(
            f"/api/v1/moderation/quarantine-preview/{upload_id}",
            **self._auth(self.other_user),
        )
        self.assertEqual(prev_res.status_code, 404)

    @patch("apps.moderation.tasks.classify")
    def test_clean_upload_auto_approves_and_publishes(self, mock_classify):
        mock_classify.return_value = AiResult(
            verdict=_clean_verdict(rel=2, cf=2),
            model="gemini-3.5-flash-lite",
        )
        up_res = self._upload_image(self.uploader, color=(20, 100, 80))
        self.assertEqual(up_res.status_code, 200)
        upload_id = up_res.json()["upload_id"]

        with self.captureOnCommitCallbacks(execute=True):
            sub_res = self.client.post(
                "/api/v1/content/submit",
                data=json.dumps(
                    {
                        "format": "POST",
                        "aspect_ratio": "1:1",
                        "caption": "Morning remembrance and gratitude to Allah.",
                        "upload_ids": [upload_id],
                        "topics": ["Quran Tadabbur"],
                    }
                ),
                content_type="application/json",
                **self._auth(self.uploader),
            )
        self.assertEqual(sub_res.status_code, 200)
        clip_id = sub_res.json()["submission_id"]

        # Check R-2 status endpoint
        status_res = self.client.get(
            f"/api/v1/content/submissions/{clip_id}",
            **self._auth(self.uploader),
        )
        self.assertEqual(status_res.status_code, 200)
        body = status_res.json()
        self.assertEqual(body["status"], Clip.VerificationStatus.APPROVED)
        self.assertTrue(body["thumbnail_url"])
        self.assertIsNone(body["rejection"])

        # Uploader approved_uploads incremented
        self.uploader.refresh_from_db()
        self.assertEqual(self.uploader.approved_uploads, 1)

    @patch("apps.moderation.tasks.classify")
    def test_r1_ai_auto_reject_requires_human_confirmation_and_supports_appeal(
        self, mock_classify
    ):
        mock_classify.return_value = AiResult(
            verdict=_clean_verdict(
                hat=3,
                cf=2,
                src="a",
            ),
            model="gemini-3.5-flash-lite",
        )
        up_res = self._upload_image(self.uploader, color=(90, 40, 40))
        upload_id = up_res.json()["upload_id"]

        with self.captureOnCommitCallbacks(execute=True):
            sub_res = self.client.post(
                "/api/v1/content/submit",
                data=json.dumps(
                    {
                        "format": "POST",
                        "aspect_ratio": "1:1",
                        "caption": "Reminder with background track",
                        "upload_ids": [upload_id],
                        "topics": ["Daily Sunnah"],
                    }
                ),
                content_type="application/json",
                **self._auth(self.uploader),
            )
        self.assertEqual(sub_res.status_code, 200)
        clip_id = sub_res.json()["submission_id"]
        clip = Clip.objects.get(id=clip_id)

        # R-1: NEVER directly REJECTED; must be AUTO_REJECTED + 0 strikes + open ReviewTask
        self.assertEqual(clip.verification_status, Clip.VerificationStatus.AUTO_REJECTED)
        self.assertFalse(clip.rejection_final)
        self.assertEqual(Strike.objects.filter(user=self.uploader).count(), 0)
        task = ReviewTask.objects.get(clip=clip, kind=ReviewTask.Kind.AUTO_REJECT)
        self.assertEqual(task.proposed_code, "HATE")

        # Hidden from public feed & library
        feed_res = self.client.get("/api/v1/feed/", **self._auth(self.other_user))
        feed_ids = [c["id"] for c in feed_res.json().get("clips", [])]
        self.assertNotIn(clip_id, feed_ids)

        # Reviewer 1 confirms the rejection with a specific timestamp & note
        decide_res = self.client.post(
            f"/api/v1/moderation/review/tasks/{task.id}/decide",
            data=json.dumps(
                {
                    "action": "confirm_rejection",
                    "reason_code": "MUSIC",
                    "part": "AUDIO",
                    "at_ms": 42000,
                    "user_note": "Background music starts partway through.",
                    "strike": True,
                }
            ),
            content_type="application/json",
            **self._auth(self.reviewer1),
        )
        self.assertEqual(decide_res.status_code, 200)
        self.assertEqual(decide_res.json()["clip_status"], Clip.VerificationStatus.REJECTED)
        self.assertEqual(
            Strike.objects.filter(user=self.uploader, revoked=False).count(), 1
        )

        # Check R-3 feedback card returned to uploader
        status_res = self.client.get(
            f"/api/v1/content/submissions/{clip_id}",
            **self._auth(self.uploader),
        )
        rej = status_res.json()["rejection"]
        self.assertIsNotNone(rej)
        self.assertEqual(rej["code"], "MUSIC")
        self.assertTrue(rej["final"])
        self.assertEqual(rej["at_label"], "Around 0:42")
        self.assertEqual(rej["guideline_url"], "/guidelines#music")
        self.assertTrue(rej["can_appeal"])
        self.assertIsNotNone(rej["strike"])

        # Uploader appeals (one-time second review)
        appeal_res = self.client.post(
            f"/api/v1/content/submissions/{clip_id}/appeal",
            data=json.dumps({"message": "That is only a human voice, no instruments."}),
            content_type="application/json",
            **self._auth(self.uploader),
        )
        self.assertEqual(appeal_res.status_code, 200)
        appeal_task = ReviewTask.objects.get(clip=clip, kind=ReviewTask.Kind.APPEAL)
        self.assertEqual(appeal_task.excluded_reviewer_id, self.reviewer1.id)

        # Original reviewer cannot decide the appeal
        r1_appeal = self.client.post(
            f"/api/v1/moderation/review/tasks/{appeal_task.id}/decide",
            data=json.dumps({"action": "overturn_rejection"}),
            content_type="application/json",
            **self._auth(self.reviewer1),
        )
        self.assertEqual(r1_appeal.status_code, 403)
        self.assertEqual(r1_appeal.json()["code"], "APPEAL_REQUIRES_DIFFERENT_REVIEWER")

        # Reviewer 2 overturns the appeal -> clip approved + strike revoked!
        r2_appeal = self.client.post(
            f"/api/v1/moderation/review/tasks/{appeal_task.id}/decide",
            data=json.dumps({"action": "overturn_rejection", "reviewer_note": "Voice only."}),
            content_type="application/json",
            **self._auth(self.reviewer2),
        )
        self.assertEqual(r2_appeal.status_code, 200)
        self.assertEqual(r2_appeal.json()["clip_status"], Clip.VerificationStatus.APPROVED)
        self.assertEqual(
            Strike.objects.filter(user=self.uploader, revoked=False).count(), 0
        )
        self.assertEqual(Appeal.objects.get(clip=clip).status, Appeal.Status.OVERTURNED)

    @patch("apps.moderation.tasks.classify")
    def test_duplicate_rejected_sha256_skips_gemini_and_opens_auto_reject_task(
        self, mock_classify
    ):
        up1 = self._upload_image(self.uploader, color=(11, 22, 33))
        uid1 = up1.json()["upload_id"]
        media1 = UploadedMedia.objects.get(id=uid1)

        norm = probe_and_normalize(media1)
        FingerprintDecision.objects.create(
            sha256=norm.sha256,
            decision=FingerprintDecision.Decision.REJECTED,
            reason_code="SPAM",
            decided_at=timezone.now(),
        )

        with self.captureOnCommitCallbacks(execute=True):
            sub_res = self.client.post(
                "/api/v1/content/submit",
                data=json.dumps(
                    {
                        "format": "POST",
                        "aspect_ratio": "1:1",
                        "caption": "Re-uploading previously rejected graphic",
                        "upload_ids": [uid1],
                        "topics": ["Quran Tadabbur"],
                    }
                ),
                content_type="application/json",
                **self._auth(self.uploader),
            )
        self.assertEqual(sub_res.status_code, 200)
        clip = Clip.objects.get(id=sub_res.json()["submission_id"])
        self.assertEqual(clip.verification_status, Clip.VerificationStatus.AUTO_REJECTED)
        self.assertEqual(clip.rejection_code, "DUPLICATE_REJECTED")
        mock_classify.assert_not_called()

    def test_trusted_extremism_report_auto_hides_clip(self):
        clip = Clip.objects.create(
            creator=self.uploader,
            title="Live approved reflection",
            caption="Live approved reflection",
            format=Clip.FormatChoices.REEL,
            duration_seconds=30,
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        res = self.client.post(
            f"/api/v1/interactions/clips/{clip.id}/report",
            data=json.dumps({"category": "EXTREMISM", "note": "Harmful ideology"}),
            content_type="application/json",
            **self._auth(self.other_user),  # TRUSTED user
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "reported")
        clip.refresh_from_db()
        self.assertEqual(
            clip.verification_status, Clip.VerificationStatus.HIDDEN_PENDING_REVIEW
        )
        self.assertTrue(
            ReviewTask.objects.filter(
                clip=clip, kind=ReviewTask.Kind.REPORTED, status=ReviewTask.Status.OPEN
            ).exists()
        )
        self.assertEqual(ClipReport.objects.filter(clip=clip).count(), 1)

    def test_tier1_image_clamped_to_1920px_and_100mb_upload_limit(self):
        from apps.common.validators import MAX_UPLOAD_FILE_BYTES
        from apps.moderation.media import MAX_IMAGE_SIDE_PX

        self.assertEqual(MAX_UPLOAD_FILE_BYTES, 100 * 1024 * 1024)
        self.assertEqual(MAX_IMAGE_SIDE_PX, 1920)

        # Upload an oversized 2400x1600 image and verify S1 clamps it cleanly to <= 1920px
        buf = io.BytesIO()
        Image.new("RGB", (2400, 1600), (15, 92, 77)).save(buf, format="JPEG", quality=95)
        buf.seek(0)
        uploaded = SimpleUploadedFile("large.jpg", buf.read(), content_type="image/jpeg")
        res = self.client.post(
            "/api/v1/content/upload-media",
            data={"file": uploaded},
            **self._auth(self.uploader),
        )
        self.assertEqual(res.status_code, 200)
        media = UploadedMedia.objects.get(id=res.json()["upload_id"])
        norm = probe_and_normalize(media)
        self.assertTrue(norm.ok)
        self.assertLessEqual(norm.width or 0, 1920)
        self.assertLessEqual(norm.height or 0, 1920)
        self.assertEqual(norm.width, 1920)
        self.assertEqual(norm.height, 1280)

    def test_v5_prompt_calibration_and_s4_text_filters(self):
        from django.conf import settings
        from apps.moderation.ai.client import _load_system_prompt
        from apps.moderation.tasks import _check_text_s4

        self.assertEqual(settings.MODERATION_PROMPT_VERSION, "v5")
        prompt_text = _load_system_prompt("v5").lower()
        self.assertIn("soft background sound", prompt_text)
        self.assertIn("baseless takfir", prompt_text)
        self.assertIn("generic secular motivational", prompt_text)
        self.assertIn("non-islamic image", prompt_text)
        self.assertIn("sadaqah jariyah", prompt_text)

        # Legitimate Islamic captions with verse refs, dates, @handles, and dawah CTAs pass S4
        self.assertEqual(
            _check_text_s4(
                "Surah Al-Baqarah (2:255-257) reminder from 2026-12-28. Follow @barakah for daily Quran reflections & share for Sadaqah Jariyah!",
                "Ayat al-Kursi Reflection",
                ["Quran & Tafsir"],
            ),
            (None, None),
        )

        # Explicit commercial spam URLs & phone numbers are still caught by S4
        self.assertEqual(
            _check_text_s4("Buy now at https://spam-store.example.com", "Promo", ["General"]),
            ("SPAM", "CAPTION"),
        )
        self.assertEqual(
            _check_text_s4("Call +234 801 234 5678 to order today", "Offer", ["General"]),
            ("SPAM", "CAPTION"),
        )

    @patch("apps.moderation.tasks.classify")
    def test_multi_image_carousel_forces_post_format_and_exposes_media_urls(self, mock_classify):
        mock_classify.return_value = AiResult(
            verdict=_clean_verdict(rel=2, cf=2),
            model="gemini-3.5-flash-lite",
        )
        u1 = self._upload_image(self.uploader, color=(15, 92, 77)).json()["upload_id"]
        u2 = self._upload_image(self.uploader, color=(212, 168, 67)).json()["upload_id"]

        # Even if client mistakenly passes format="REEL", image-only uploads must be saved as POST
        res = self.client.post(
            "/api/v1/content/submit",
            data=json.dumps(
                {
                    "format": "REEL",
                    "aspect_ratio": "fit",
                    "caption": "Two-slide Quran Tadabbur carousel",
                    "upload_ids": [u1, u2],
                    "topics": ["Quran & Tafsir"],
                }
            ),
            content_type="application/json",
            **self._auth(self.uploader),
        )
        self.assertEqual(res.status_code, 200)
        from apps.moderation.tasks import verify_submission

        clip_id = res.json()["submission_id"]
        verify_submission(clip_id)
        clip = Clip.objects.get(id=clip_id)
        self.assertEqual(clip.format, Clip.FormatChoices.POST)
        self.assertEqual(clip.verification_status, Clip.VerificationStatus.APPROVED)
        self.assertEqual(clip.media_assets.count(), 2)

        # Verify feed returns media_type="IMAGE" and both ordered carousel URLs
        feed_res = self.client.get(
            f"/api/v1/feed/?tab=explore&focus_clip_id={clip.id}",
            **self._auth(self.uploader),
        )
        self.assertEqual(feed_res.status_code, 200)
        focused = next(
            (c for c in feed_res.json()["clips"] if c["id"] == str(clip.id)),
            None,
        )
        self.assertIsNotNone(focused)
        self.assertEqual(focused["media_type"], "IMAGE")
        self.assertEqual(len(focused["media_urls"]), 2)
        self.assertEqual(focused["aspect_ratio"], "fit")
