"""Privacy, approval-gating, finite-feed, and interaction tests for Barakah."""
from django.core.cache import cache
from django.test import Client, TestCase
from apps.accounts.auth import create_access_token
from apps.accounts.models import CreatorFollow, User
from apps.content.models import Clip
from apps.feed.models import DailyWatchSession


class FeedAndInteractionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.creator = User.objects.create_user(
            username="creator.one",
            email="creator.private@example.com",
            password="StrongPassword123!",
            full_name="Creator One",
            is_email_verified=True,
            is_verified_creator=True,
        )
        self.viewer = User.objects.create_user(
            username="viewer.one",
            email="viewer@example.com",
            password="StrongPassword123!",
            full_name="Viewer One",
            is_email_verified=True,
            daily_watch_limit=20,
        )
        self.viewer_token = create_access_token(self.viewer)
        self.viewer_headers = {
            "HTTP_AUTHORIZATION": f"Bearer {self.viewer_token}",
            "HTTP_HOST": "localhost",
        }

        self.approved_clip = Clip.objects.create(
            creator=self.creator,
            title="Approved Reflection",
            caption="Verified reminder",
            scholar_name="Creator One",
            filter_key="quran",
            category_label="Quran",
            duration_seconds=45,
            video_url="/media/videos/approved_sample.mp4",
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        self.pending_clip = Clip.objects.create(
            creator=self.creator,
            title="Pending Reflection",
            caption="Unapproved clip",
            scholar_name="Creator One",
            filter_key="prayer",
            category_label="Prayer",
            duration_seconds=45,
            video_url="/media/videos/pending_sample.mp4",
            verification_status=Clip.VerificationStatus.PENDING,
        )

    def tearDown(self):
        cache.clear()

    def test_feed_omits_uploader_email_and_includes_verified_and_topic(self):
        r = self.client.get("/api/v1/feed?tab=explore&limit=10", follow=True, **self.viewer_headers)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertGreaterEqual(len(data["clips"]), 1)
        clip_payload = data["clips"][0]
        self.assertNotIn("uploader_email", clip_payload)
        self.assertEqual(clip_payload["topic_label"], "Quran")
        self.assertTrue(clip_payload["is_verified"])

    def test_unapproved_clip_blocked_from_feed_and_interactions(self):
        # Cannot deep-link pending clip as another user
        r_feed = self.client.get(
            f"/api/v1/feed?tab=explore&focus_clip_id={self.pending_clip.id}",
            follow=True,
            **self.viewer_headers,
        )
        self.assertEqual(r_feed.status_code, 200)
        ids = [c["id"] for c in r_feed.json()["clips"]]
        self.assertNotIn(str(self.pending_clip.id), ids)

        # Cannot like, reshare, bookmark, or list comments on pending clip
        self.assertEqual(
            self.client.post(
                f"/api/v1/interactions/clips/{self.pending_clip.id}/like",
                **self.viewer_headers,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/interactions/clips/{self.pending_clip.id}/reshare",
                **self.viewer_headers,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/library/clips/{self.pending_clip.id}/bookmark",
                **self.viewer_headers,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/interactions/clips/{self.pending_clip.id}/comments",
                **self.viewer_headers,
            ).status_code,
            404,
        )

    def test_finite_feed_caps_guest_quota_and_daily_extensions(self):
        # Guest cannot inflate feed to 220 clips via query param
        r_guest = self.client.get(
            "/api/v1/feed?tab=explore&guest_extra_quota=200",
            follow=True,
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_guest.status_code, 200)
        self.assertEqual(r_guest.json()["effective_limit"], 20)
        self.assertFalse(r_guest.json()["can_extend_today"])

        # Authenticated user can extend at most twice (+20 max/day)
        r_ext1 = self.client.post("/api/v1/feed/extend?extra_clips=10", **self.viewer_headers)
        self.assertEqual(r_ext1.status_code, 200)
        self.assertEqual(r_ext1.json()["extra_quota_granted"], 10)

        r_ext2 = self.client.post("/api/v1/feed/extend?extra_clips=10", **self.viewer_headers)
        self.assertEqual(r_ext2.status_code, 200)
        self.assertEqual(r_ext2.json()["extra_quota_granted"], 20)
        self.assertFalse(r_ext2.json()["can_extend_today"])

        r_ext3 = self.client.post("/api/v1/feed/extend?extra_clips=10", **self.viewer_headers)
        self.assertEqual(r_ext3.status_code, 400)
        self.assertEqual(r_ext3.json()["code"], "DAILY_EXTENSION_LIMIT_REACHED")

    def test_following_tab_respects_caught_up_state(self):
        CreatorFollow.objects.create(follower=self.viewer, creator=self.creator)
        from apps.feed.api import compute_current_fajr_cycle

        cycle_date, _ = compute_current_fajr_cycle()
        DailyWatchSession.objects.create(
            user=self.viewer,
            fajr_cycle_date=cycle_date,
            watched_count=20,
            carried_watched_count=20,
        )
        r = self.client.get("/api/v1/feed?tab=following", follow=True, **self.viewer_headers)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["is_caught_up"])
        self.assertEqual(r.json()["clips"], [])

    def test_reshare_is_a_persisted_toggle(self):
        r1 = self.client.post(
            f"/api/v1/interactions/clips/{self.approved_clip.id}/reshare",
            **self.viewer_headers,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.json()["is_reshared"])
        self.assertEqual(r1.json()["reshares_count"], 1)

        r2 = self.client.post(
            f"/api/v1/interactions/clips/{self.approved_clip.id}/reshare",
            **self.viewer_headers,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(r2.json()["is_reshared"])
        self.assertEqual(r2.json()["reshares_count"], 0)

    def test_upload_file_size_validator_enforces_50mb_limit(self):
        import io
        from PIL import Image
        from django.core.exceptions import ValidationError
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.common.cdn import _join_cdn_media_url
        from apps.common.validators import MAX_UPLOAD_FILE_BYTES, validate_uploaded_media

        # Real PNG passes Pillow verification
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), color=(15, 92, 77)).save(buf, format="PNG")
        valid_png = SimpleUploadedFile("photo.png", buf.getvalue(), content_type="image/png")
        kind, ext = validate_uploaded_media(valid_png)
        self.assertEqual((kind, ext), ("image", ".png"))

        # Spoofed extension (.png) with non-image bytes must fail real content validation
        spoofed = SimpleUploadedFile("evil.png", b"<script>alert(1)</script>", content_type="image/png")
        with self.assertRaises(ValidationError):
            validate_uploaded_media(spoofed)

        # Real MP4 ftyp header passes magic-byte check
        valid_mp4 = SimpleUploadedFile("clip.mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", content_type="video/mp4")
        kind_v, ext_v = validate_uploaded_media(valid_mp4)
        self.assertEqual((kind_v, ext_v), ("video", ".mp4"))

        # Oversized file (>50 MB) is rejected
        valid_png.size = MAX_UPLOAD_FILE_BYTES + 1
        with self.assertRaises(ValidationError):
            validate_uploaded_media(valid_png)

        # CDN media path joiner never doubles or drops `/media/`
        self.assertEqual(
            _join_cdn_media_url("https://d3qryaehitae4n.cloudfront.net", "/media/uploads/a.mp4"),
            "https://d3qryaehitae4n.cloudfront.net/media/uploads/a.mp4",
        )
        self.assertEqual(
            _join_cdn_media_url("https://d3qryaehitae4n.cloudfront.net/media", "uploads/a.mp4"),
            "https://d3qryaehitae4n.cloudfront.net/media/uploads/a.mp4",
        )

    def test_invalid_ids_return_404_not_500(self):
        bad_id = "not-a-valid-uuid"
        self.assertEqual(
            self.client.post(f"/api/v1/interactions/clips/{bad_id}/like", **self.viewer_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/interactions/clips/{bad_id}/reshare", **self.viewer_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/interactions/clips/{bad_id}/comments", **self.viewer_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/library/clips/{bad_id}/bookmark", **self.viewer_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/feed/watched/{bad_id}", **self.viewer_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f"/api/v1/saved/collections/{bad_id}", **self.viewer_headers).status_code,
            404,
        )
        # Bad focus_clip_id query param should never 500
        self.assertEqual(
            self.client.get(f"/api/v1/feed?tab=explore&focus_clip_id={bad_id}", follow=True, **self.viewer_headers).status_code,
            200,
        )

    def test_collection_remove_decrements_saves_count(self):
        col_resp = self.client.post(
            "/api/v1/saved/collections",
            data='{"title": "Fajr Gems", "category": "collections"}',
            content_type="application/json",
            **self.viewer_headers,
        )
        self.assertEqual(col_resp.status_code, 200)
        col_id = col_resp.json()["id"]

        # Add clip to collection -> saves_count increments to 1
        add_resp = self.client.post(
            f"/api/v1/saved/collections/{col_id}/clips/{self.approved_clip.id}",
            **self.viewer_headers,
        )
        self.assertEqual(add_resp.status_code, 200)
        self.assertTrue(add_resp.json()["in_collection"])
        self.assertEqual(add_resp.json()["saves_count"], 1)

        # Remove clip from collection (user's only save of it) -> saves_count drops back to 0
        rem_resp = self.client.post(
            f"/api/v1/saved/collections/{col_id}/clips/{self.approved_clip.id}",
            **self.viewer_headers,
        )
        self.assertEqual(rem_resp.status_code, 200)
        self.assertFalse(rem_resp.json()["in_collection"])
        self.assertEqual(rem_resp.json()["saves_count"], 0)
        self.approved_clip.refresh_from_db()
        self.assertEqual(self.approved_clip.saves_count, 0)

    def test_anonymous_cannot_inflate_views_or_reshares(self):
        initial_views = self.approved_clip.views_count
        # Anonymous watch call must not increment views_count
        r_watch = self.client.post(
            f"/api/v1/feed/watched/{self.approved_clip.id}",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_watch.status_code, 200)
        self.approved_clip.refresh_from_db()
        self.assertEqual(self.approved_clip.views_count, initial_views)

        # Anonymous reshare must be rejected with 401
        r_reshare = self.client.post(
            f"/api/v1/interactions/clips/{self.approved_clip.id}/reshare",
            HTTP_HOST="localhost",
        )
        self.assertEqual(r_reshare.status_code, 401)

    def test_base64_avatar_rejected_and_health_reports_120s(self):
        r_avatar = self.client.patch(
            "/api/v1/profiles/me",
            data='{"avatar_url": "data:image/png;base64,iVBORw0KGgo="}',
            content_type="application/json",
            **self.viewer_headers,
        )
        self.assertEqual(r_avatar.status_code, 400)
        self.assertEqual(r_avatar.json()["code"], "INVALID_AVATAR_URL")

        r_health = self.client.get("/api/v1/health", HTTP_HOST="localhost")
        self.assertEqual(r_health.status_code, 200)
        self.assertEqual(r_health.json()["max_clip_duration_seconds"], 120)


