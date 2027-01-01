"""
"Known device" cookie: a browser that has signed in to an account gets its own login
attempt allowance, so strangers guessing passwords cannot lock the owner out.

The cookie grants nothing else. It is tied to the password hash, so changing the
password revokes every earlier cookie (logging out does not).
"""
import uuid

from django.conf import settings
from django.core import signing
from django.utils.crypto import constant_time_compare, salted_hmac

COOKIE_NAME = "barakah_known_device"
COOKIE_PATH = "/api/v1/auth/"
MAX_AGE_SECONDS = 180 * 24 * 3600
_SALT = "barakah-known-device-v1"


def _password_fingerprint(user) -> str:
    return salted_hmac(_SALT, user.password).hexdigest()


def known_device_id(request, user) -> str | None:
    """Returns this browser's device id if it has signed in to `user` before."""
    raw = request.COOKIES.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        data = signing.loads(raw, salt=_SALT, max_age=MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    if data.get("uid") != str(user.id) or not constant_time_compare(
        data.get("pw", ""), _password_fingerprint(user)
    ):
        return None
    return data.get("did")


def remember_device(request, response, user, *, samesite: str) -> None:
    value = signing.dumps(
        {
            "uid": str(user.id),
            "pw": _password_fingerprint(user),
            "did": known_device_id(request, user) or uuid.uuid4().hex,
        },
        salt=_SALT,
    )
    response.set_cookie(
        COOKIE_NAME,
        value,
        max_age=MAX_AGE_SECONDS,
        path=COOKIE_PATH,
        httponly=True,
        secure=not settings.DEBUG,
        samesite=samesite,
    )
