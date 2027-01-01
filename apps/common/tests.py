"""Regression tests for the security and performance review findings."""
import asyncio
from datetime import datetime, timedelta, timezone as dt_timezone
import io
import json
import tempfile
import threading
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage, storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from PIL import Image

from apps.accounts.auth import create_access_token
from apps.accounts.models import CreatorFollow, EmailVerificationCode, User
from apps.common import background
from apps.common.asgi_limits import limit_request_body
from apps.common.ratelimit import check_rate_limit
from apps.common.validators import validate_uploaded_media
from apps.content.media_cleanup import take_down_public_media
from apps.content.models import Clip, ClipUploadAttachment, UploadedMedia
from apps.interactions.models import SavedClip
from apps.moderation import services, tasks
from apps.moderation.media import PreparedMedia, ProbeResult
from apps.moderation.models import FingerprintDecision, ReviewTask
from apps.moderation.recovery import recover_interrupted_jobs

PASSWORD = "StrongPassword123!"


def make_user(name, **extra):
    extra.setdefault("is_email_verified", True)
    return User.objects.create_user(
        username=name, email=f"{name}@example.com", password=PASSWORD, full_name=name, **extra
    )


def make_clip(creator, **extra):
    extra.setdefault("verification_status", Clip.VerificationStatus.APPROVED)
    extra.setdefault("video_url", "https://cdn.example.com/clip.mp4")
    return Clip.objects.create(
        creator=creator, title="Clip", caption="Reminder", duration_seconds=5, **extra
    )


class SecurityBaseTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": f"{directory.name}/public", "base_url": "/media/"},
                },
                "quarantine": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": f"{directory.name}/quarantine"},
                },
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
                },
            },
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        )
        storage.enable()
        self.addCleanup(storage.disable)

    def signed_in(self, user):
        client = Client()
        client.cookies["barakah_http_token"] = create_access_token(user)
        return client

    def quarantined_clip(self, owner, *, data=b"\0\0\0\x18ftypmp42junk", **extra):
        key = storages["quarantine"].save(f"{owner.id}/a.mp4", ContentFile(data))
        media = UploadedMedia.objects.create(
            owner=owner, storage_key=key, media_type="video", mime="video/mp4",
            status=UploadedMedia.Status.ATTACHED,
        )
        extra.setdefault("verification_status", Clip.VerificationStatus.PROCESSING)
        extra.setdefault("video_url", "")
        clip = make_clip(owner, **extra)
        ClipUploadAttachment.objects.create(clip=clip, media=media)
        return clip, media