class FeedRankingTests(TestCase):
    """Tests for Barakah's personalized multi-signal feed ranking & per-user shuffling engine."""

    def setUp(self):
        self.client = Client()
        self.creator_ng = User.objects.create_user(
            username="creator_ng",
            email="c_ng@example.com",
            password="StrongPassword123!",
            full_name="Creator NG",
            country_code="NG",
            is_email_verified=True,
            onboarding_completed=True,
        )
        self.creator_gb = User.objects.create_user(
            username="creator_gb",
            email="c_gb@example.com",
            password="StrongPassword123!",
            full_name="Creator GB",
            country_code="GB",
            is_email_verified=True,
            onboarding_completed=True,
        )
        self.user_a = User.objects.create_user(
            username="rank_user_a",
            email="rank_a@example.com",
            password="StrongPassword123!",
            full_name="User A",
            country_code="NG",
            selected_topic_slugs=["quran"],
            is_email_verified=True,
            onboarding_completed=True,
        )
        self.user_b = User.objects.create_user(
            username="rank_user_b",
            email="rank_b@example.com",
            password="StrongPassword123!",
            full_name="User B",
            country_code="GB",
            selected_topic_slugs=["seerah"],
            is_email_verified=True,
            onboarding_completed=True,
        )

        # Seed 25 diverse approved clips across topics & locations
        topics = ["quran", "prayer", "duas", "seerah", "tazkiyah"]
        self.clips = []
        for i in range(25):
            t = topics[i % len(topics)]
            creator = self.creator_ng if i % 2 == 0 else self.creator_gb
            clip = Clip.objects.create(
                creator=creator,
                title=f"Reflection {i} on {t}",
                caption=f"Beneficial reminder {i} about {t} and tahajjud" if t == "prayer" else f"Reminder {i} on {t}",
                format=Clip.FormatChoices.REEL,
                video_url=f"https://cdn.example.com/media/videos/rank_{i}.mp4",
                filter_key=t,
                category_label=t.title(),
                topic_tags=[t],
                location_name="Lagos" if i % 2 == 0 else "London",
                verification_status=Clip.VerificationStatus.APPROVED,
            )
            self.clips.append(clip)

    def _headers(self, user: User) -> dict[str, str]:
        return {
            "HTTP_AUTHORIZATION": f"Bearer {create_access_token(user)}",
            "HTTP_HOST": "localhost",
        }

    def test_different_users_receive_different_top_10_order(self):
        r_a = self.client.get("/api/v1/feed/?tab=explore&limit=10", **self._headers(self.user_a))
        r_b = self.client.get("/api/v1/feed/?tab=explore&limit=10", **self._headers(self.user_b))
        self.assertEqual(r_a.status_code, 200)
        self.assertEqual(r_b.status_code, 200)

        ids_a = [c["id"] for c in r_a.json()["clips"]]
        ids_b = [c["id"] for c in r_b.json()["clips"]]
        self.assertEqual(len(ids_a), 10)
        self.assertEqual(len(ids_b), 10)
        self.assertNotEqual(ids_a, ids_b)

    def test_different_guest_sessions_get_different_order_and_stable_pagination(self):
        g1_p1 = self.client.get(
            "/api/v1/feed/?tab=explore&limit=10&session_seed=browser-alpha",
            HTTP_HOST="localhost",
        )
        g1_p2 = self.client.get(
            "/api/v1/feed/?tab=explore&limit=10&cursor=10&session_seed=browser-alpha",
            HTTP_HOST="localhost",
        )
        g2_p1 = self.client.get(
            "/api/v1/feed/?tab=explore&limit=10&session_seed=browser-beta",
            HTTP_HOST="localhost",
        )
        self.assertEqual(g1_p1.status_code, 200)
        self.assertEqual(g1_p2.status_code, 200)
        self.assertEqual(g2_p1.status_code, 200)

        ids_g1_p1 = [c["id"] for c in g1_p1.json()["clips"]]
        ids_g1_p2 = [c["id"] for c in g1_p2.json()["clips"]]
        ids_g2_p1 = [c["id"] for c in g2_p1.json()["clips"]]

        # Two guest browsers must NOT see the exact same top-10 sequence
        self.assertNotEqual(ids_g1_p1, ids_g2_p1)
        # Paginating within the same guest session returns zero duplicates
        self.assertEqual(len(set(ids_g1_p1) & set(ids_g1_p2)), 0)

    def test_library_search_signal_recorded_and_boosts_matching_clips(self):
        from apps.feed.models import UserSearchSignal

        # User searches for "tahajjud" in Library
        search_resp = self.client.get(
            "/api/v1/library/?q=tahajjud&topic=prayer",
            **self._headers(self.user_a),
        )
        self.assertEqual(search_resp.status_code, 200)
        self.assertTrue(
            UserSearchSignal.objects.filter(
                user=self.user_a, query="tahajjud", topic_filter="prayer"
            ).exists()
        )

        # Feed should strongly surface prayer/tahajjud or quran interest clips in top 10
        feed_resp = self.client.get(
            "/api/v1/feed/?tab=explore&limit=10",
            **self._headers(self.user_a),
        )
        self.assertEqual(feed_resp.status_code, 200)
        top_topics = [c["topic_label"].lower() for c in feed_resp.json()["clips"]]
        matching_count = sum(1 for t in top_topics if t in ("prayer", "quran"))
        self.assertGreaterEqual(matching_count, 5)

    def test_previously_watched_clips_from_prior_day_demoted_behind_unseen(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.feed.models import DailyWatchSession

        # Mark first 15 clips as watched yesterday
        yesterday = timezone.localdate() - timedelta(days=1)
        watched_yesterday = [str(c.id) for c in self.clips[:15]]
        DailyWatchSession.objects.create(
            user=self.user_b,
            fajr_cycle_date=yesterday,
            watched_clip_ids=watched_yesterday,
            watched_count=15,
        )

        feed_resp = self.client.get(
            "/api/v1/feed/?tab=explore&limit=10",
            **self._headers(self.user_b),
        )
        self.assertEqual(feed_resp.status_code, 200)
        top_10_ids = [c["id"] for c in feed_resp.json()["clips"]]
        unseen_set = {str(c.id) for c in self.clips[15:]}
        # Every single clip in top 10 should come from the 10 unseen clips!
        self.assertEqual(set(top_10_ids), unseen_set)
