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
        "code",
        "purpose",
        "is_used",
        "expires_at",
        "created_at",
    )
    list_filter = ("purpose", "is_used")
    search_fields = ("user__email", "code")


@admin.register(PasswordResetRequest)
class PasswordResetRequestAdmin(admin.ModelAdmin):
    list_display = ("user", "reset_token", "is_used", "expires_at", "created_at")
    list_filter = ("is_used",)
    search_fields = ("user__email", "reset_token")


@admin.register(CreatorFollow)
class CreatorFollowAdmin(admin.ModelAdmin):
    list_display = ("follower", "creator", "notifications_enabled", "created_at")
    list_filter = ("notifications_enabled",)
