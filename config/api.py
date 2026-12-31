"""
Root Django Ninja API v1 instance for Barakah.
Includes unified, structured JSON error handling (`status`, `code`, `message`, `field_errors`)
so the frontend always receives clear, actionable error payloads.
"""
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpRequest
from ninja import NinjaAPI
from ninja.errors import ValidationError as NinjaValidationError, HttpError
from apps.accounts.api import auth_router, profiles_router, StructuredAPIError
from apps.content.api import content_router, library_router
from apps.content.creator_studio_api import creator_studio_router
from apps.feed.api import feed_router
from apps.interactions.api import interactions_router, saved_router
from apps.moderation.api import moderation_router
from apps.notifications.api import notifications_router

api = NinjaAPI(
    title="Barakah Sanctuary API",
    version="1.0.0",
    description=(
        "Verified Islamic short-video and lecture PWA backend. "
        "Enforces the 180-second (3-minute) clip duration cap, finite daily Fajr watch quota, "
        "and Automated Sacred Verification queue."
    ),
    urls_namespace="barakah_api_v1",
)


@api.exception_handler(StructuredAPIError)
def handle_structured_api_error(request: HttpRequest, exc: StructuredAPIError):
    """Returns a clean, consistent JSON error payload with optional per-field errors."""
    return api.create_response(
        request,
        {
            "status": "error",
            "code": exc.code,
            "message": exc.message,
            "field_errors": exc.field_errors,
        },
        status=exc.status_code,
    )


@api.exception_handler(NinjaValidationError)
def handle_ninja_validation_error(request: HttpRequest, exc: NinjaValidationError):
    """Formats Pydantic / Ninja 422 schema validation errors into a human-friendly field_errors map."""
    field_errors: dict[str, str] = {}
    first_message = "Please check the highlighted fields and try again."

    for err in exc.errors:
        loc = err.get("loc", [])
        field_name = str(loc[-1]) if loc else "form"
        raw_msg = str(err.get("msg", "Invalid value."))
        clean_msg = raw_msg.removeprefix("Value error, ").capitalize()
        field_errors[field_name] = clean_msg
        if first_message == "Please check the highlighted fields and try again.":
            first_message = f"{field_name.replace('_', ' ').title()}: {clean_msg}"

    return api.create_response(
        request,
        {
            "status": "error",
            "code": "VALIDATION_ERROR",
            "message": first_message,
            "field_errors": field_errors,
        },
        status=422,
    )


@api.exception_handler(HttpError)
def handle_http_error(request: HttpRequest, exc: HttpError):
    """Wraps standard Ninja HttpErrors into the unified Barakah error envelope."""
    return api.create_response(
        request,
        {
            "status": "error",
            "code": "HTTP_ERROR",
            "message": str(exc.message),
            "field_errors": {},
        },
        status=exc.status_code,
    )


@api.exception_handler(DjangoValidationError)
def handle_django_validation_error(request: HttpRequest, exc: DjangoValidationError):
    """Prevents unhandled Django ValidationErrors (such as malformed UUID lookups) from crashing with 500."""
    raw_messages = exc.messages if hasattr(exc, "messages") else [str(exc)]
    combined = " ".join(str(m) for m in raw_messages)
    if "not a valid uuid" in combined.lower():
        return api.create_response(
            request,
            {
                "status": "error",
                "code": "NOT_FOUND",
                "message": "The requested resource could not be found.",
                "field_errors": {},
            },
            status=404,
        )
    return api.create_response(
        request,
        {
            "status": "error",
            "code": "VALIDATION_ERROR",
            "message": raw_messages[0] if raw_messages else "Invalid request data.",
            "field_errors": {},
        },
        status=400,
    )


@api.get("/health", tags=["System"])
def health_check(request):
    """Health check endpoint verifying API & domain constraints."""
    return {
        "status": "ok",
        "service": "barakah-backend",
        "max_clip_duration_seconds": getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180),
        "default_daily_watch_limit": getattr(settings, "BARAKAH_DEFAULT_DAILY_WATCH_LIMIT", 30),
        "reset_cycle": "Fajr (05:12 AM)",
    }


api.add_router("/auth/", auth_router, tags=["Authentication & Onboarding"])
api.add_router("/profiles/", profiles_router, tags=["User & Public Creator Profiles"])
api.add_router("/feed/", feed_router, tags=["Finite Daily Feed"])
api.add_router("/content/", content_router, tags=["Upload & Sacred Verification"])
api.add_router("/creator-studio/", creator_studio_router, tags=["Verified Creator Studio"])
api.add_router("/library/", library_router, tags=["Topic Library & Discovery"])
api.add_router("/interactions/", interactions_router, tags=["Likes, Comments & Moderation"])
api.add_router("/saved/", saved_router, tags=["Saved Collections & Fajr Reminders"])
api.add_router("/moderation/", moderation_router, tags=["Automated Content Verification & Review Queue"])
api.add_router("/notifications/", notifications_router, tags=["Web Push Notifications"])