class UploadSafetyTests(SecurityBaseTest):
    def test_preview_never_serves_the_client_content_type(self):
        payload = b"\x00\x00\x00\x18ftypmp42<script>alert(1)</script>"
        response = self.signed_in(make_user("attacker")).post(
            "/api/v1/content/upload-media",
            {"file": SimpleUploadedFile("a.mp4", payload, content_type="text/html")},
        )
        media_id = response.json()["upload_id"]
        preview = self.signed_in(make_user("mod", role=User.Role.MODERATOR)).get(
            f"/api/v1/moderation/quarantine-preview/{media_id}", HTTP_RANGE="bytes=0-"
        )
        self.assertEqual(preview["Content-Type"], "video/mp4")
        self.assertEqual(preview["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", preview["Content-Security-Policy"])

    def test_oversized_image_dimensions_are_rejected(self):
        buffer = io.BytesIO()
        Image.new("1", (8000, 8000)).save(buffer, format="PNG")
        with self.assertRaisesMessage(ValidationError, "megapixels"):
            validate_uploaded_media(SimpleUploadedFile("big.png", buffer.getvalue()))

    def test_oversized_body_is_refused_before_the_app_reads_it(self):
        calls, sent = [], []

        async def app(scope, receive, send):
            calls.append(await receive())

        async def send(message):
            sent.append(message)

        async def run(headers, size):
            async def receive():
                return {"type": "http.request", "body": b"x" * size}

            scope = {"type": "http", "path": "/api/v1/auth/login", "headers": headers}
            await limit_request_body(app)(scope, receive, send)

        asyncio.run(run([(b"content-length", b"999999999")], 1))
        asyncio.run(run([], 3 * 1024 * 1024))  # chunked: no Content-Length
        self.assertEqual(calls, [])
        self.assertEqual([m["status"] for m in sent if "status" in m], [413, 413])


class RequestForgeryTests(SecurityBaseTest):
    @override_settings(CORS_ALLOW_ALL_ORIGINS=False, CSRF_TRUSTED_ORIGINS=["https://app.example.com"])
    def test_cross_site_cookie_requests_are_refused(self):
        make_user("creator")
        client = self.signed_in(make_user("viewer"))
        url = "/api/v1/profiles/creators/creator/follow"

        forged = client.post(url, HTTP_ORIGIN="https://evil.example.com")
        self.assertEqual(forged.json()["code"], "ORIGIN_NOT_ALLOWED")
        self.assertEqual(CreatorFollow.objects.count(), 0)

        allowed = client.post(url, HTTP_ORIGIN="https://app.example.com")
        self.assertEqual(allowed.status_code, 200)


class AccountTests(SecurityBaseTest):
    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID="id",
        GOOGLE_OAUTH_CLIENT_SECRET="secret",
        GOOGLE_OAUTH_ALLOWED_ORIGINS=["http://localhost:3000"],
    )
    def test_google_sign_in_discards_an_unverified_accounts_password(self):
        user = make_user("victim", is_email_verified=False)
        attacker = self.signed_in(user)
        claims = {"sub": "g-1", "email": user.email, "email_verified": True, "name": "Victim"}
        with patch("apps.accounts.api._exchange_and_verify_google_code", return_value=claims):
            response = Client().post(
                "/api/v1/auth/google",
                json.dumps(
                    {
                        "code": "c" * 20,
                        "code_verifier": "v" * 64,
                        "redirect_uri": "http://localhost:3000/auth/google/callback",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        self.assertEqual(attacker.get("/api/v1/profiles/me").status_code, 401)

    def test_login_is_limited_per_account_across_addresses(self):
        user = make_user("target")
        codes = [
            Client().post(
                "/api/v1/auth/login",
                json.dumps({"email": user.email, "password": "wrong-password"}),
                content_type="application/json",
                REMOTE_ADDR=f"9.9.9.{i}",
            ).status_code
            for i in range(12)
        ]
        self.assertEqual(codes[-1], 429)

    def _login(self, client, user, password, ip="1.1.1.1"):
        return client.post(
            "/api/v1/auth/login",
            json.dumps({"email": user.email, "password": password}),
            content_type="application/json",
            REMOTE_ADDR=ip,
        ).status_code

    def _fill_account_limit(self, user):
        for i in range(10):
            self._login(Client(), user, "wrong-password", ip=f"9.9.9.{i}")

    def test_strangers_cannot_lock_the_owner_out_of_a_known_browser(self):
        user, owner = make_user("owner"), Client()
        self.assertEqual(self._login(owner, user, PASSWORD), 200)
        owner.post("/api/v1/auth/logout")
        self._fill_account_limit(user)

        self.assertEqual(self._login(Client(), user, PASSWORD), 429)
        self.assertEqual(self._login(owner, user, PASSWORD), 200)

    def test_successful_logins_do_not_use_up_the_limit(self):
        user = make_user("frequent")
        codes = {self._login(Client(), user, PASSWORD, ip=f"8.8.8.{i}") for i in range(15)}
        self.assertEqual(codes, {200})

    def test_password_change_revokes_known_browsers(self):
        user, old = make_user("changed"), Client()
        self._login(old, user, PASSWORD)
        user.set_password("AnotherPassword456!")
        user.save()
        self._fill_account_limit(user)
        self.assertEqual(self._login(old, user, "AnotherPassword456!"), 429)

    def test_password_reset_lets_the_owner_in_during_an_attack(self):
        user, owner = make_user("reset"), Client()
        self._fill_account_limit(user)
        EmailVerificationCode.objects.create(
            user=user,
            code="123456",
            purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        owner.post(
            "/api/v1/auth/reset-password",
            json.dumps(
                {"email": user.email, "code": "123456", "new_password": "AnotherPassword456!"}
            ),
            content_type="application/json",
        )
        self.assertEqual(self._login(owner, user, "AnotherPassword456!"), 200)

    def test_avatar_fetch_is_limited_to_trusted_hosts(self):
        make_user("ssrf", avatar_url="http://127.0.0.1:9/internal")
        with patch("urllib.request.build_opener") as opener:
            response = Client().get("/api/v1/profiles/creators/ssrf/og-avatar.jpg")
        self.assertEqual(response.status_code, 404)
        opener.assert_not_called()


@override_settings(MODERATION_SYNC_MODE=True)
class ModerationSafetyTests(SecurityBaseTest):
    def test_video_without_frames_or_audio_is_never_sent_to_ai(self):
        clip, _media = self.quarantined_clip(make_user("uploader"))
        empty = PreparedMedia(kind="video", sha256="x")
        # The fixture is not a real video, so skip the ffmpeg file check
        probed = patch.object(tasks, "probe_and_normalize", return_value=ProbeResult(ok=True))
        with probed, patch.object(tasks, "prepare_for_ai", return_value=empty), patch.object(
            tasks, "classify"
        ) as classify:
            tasks.verify_submission(str(clip.id))
        classify.assert_not_called()
        clip.refresh_from_db()
        self.assertEqual(clip.verification_status, Clip.VerificationStatus.NEEDS_REVIEW)

    def test_stale_task_cannot_republish_a_removed_clip(self):
        moderator = make_user("mod", role=User.Role.MODERATOR)
        clip = make_clip(make_user("uploader"))
        spot = ReviewTask.objects.create(clip=clip, kind=ReviewTask.Kind.SPOT_CHECK)
        services.remove(clip, by=moderator, code="HATE", part="VISUALS")
        spot.refresh_from_db()
        self.assertEqual(spot.status, ReviewTask.Status.DONE)

        # Even a task left open by older code is refused
        ReviewTask.objects.filter(id=spot.id).update(status=ReviewTask.Status.OPEN)
        response = self.signed_in(moderator).post(
            f"/api/v1/moderation/review/tasks/{spot.id}/decide",
            json.dumps({"action": "approve"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409)
        with self.assertRaises(services.ClipAlreadyDecided):
            services.publish(clip)

    def test_takedown_deletes_every_public_file_and_keeps_a_private_copy(self):
        clip, media = self.quarantined_clip(make_user("uploader"), data=b"video")
        storages["quarantine"].delete(media.storage_key)
        name = "0" * 32
        video = default_storage.save(f"videos/2026/01/{name}.mp4", ContentFile(b"video"))
        thumb = default_storage.save(f"thumbs/2026/01/{name}.webp", ContentFile(b"thumb"))
        segment = default_storage.save(f"hls/{clip.id}/480p/seg_000.ts", ContentFile(b"ts"))
        UploadedMedia.objects.filter(id=media.id).update(
            status=UploadedMedia.Status.PUBLISHED, public_key=video
        )
        Clip.all_objects.filter(id=clip.id).update(
            video_file=video, thumbnail_url=default_storage.url(thumb)
        )

        take_down_public_media(clip.id)

        for key in (video, thumb, segment):
            self.assertFalse(default_storage.exists(key), key)
        self.assertTrue(storages["quarantine"].exists(media.storage_key))
        clip.refresh_from_db()
        self.assertEqual((clip.thumbnail_url, clip.video_file.name), ("", ""))

    def test_hiding_a_clip_forgets_its_approved_fingerprint(self):
        clip, media = self.quarantined_clip(make_user("uploader"))
        UploadedMedia.objects.filter(id=media.id).update(sha256="a" * 64)
        FingerprintDecision.objects.create(
            sha256="a" * 64, decision="APPROVED", decided_at=clip.created_at
        )
        services.hide(clip)
        self.assertFalse(FingerprintDecision.objects.exists())

    def test_interrupted_verification_is_requeued_at_startup(self):
        clip, _media = self.quarantined_clip(make_user("uploader"))
        with patch("apps.moderation.recovery.enqueue_verification") as enqueue:
            recover_interrupted_jobs()
        enqueue.assert_called_once_with(str(clip.id))


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "test_rate_limit_cache",
        }
    }
)
class DatabaseCacheRateLimitTests(TestCase):
    def test_a_long_window_survives_later_increments(self):
        call_command("createcachetable", verbosity=0)
        for _ in range(3):
            check_rate_limit(None, "scope", limit=10, window_seconds=900, key_override="k")
        with connection.cursor() as cursor:
            cursor.execute("SELECT expires FROM test_rate_limit_cache")
            expires = str(cursor.fetchone()[0])[:19]
        soonest = datetime.now(dt_timezone.utc) + timedelta(seconds=600)
        self.assertGreater(expires, soonest.strftime("%Y-%m-%d %H:%M:%S"))


@override_settings(BARAKAH_HLS_ENABLED=False)
class AppealTests(SecurityBaseTest):
    def setUp(self):
        super().setUp()
        self.first = make_user("first", role=User.Role.MODERATOR)
        self.second = make_user("second", role=User.Role.MODERATOR)
        self.uploader = make_user("uploader")

    def _rejected(self, code="MUSIC"):
        clip, media = self.quarantined_clip(
            self.uploader, data=b"video", verification_status=Clip.VerificationStatus.NEEDS_REVIEW
        )
        task = ReviewTask.objects.create(clip=clip, kind=ReviewTask.Kind.UNCERTAIN)
        with self.captureOnCommitCallbacks(execute=True):
            services.reject(
                clip, by=self.first, code=code, part="AUDIO", strike=True, task=task
            )
        clip.refresh_from_db()
        media.refresh_from_db()
        return clip, media

    def _appeal(self, clip):
        return self.signed_in(self.uploader).post(
            f"/api/v1/content/submissions/{clip.id}/appeal",
            json.dumps({"message": "Please look again"}),
            content_type="application/json",
        )

    def _decide(self, clip, action, **extra):
        task = ReviewTask.objects.get(clip=clip, kind=ReviewTask.Kind.APPEAL)
        with self.captureOnCommitCallbacks(execute=True):
            return self.signed_in(self.second).post(
                f"/api/v1/moderation/review/tasks/{task.id}/decide",
                json.dumps({"action": action, **extra}),
                content_type="application/json",
            )

    def test_rejected_file_is_kept_and_an_overturned_appeal_publishes_it(self):
        clip, media = self._rejected()
        self.assertTrue(storages["quarantine"].exists(media.storage_key))

        self.assertEqual(self._appeal(clip).status_code, 200)
        response = self._decide(clip, "overturn_rejection")

        self.assertEqual(response.json()["clip_status"], Clip.VerificationStatus.APPROVED)
        clip.refresh_from_db()
        self.assertTrue(default_storage.exists(clip.video_file.name))
        self.assertIsNone(clip.rejection_final_at)
        self.assertFalse(clip.strikes.filter(revoked=False).exists())

    def test_refused_appeal_deletes_the_file(self):
        clip, media = self._rejected()
        self._appeal(clip)
        self._decide(clip, "reject", reason_code="MUSIC", part="AUDIO")
        media.refresh_from_db()
        self.assertEqual(media.status, UploadedMedia.Status.PURGED)
        self.assertFalse(storages["quarantine"].exists(media.storage_key))

    def test_failed_publish_leaves_the_task_and_strike_untouched(self):
        clip, _media = self._rejected()
        self._appeal(clip)
        task = ReviewTask.objects.get(clip=clip, kind=ReviewTask.Kind.APPEAL)
        with patch.object(services, "publish", side_effect=OSError("storage down")):
            with self.assertRaises(OSError):
                services.overturn_rejection(task, by=self.second)
        task.refresh_from_db()
        self.assertEqual(task.status, ReviewTask.Status.OPEN)
        self.assertTrue(clip.strikes.filter(revoked=False).exists())

    def test_overturn_of_a_purged_file_is_refused_cleanly(self):
        clip, media = self._rejected()
        self._appeal(clip)
        services.purge_quarantined_media([media])
        response = self._decide(clip, "overturn_rejection")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "MEDIA_UNAVAILABLE"))

    def test_appeal_window_closes_and_then_the_file_is_purged(self):
        clip, media = self._rejected()
        call_command("purge_stale_uploads", stdout=io.StringIO())
        media.refresh_from_db()
        self.assertEqual(media.status, UploadedMedia.Status.ATTACHED)

        Clip.all_objects.filter(id=clip.id).update(
            rejection_final_at=timezone.now() - timedelta(days=15)
        )
        self.assertEqual(self._appeal(clip).json()["code"], "APPEAL_WINDOW_CLOSED")
        call_command("purge_stale_uploads", stdout=io.StringIO())
        media.refresh_from_db()
        self.assertEqual(media.status, UploadedMedia.Status.PURGED)

    def test_non_appealable_rejection_purges_at_once(self):
        _clip, media = self._rejected(code="DUPLICATE_REJECTED")
        self.assertEqual(media.status, UploadedMedia.Status.PURGED)


class PerformanceTests(SecurityBaseTest):
    def test_saved_watch_is_paged_with_a_constant_query_count(self):
        viewer, creator = make_user("viewer"), make_user("creator")
        client = self.signed_in(viewer)
        counts = []
        for total in (5, 30):
            while SavedClip.objects.count() < total:
                SavedClip.objects.create(user=viewer, clip=make_clip(creator))
            with CaptureQueriesContext(connection) as queries:
                response = client.get("/api/v1/saved/watch")
            self.assertEqual(len(response.json()["clips"]), total)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

        page = client.get("/api/v1/saved/watch?limit=10").json()
        self.assertEqual((len(page["clips"]), page["total_count"]), (10, 30))
        self.assertEqual((page["next_cursor"], page["has_more"]), (10, True))

    def test_background_pool_runs_no_more_jobs_than_it_has_workers(self):
        release, lock, finished = threading.Event(), threading.Lock(), threading.Semaphore(0)
        running, peak = [0], [0]

        def job():
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(0.05)
            with lock:
                running[0] -= 1
            finished.release()

        for _ in range(8):
            background.submit("test-pool", job)
        for _ in range(8):
            self.assertTrue(finished.acquire(timeout=5))
        self.assertLessEqual(peak[0], 4)
