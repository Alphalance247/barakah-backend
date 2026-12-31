"""
Django Ninja API endpoints for Barakah Web Push Notifications (/api/v1/notifications/).
"""
from urllib.parse import urlparse
from django.conf import settings
from django.http import HttpRequest
from ninja import Router
from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import require_authenticated_user
from apps.common.ratelimit import rate_limit
from .models import PushSubscription
from .schemas import (
    PushActionOutput,
    PushStatusOutput,
    PushSubscriptionInput,
    PushUnsubscribeInput,
    VapidPublicKeyOutput,
)
from .services import is_push_configured, send_push_to_user_ids

notifications_router = Router()


def _validate_push_endpoint(endpoint: str) -> str:
    clean = (endpoint or "").strip()
    if not clean or len(clean) > 2048:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_PUSH_ENDPOINT",
            message="Invalid push subscription endpoint.",
        )
    parsed = urlparse(clean)
    if parsed.scheme != "https" or not parsed.netloc:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_PUSH_ENDPOINT",
            message="Push subscription endpoint must be a valid HTTPS URL.",
        )
    return clean


@notifications_router.get("/vapid-public-key", response=VapidPublicKeyOutput)
def get_vapid_public_key(request: HttpRequest):
    """Public endpoint returning the VAPID public key needed by PushManager.subscribe()."""
    return {
        "public_key": (getattr(settings, "VAPID_PUBLIC_KEY", "") or "").strip(),
        "configured": is_push_configured(),
    }


@notifications_router.get("/status", response=PushStatusOutput)
def get_push_status(request: HttpRequest):
    """Authenticated endpoint returning the user's push subscription status."""
    user = require_authenticated_user(request)
    active_devices = PushSubscription.objects.filter(
        user=user, is_active=True
    ).count()
    return {
        "subscribed": active_devices > 0,
        "active_devices": active_devices,
        "notifications_enabled": bool(user.notifications_enabled),
        "configured": is_push_configured(),
    }


@notifications_router.post("/subscribe", response=PushActionOutput)
@rate_limit("push_subscribe", limit=30, window_seconds=300)
def subscribe_push(request: HttpRequest, payload: PushSubscriptionInput):
    """Registers or refreshes a device's Web Push subscription and enables notifications."""
    user = require_authenticated_user(request)
    endpoint = _validate_push_endpoint(payload.endpoint)
    p256dh = (payload.p256dh or "").strip()
    auth = (payload.auth or "").strip()
    if not p256dh or not auth:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_PUSH_KEYS",
            message="Push subscription keys (p256dh and auth) are required.",
        )

    user_agent = (
        payload.user_agent
        or request.headers.get("User-Agent", "")
    ).strip()[:255]

    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "user": user,
            "p256dh": p256dh,
            "auth": auth,
            "user_agent": user_agent,
            "is_active": True,
            "failure_count": 0,
        },
    )

    if not user.notifications_enabled:
        user.notifications_enabled = True
        user.save(update_fields=["notifications_enabled"])

    active_devices = PushSubscription.objects.filter(
        user=user, is_active=True
    ).count()
    return {
        "status": "ok",
        "active_devices": active_devices,
        "notifications_enabled": True,
        "message": "Push notifications enabled on this device.",
    }


@notifications_router.post("/unsubscribe", response=PushActionOutput)
@rate_limit("push_unsubscribe", limit=30, window_seconds=300)
def unsubscribe_push(request: HttpRequest, payload: PushUnsubscribeInput):
    """Deactivates a device's Web Push subscription (or all devices if endpoint is omitted)."""
    user = require_authenticated_user(request)
    endpoint = (payload.endpoint or "").strip()

    if endpoint:
        PushSubscription.objects.filter(
            user=user, endpoint=endpoint
        ).update(is_active=False)
    else:
        PushSubscription.objects.filter(user=user).update(is_active=False)

    active_devices = PushSubscription.objects.filter(
        user=user, is_active=True
    ).count()

    if active_devices == 0 and user.notifications_enabled:
        user.notifications_enabled = False
        user.save(update_fields=["notifications_enabled"])

    return {
        "status": "ok",
        "active_devices": active_devices,
        "notifications_enabled": bool(user.notifications_enabled),
        "message": "Push notifications paused on this device.",
    }


@notifications_router.post("/test", response=PushActionOutput)
@rate_limit("push_test", limit=5, window_seconds=300)
def send_test_push(request: HttpRequest):
    """Sends a calm verification push notification to the caller's active devices."""
    user = require_authenticated_user(request)
    if not is_push_configured():
        raise StructuredAPIError(
            status_code=503,
            code="PUSH_NOT_CONFIGURED",
            message="Push notifications are not configured on the server yet.",
        )

    sent = send_push_to_user_ids(
        [user.id],
        title="Verinoor notifications active",
        body="You'll receive calm updates when your reflections go live or followed creators post.",
        url="/profile",
        tag="barakah-test",
    )
    active_devices = PushSubscription.objects.filter(
        user=user, is_active=True
    ).count()
    return {
        "status": "ok",
        "active_devices": active_devices,
        "notifications_enabled": bool(user.notifications_enabled),
        "message": (
            f"Test notification sent to {sent} device(s)."
            if sent > 0
            else "No active push devices found for your account."
        ),
    }
