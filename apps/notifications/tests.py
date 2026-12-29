"""Unit tests for Barakah Phase 1 Web Push Notifications."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from pywebpush import WebPushException

from apps.accounts.auth import create_access_token
from apps.accounts.models import CreatorFollow, User
from apps.content.models import Clip
from apps.interactions.models import Comment
from apps.notifications.models import PushSubscription
from apps.notifications.services import (
    notify_clip_published,
    notify_comment_activity,
    send_push_to_user_ids,
)


@override_settings(
    VAPID_PUBLIC_KEY="BTestPublicKey1234567890",
    VAPID_PRIVATE_KEY="TestPrivateKey1234567890",
    VAPID_SUBJECT="mailto:test@barakah.app",
    PUSH_SEND_SYNC=True,
)
class WebPushNotificationsTests(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user(
            username="scholar_one",
            email="scholar@example.com",
            password="StrongPassword123!",
            full_name="Ustadh Ahmad",
            is_email_verified=True,
            notifications_enabled=True,
        )
        self.follower_bell_on = User.objects.create_user(
            username="follower_on",
            email="on@example.com",
            password="StrongPassword123!",
            full_name="Amina",
            is_email_verified=True,
            notifications_enabled=True,
        )
        self.follower_bell_off = User.objects.create_user(
            username="follower_off",
            email="off@example.com",
            password="StrongPassword123!",
            full_name="Yusuf",
            is_email_verified=True,
            notifications_enabled=True,
        )
        CreatorFollow.objects.create(
            follower=self.follower_bell_on,
            creator=self.creator,
            notifications_enabled=True,
        )
        CreatorFollow.objects.create(
            follower=self.follower_bell_off,
            creator=self.creator,
            notifications_enabled=False,
        )
        self.token = create_access_token(self.creator)
        self.auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}

    def test_vapid_public_key_endpoint(self):
        res = self.client.get("/api/v1/notifications/vapid-public-key")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["configured"])
        self.assertEqual(data["public_key"], "BTestPublicKey1234567890")

    def test_subscribe_status_and_unsubscribe_flow(self):
        sub_payload = {
            "endpoint": "https://fcm.googleapis.com/fcm/send/test-token-1",
            "p256dh": "test-p256dh-key",
            "auth": "test-auth-key",
        }
        res = self.client.post(
            "/api/v1/notifications/subscribe",
            data=json.dumps(sub_payload),
            content_type="application/json",
            **self.auth_headers,
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["active_devices"], 1)

        status_res = self.client.get(
            "/api/v1/notifications/status", **self.auth_headers
        )
        self.assertEqual(status_res.status_code, 200)
        self.assertTrue(status_res.json()["subscribed"])

        unsub_res = self.client.post(
            "/api/v1/notifications/unsubscribe",
            data=json.dumps({"endpoint": sub_payload["endpoint"]}),
            content_type="application/json",
            **self.auth_headers,
        )
        self.assertEqual(unsub_res.status_code, 200)
        self.assertEqual(unsub_res.json()["active_devices"], 0)
        self.creator.refresh_from_db()
        self.assertFalse(self.creator.notifications_enabled)

    def test_subscribe_rejects_non_https_endpoint(self):
        res = self.client.post(
            "/api/v1/notifications/subscribe",
            data=json.dumps(
                {
                    "endpoint": "http://insecure.example.com/push",
                    "p256dh": "k",
                    "auth": "a",
                }
            ),
            content_type="application/json",
            **self.auth_headers,
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "INVALID_PUSH_ENDPOINT")

    @patch("pywebpush.webpush")
    def test_notify_clip_published_reaches_creator_and_bell_followers_only(
        self, mock_webpush
    ):
        PushSubscription.objects.create(
            user=self.creator,
            endpoint="https://push.example.com/creator",
            p256dh="k1",
            auth="a1",
        )
        PushSubscription.objects.create(
            user=self.follower_bell_on,
            endpoint="https://push.example.com/follower-on",
            p256dh="k2",
            auth="a2",
        )
        PushSubscription.objects.create(
            user=self.follower_bell_off,
            endpoint="https://push.example.com/follower-off",
            p256dh="k3",
            auth="a3",
        )

        clip = Clip.objects.create(
            creator=self.creator,
            title="Patience in Hardship",
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        notify_clip_published(clip)

        endpoints_called = [
            call.kwargs["subscription_info"]["endpoint"]
            for call in mock_webpush.call_args_list
        ]
        self.assertIn("https://push.example.com/creator", endpoints_called)
        self.assertIn("https://push.example.com/follower-on", endpoints_called)
        self.assertNotIn("https://push.example.com/follower-off", endpoints_called)

    @patch("pywebpush.webpush")
    def test_notify_comment_activity_reply_and_top_level(self, mock_webpush):
        PushSubscription.objects.create(
            user=self.creator,
            endpoint="https://push.example.com/creator",
            p256dh="k1",
            auth="a1",
        )
        PushSubscription.objects.create(
            user=self.follower_bell_on,
            endpoint="https://push.example.com/follower-on",
            p256dh="k2",
            auth="a2",
        )
        clip = Clip.objects.create(
            creator=self.creator,
            title="Morning Dhikr",
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        parent = Comment.objects.create(
            clip=clip,
            author=self.follower_bell_on,
            text="JazakAllahu khairan!",
        )
        notify_comment_activity(parent)
        self.assertEqual(mock_webpush.call_count, 1)
        self.assertEqual(
            mock_webpush.call_args.kwargs["subscription_info"]["endpoint"],
            "https://push.example.com/creator",
        )

        mock_webpush.reset_mock()
        reply = Comment.objects.create(
            clip=clip,
            author=self.creator,
            parent=parent,
            text="Wa iyyakum!",
        )
        notify_comment_activity(reply)
        self.assertEqual(mock_webpush.call_count, 1)
        self.assertEqual(
            mock_webpush.call_args.kwargs["subscription_info"]["endpoint"],
            "https://push.example.com/follower-on",
        )

    @patch("pywebpush.webpush")
    def test_gone_410_subscription_is_deactivated(self, mock_webpush):
        sub = PushSubscription.objects.create(
            user=self.creator,
            endpoint="https://push.example.com/expired",
            p256dh="k1",
            auth="a1",
        )
        mock_webpush.side_effect = WebPushException(
            "Gone", response=SimpleNamespace(status_code=410)
        )
        sent = send_push_to_user_ids([self.creator.id], title="Hi", body="Test")
        self.assertEqual(sent, 0)
        sub.refresh_from_db()
        self.assertFalse(sub.is_active)
