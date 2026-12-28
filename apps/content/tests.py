"""
Tests for creator-initiated post deletion.

The feature is a soft delete: the post must vanish from every surface at once,
stay recoverable for a grace period, never destroy a moderation record, and
eventually be purged for real.
"""
from datetime import timedelta
import json

from django.core.cache import cache
from django.test import Client, TestCase
from django.utils import timezone

from apps.accounts.auth import create_access_token
from apps.accounts.models import User
from apps.content.models import Clip
from apps.interactions.models import SavedClip
from apps.moderation.models import ClipReport, ReviewTask, Strike


class ClipDeletionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = Client()

        self.creator = User.objects.create_user(
            username="creator_one",
            email="creator1@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
            onboarding_completed=True,
            trust_level=User.TrustLevel.TRUSTED,
        )
        self.viewer = User.objects.create_user(
            username="viewer_one",
            email="viewer1@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
            onboarding_completed=True,
        )
        self.clip = self._make_clip("A reflection on sabr")

    def _make_clip(self, title: str) -> Clip:
        return Clip.objects.create(
            creator=self.creator,
            format=Clip.FormatChoices.REEL,
            title=title,
            caption=title,
            duration_seconds=45,
            filter_key="quran",
            category_label="Quran & Tafsir",
            video_url="https://cdn.example.com/clip.mp4",
            poster_url="https://cdn.example.com/clip.jpg",
            verification_status=Clip.VerificationStatus.APPROVED,
            published_at=timezone.now(),
        )

    def _auth(self, user: User) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {create_access_token(user)}"}

    def _delete(self, user: User, clip: Clip):
        return self.client.delete(
            f"/api/v1/content/clips/{clip.id}", **self._auth(user)
        )

    def _restore(self, user: User, clip: Clip):
        return self.client.post(
            f"/api/v1/content/clips/{clip.id}/restore",
            content_type="application/json",
            **self._auth(user),
        )

    # ------------------------------------------------------------------ #

    def test_default_manager_hides_deleted_clips_but_all_objects_sees_them(self):
        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)

        self.assertFalse(Clip.objects.filter(id=self.clip.id).exists())
        self.assertTrue(Clip.all_objects.filter(id=self.clip.id).exists())

    def test_deleted_post_disappears_from_feed_and_creator_profile(self):
        feed = self.client.get(
            "/api/v1/feed/?tab=explore", **self._auth(self.viewer)
        )
        self.assertEqual(feed.status_code, 200)
        self.assertIn(
            str(self.clip.id),
            [c["id"] for c in feed.json()["clips"]],
            "clip should be visible before deletion",
        )

        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)

        feed = self.client.get(
            "/api/v1/feed/?tab=explore", **self._auth(self.viewer)
        )
        self.assertEqual(feed.status_code, 200)
        self.assertNotIn(str(self.clip.id), [c["id"] for c in feed.json()["clips"]])

        profile = self.client.get(
            f"/api/v1/profiles/creators/{self.creator.username}",
            **self._auth(self.viewer),
        )
        self.assertEqual(profile.status_code, 200)
        self.assertNotIn(str(self.clip.id), json.dumps(profile.json()))

    def test_deleted_post_leaves_other_users_saved_list(self):
        """
        This query starts at SavedClip and joins to Clip, so the default
        manager does not filter it. Without an explicit exclusion a deleted
        post would keep showing up in other people's saves.
        """
        SavedClip.objects.create(user=self.viewer, clip=self.clip)

        saved = self.client.get("/api/v1/saved/", **self._auth(self.viewer))
        self.assertEqual(saved.status_code, 200)
        self.assertIn(str(self.clip.id), json.dumps(saved.json()))

        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)

        saved = self.client.get("/api/v1/saved/", **self._auth(self.viewer))
        self.assertEqual(saved.status_code, 200)
        self.assertNotIn(str(self.clip.id), json.dumps(saved.json()))

    def test_deleting_preserves_open_reports_review_tasks_and_strikes(self):
        """A creator must not be able to delete their way out of moderation."""
        task = ReviewTask.objects.create(
            clip=self.clip,
            kind=ReviewTask.Kind.REPORTED,
            priority=50,
            status=ReviewTask.Status.OPEN,
        )
        report = ClipReport.objects.create(
            clip=self.clip,
            reporter=self.viewer,
            category=ClipReport.Category.NOT_ISLAMIC,
            status=ClipReport.Status.OPEN,
        )
        strike = Strike.objects.create(
            user=self.creator,
            clip=self.clip,
            reason_code="MISINFO",
            expires_at=timezone.now() + timedelta(days=90),
        )

        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)

        self.assertTrue(ReviewTask.objects.filter(id=task.id).exists())
        self.assertTrue(ClipReport.objects.filter(id=report.id).exists())
        strike.refresh_from_db()
        self.assertEqual(strike.user_id, self.creator.id)

    def test_only_the_owner_may_delete(self):
        res = self._delete(self.viewer, self.clip)
        self.assertEqual(res.status_code, 404)
        self.assertTrue(Clip.objects.filter(id=self.clip.id).exists())

    def test_delete_is_idempotent(self):
        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)
        first = Clip.all_objects.get(id=self.clip.id).deleted_at

        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)
        self.assertEqual(
            Clip.all_objects.get(id=self.clip.id).deleted_at,
            first,
            "a second delete must not move the purge deadline",
        )

    def test_restore_brings_the_post_back_live(self):
        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)
        self.assertFalse(Clip.objects.filter(id=self.clip.id).exists())

        res = self._restore(self.creator, self.clip)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "restored")

        restored = Clip.objects.get(id=self.clip.id)
        self.assertIsNone(restored.deleted_at)
        self.assertEqual(
            restored.verification_status,
            Clip.VerificationStatus.APPROVED,
            "restoring must not change the verification outcome",
        )

    def test_restore_is_refused_once_the_window_has_passed(self):
        from apps.content.api import CLIP_DELETE_GRACE_DAYS

        self.assertEqual(self._delete(self.creator, self.clip).status_code, 200)
        Clip.all_objects.filter(id=self.clip.id).update(
            deleted_at=timezone.now() - timedelta(days=CLIP_DELETE_GRACE_DAYS + 1)
        )

        res = self._restore(self.creator, self.clip)
        self.assertEqual(res.status_code, 410)
        self.assertEqual(res.json()["code"], "RESTORE_WINDOW_EXPIRED")

    def test_purge_destroys_expired_deletions_and_spares_fresh_ones(self):
        from io import StringIO

        from django.core.management import call_command
        from apps.content.api import CLIP_DELETE_GRACE_DAYS

        fresh = self._make_clip("Deleted just now")
        expired = self._make_clip("Deleted long ago")
        strike = Strike.objects.create(
            user=self.creator,
            clip=expired,
            reason_code="MISINFO",
            expires_at=timezone.now() + timedelta(days=90),
        )

        self.assertEqual(self._delete(self.creator, fresh).status_code, 200)
        self.assertEqual(self._delete(self.creator, expired).status_code, 200)
        Clip.all_objects.filter(id=expired.id).update(
            deleted_at=timezone.now() - timedelta(days=CLIP_DELETE_GRACE_DAYS + 1)
        )

        call_command("purge_deleted_clips", stdout=StringIO())

        self.assertFalse(Clip.all_objects.filter(id=expired.id).exists())
        self.assertTrue(
            Clip.all_objects.filter(id=fresh.id).exists(),
            "a post still inside its restore window must survive the purge",
        )

        strike.refresh_from_db()
        self.assertIsNone(strike.clip_id, "strike should outlive the purged clip")
        self.assertEqual(strike.user_id, self.creator.id)
