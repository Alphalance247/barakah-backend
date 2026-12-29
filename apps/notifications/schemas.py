"""
Pydantic / Django Ninja schemas for Barakah Web Push notifications.
"""
from typing import Optional
from ninja import Schema


class VapidPublicKeyOutput(Schema):
    public_key: str
    configured: bool


class PushSubscriptionInput(Schema):
    endpoint: str
    p256dh: str
    auth: str
    user_agent: Optional[str] = ""


class PushUnsubscribeInput(Schema):
    endpoint: Optional[str] = None


class PushStatusOutput(Schema):
    subscribed: bool
    active_devices: int
    notifications_enabled: bool
    configured: bool


class PushActionOutput(Schema):
    status: str
    active_devices: int
    notifications_enabled: bool
    message: str
