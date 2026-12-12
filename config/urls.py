"""Root URL configuration for Barakah backend."""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path
from .api import api

admin.site.site_header = "Barakah Sacred Verification & Sanctuary Admin"
admin.site.site_title = "Barakah Admin"
admin.site.index_title = "Scholar Verification Queue & Content Management"

urlpatterns = [
    path(settings.DJANGO_ADMIN_PATH, admin.site.urls),
    path("api/v1/", api.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
