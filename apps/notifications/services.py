"""
Web Push delivery service for Barakah (Phase 1: event-driven calm notifications).

Handles:
- VAPID configuration checks
- Async background delivery via `pywebpush` with automatic cleanup of 404/410 subscriptions
- Phase 1 triggers:
  1. Upload verification outcome (published / under review / rejected)
  2. New verified reflection from a followed creator with bell alerts enabled
  3. Replies to a user's comment (and comments on a creator's reflection)
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Iterable

from django.conf import settings
from django.db import connections
from django.utils import timezone

from apps.accounts.models import CreatorFollow
from .models import PushSubscription

logger = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 5
DEFAULT_ICON = "/icons/icon-192.png?v=4"


def is_push_configured() -> bool:
    """Returns True when both VAPID public and private keys are configured."""
    pub = (getattr(settings, "VAPID_PUBLIC_KEY", "") or "").strip()
    priv = (getattr(settings, "VAPID_PRIVATE_KEY", "") or "").strip()
    return bool(pub and priv)


def _truncate(text: str, max_len: int = 120) -> str:
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def send_push_to_user_ids(
    user_ids: Iterable,
    *,
    title: str,
    body: str,
    url: str = "/feed",
    tag: str = "",
    icon: str = DEFAULT_ICON,
) -> int:
    """
    Synchronously delivers a Web Push payload to all active subscriptions belonging to
    `user_ids` whose `User.notifications_enabled` is True.
    Returns the count of successfully delivered notifications.
    """
    if not is_push_configured():
        return 0

    uid_list = list({uid for uid in user_ids if uid})
    if not uid_list:
        return 0

    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        logger.warning("pywebpush is not installed; skipping Web Push delivery.")
        return 0

    subscriptions = list(
        PushSubscription.objects.filter(
            user_id__in=uid_list,
            is_active=True,
            user__notifications_enabled=True,
            user__is_active=True,
        )
    )
    if not subscriptions:
        return 0

    vapid_private_key = (getattr(settings, "VAPID_PRIVATE_KEY", "") or "").strip()
    vapid_subject = (
        getattr(settings, "VAPID_SUBJECT", "") or "mailto:support@verinoor.com"
    ).strip()

    payload_str = json.dumps(
        {
            "title": title,
            "body": _truncate(body, 140),
            "url": url or "/feed",
            "tag": tag or "barakah-general",
            "icon": icon or DEFAULT_ICON,
        }
    )

    sent_count = 0
    now = timezone.now()

    for sub in subscriptions:
        subscription_info = {
            "endpoint": sub.endpoint,
            "keys": {
                "p256dh": sub.p256dh,
                "auth": sub.auth,
            },
        }
        try:
            webpush(
                subscription_info=subscription_info,
                data=payload_str,
                vapid_private_key=vapid_private_key,
                vapid_claims={"sub": vapid_subject},
                ttl=3600,
                timeout=10,
            )
            sent_count += 1
            PushSubscription.objects.filter(pk=sub.pk).update(
                last_used_at=now,
                failure_count=0,
            )
        except WebPushException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (404, 410):
                # Subscription expired or revoked by the browser
                PushSubscription.objects.filter(pk=sub.pk).update(is_active=False)
                logger.info(
                    "Deactivated expired push subscription %s (HTTP %s)",
                    sub.pk,
                    status_code,
                )
            else:
                new_failures = sub.failure_count + 1
                update_kwargs = {"failure_count": new_failures}
                if new_failures >= MAX_CONSECUTIVE_FAILURES:
                    update_kwargs["is_active"] = False
                PushSubscription.objects.filter(pk=sub.pk).update(**update_kwargs)
                logger.warning(
                    "Web Push failed for subscription %s (HTTP %s, failures=%s): %s",
                    sub.pk,
                    status_code,
                    new_failures,
                    exc,
                )
        except Exception as exc:
            logger.warning("Unexpected Web Push error for subscription %s: %s", sub.pk, exc)

    return sent_count


def enqueue_push_to_users(
    user_ids: Iterable,
    *,
    title: str,
    body: str,
    url: str = "/feed",
    tag: str = "",
    icon: str = DEFAULT_ICON,
) -> None:
    """
    Dispatches Web Push delivery in a daemon background thread so API responses
    and moderation transitions are never slowed down by push service network latency.
    """
    uid_list = list({uid for uid in user_ids if uid})
    if not uid_list or not is_push_configured():
        return

    if getattr(settings, "PUSH_SEND_SYNC", False):
        send_push_to_user_ids(
            uid_list, title=title, body=body, url=url, tag=tag, icon=icon
        )
        return

    def _worker():
        try:
            send_push_to_user_ids(
                uid_list, title=title, body=body, url=url, tag=tag, icon=icon
            )
        except Exception:
            logger.exception("Background Web Push worker failed")
        finally:
            connections.close_all()

    thread = threading.Thread(
        target=_worker,
        name="barakah-webpush",
        daemon=True,
    )
    thread.start()


def notify_clip_published(clip) -> None:
    """
    Phase 1 Trigger #1 & #2:
    1. Notify the uploader that their reflection passed verification and is now live.
    2. Notify followers who enabled the notification bell for this creator.
    """
    if not clip or not clip.creator_id:
        return

    clip_url = f"/clip/{clip.id}"
    clip_title = _truncate(clip.title or "Your reflection", 70)

    # 1. Uploader confirmation
    enqueue_push_to_users(
        [clip.creator_id],
        title="Your reflection is live",
        body=f"“{clip_title}” has been verified and published on Verinoor.",
        url=clip_url,
        tag=f"clip-live-{clip.id}",
    )

    # 2. Followers with creator bell enabled
    follower_ids = list(
        CreatorFollow.objects.filter(
            creator_id=clip.creator_id,
            notifications_enabled=True,
        )
        .exclude(follower_id=clip.creator_id)
        .values_list("follower_id", flat=True)
    )
    if follower_ids:
        creator_name = (
            getattr(clip.creator, "full_name", None)
            or getattr(clip.creator, "username", None)
            or "A creator you follow"
        )
        enqueue_push_to_users(
            follower_ids,
            title=f"New reflection from {creator_name}",
            body=clip_title,
            url=clip_url,
            tag=f"creator-post-{clip.id}",
        )


def notify_clip_needs_attention(clip, *, is_final_rejection: bool = False) -> None:
    """
    Phase 1 Trigger #1b:
    Notify the uploader when a clip is held for human review or rejected.
    """
    if not clip or not clip.creator_id:
        return

    clip_title = _truncate(clip.title or "Your reflection", 70)
    if is_final_rejection:
        title = "Update on your reflection"
        body = f"“{clip_title}” could not be published. Tap to view details."
    else:
        title = "Reflection under review"
        body = f"“{clip_title}” is being reviewed by our verification team."

    enqueue_push_to_users(
        [clip.creator_id],
        title=title,
        body=body,
        url="/profile",
        tag=f"clip-status-{clip.id}",
    )


def notify_comment_activity(comment) -> None:
    """
    Phase 1 Trigger #3:
    Notify the parent comment author on a reply, or the clip creator on a new top-level comment.
    """
    if not comment or not comment.author_id:
        return

    author_name = (
        getattr(comment.author, "full_name", None)
        or getattr(comment.author, "username", None)
        or "Someone"
    )
    preview = _truncate(comment.text or "", 90)
    clip_url = f"/clip/{comment.clip_id}"

    if comment.parent_id and comment.parent and comment.parent.author_id:
        target_id = comment.parent.author_id
        if target_id != comment.author_id:
            enqueue_push_to_users(
                [target_id],
                title=f"{author_name} replied to your comment",
                body=preview,
                url=clip_url,
                tag=f"comment-reply-{comment.clip_id}",
            )
        return

    clip_creator_id = getattr(comment.clip, "creator_id", None)
    if clip_creator_id and clip_creator_id != comment.author_id:
        enqueue_push_to_users(
            [clip_creator_id],
            title=f"{author_name} commented on your reflection",
            body=preview,
            url=clip_url,
            tag=f"clip-comment-{comment.clip_id}",
        )
