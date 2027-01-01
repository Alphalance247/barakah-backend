"""Cross-site request forgery protection for the cookie-authenticated JSON API."""
from urllib.parse import urlsplit

from django.conf import settings
from django.http import JsonResponse

SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")
AUTH_COOKIE_NAME = "barakah_http_token"


def _origin_of(url: str) -> str:
    parts = urlsplit(url.strip())
    return f"{parts.scheme}://{parts.netloc}".lower()


class ApiOriginCheckMiddleware:
    """
    Ninja views authenticate inside the view, so Django's CSRF token check never
    runs for them. Instead, reject unsafe cookie-carrying requests whose `Origin`
    (or `Referer`) is neither this host nor a configured frontend origin.

    Browsers always send `Origin` on cross-site unsafe requests, so a request with
    neither header did not come from another website.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if self._is_forged(request):
            return JsonResponse(
                {
                    "status": "error",
                    "code": "ORIGIN_NOT_ALLOWED",
                    "message": "This request came from a website that is not allowed.",
                    "field_errors": {},
                },
                status=403,
            )
        return self.get_response(request)

    def _is_forged(self, request) -> bool:
        if request.method in SAFE_METHODS or not request.path.startswith("/api/"):
            return False
        if not (
            AUTH_COOKIE_NAME in request.COOKIES
            or settings.SESSION_COOKIE_NAME in request.COOKIES
        ):
            return False
        # Local development allows every origin (see settings.local)
        if settings.DEBUG and getattr(settings, "CORS_ALLOW_ALL_ORIGINS", False):
            return False

        source = request.headers.get("Origin") or request.headers.get("Referer")
        if not source:
            return False
        origin = _origin_of(source)
        if urlsplit(origin).netloc == request.get_host().lower():
            return False
        allowed = {
            _origin_of(o)
            for o in (
                *getattr(settings, "CORS_ALLOWED_ORIGINS", []),
                *getattr(settings, "CSRF_TRUSTED_ORIGINS", []),
            )
        }
        return origin not in allowed
