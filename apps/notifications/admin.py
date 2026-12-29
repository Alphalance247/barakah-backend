from django.contrib import admin
from .models import PushSubscription


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("user", "is_active", "failure_count", "last_used_at", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("user__username", "user__email", "endpoint")
    readonly_fields = ("created_at", "updated_at", "last_used_at")
