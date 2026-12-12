from django.conf import settings
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import (
    User,
    CreatorFollow,
    PasswordResetRequest,
    EmailVerificationCode,
)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = (
        "email",
        "username",
        "full_name",
        "is_email_verified",
        "role",
        "is_verified_creator",
        "country_code",
        "onboarding_completed",
        "daily_watch_limit",
    )
    list_filter = (
        "is_email_verified",
        "role",
        "is_verified_creator",
        "onboarding_completed",
        "country_code",
        "daily_watch_limit",
    )
    search_fields = ("email", "username", "full_name", "institution")
    ordering = ("-date_joined",)
    fieldsets = BaseUserAdmin.fieldsets + (
        (
            "Barakah Profile & Scholar Verification",
            {
                "fields": (
                    "full_name",
                    "is_email_verified",
                    "country_code",
                    "avatar_url",
                    "bio",
                    "age_group",
                    "gender",
                    "role",
                    "is_verified_creator",
                    "badge_title",
                    "specialty",
                    "institution",
                    "daily_watch_limit",
                    "onboarding_completed",
                    "selected_topic_slugs",
                )
            },
        ),
    )


@admin.register(EmailVerificationCode)
class EmailVerificationCodeAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "code_display",
        "purpose",
        "attempts",
        "is_used",
        "expires_at",
        "created_at",
    )
    list_filter = ("purpose", "is_used")
    search_fields = ("user__email",)
    readonly_fields = ("code_display", "attempts", "created_at", "updated_at")

    @admin.display(description="Verification code")
    def code_display(self, obj: EmailVerificationCode) -> str:
        # Never expose live OTP codes in plain text in production admin;
        # only show in local DEBUG=True development while SMTP is disabled.
        if settings.DEBUG:
            return f"{obj.code} (local dev)"
        return "•••••• (redacted)"

    def get_exclude(self, request, obj=None):
        # Always hide the raw `code` form field so it cannot be edited or leaked in prod
        return ("code",)


@admin.register(PasswordResetRequest)
class PasswordResetRequestAdmin(admin.ModelAdmin):
    list_display = ("user", "masked_token", "attempts", "is_used", "expires_at", "created_at")
    list_filter = ("is_used",)
    search_fields = ("user__email",)
    readonly_fields = ("masked_token", "attempts", "created_at", "updated_at")

    @admin.display(description="Reset token")
    def masked_token(self, obj: PasswordResetRequest) -> str:
        if settings.DEBUG and obj.reset_token:
            return f"•••{obj.reset_token[-6:]} (local dev)"
        return "•••••••• (redacted)"

    def get_exclude(self, request, obj=None):
        return ("reset_token",)


@admin.register(CreatorFollow)
class CreatorFollowAdmin(admin.ModelAdmin):
    list_display = ("follower", "creator", "notifications_enabled", "created_at")
    list_filter = ("notifications_enabled",)
