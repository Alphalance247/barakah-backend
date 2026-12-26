"""
Brevo v3 HTTPS API Email Backend for Barakah.

Sends all transactional verification and password-reset emails strictly through
Brevo's HTTPS Web API (`https://api.brevo.com/v3/smtp/email`, port 443), which
works reliably both locally and on Railway Free/Trial/Hobby plans (where outbound
SMTP ports 25, 465, and 587 are blocked).
"""
from email.utils import parseaddr
import json
import logging
import urllib.error
import urllib.request
from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)


def _split_sender(raw_from: str) -> tuple[str, str]:
    """Splits `'Barakah Sanctuary <sender@example.com>'` into `(name, email)`."""
    name, addr = parseaddr(raw_from or "")
    return name.strip(), addr.strip()


def _extract_html_alternative(message) -> str | None:
    """Returns the first `text/html` alternative attached to a Django EmailMessage, if any."""
    for alt in getattr(message, "alternatives", None) or ():
        if isinstance(alt, tuple) and len(alt) == 2:
            content, mimetype = alt
            if mimetype == "text/html" and content:
                return str(content)
        elif getattr(alt, "mimetype", None) == "text/html" and getattr(alt, "content", None):
            return str(alt.content)
    return None


class BrevoAPIEmailBackend(BaseEmailBackend):
    """
    Django EmailBackend backed strictly by Brevo's v3 HTTPS Web API (`/v3/smtp/email`).
    Requires `BREVO_API_KEY` (`xkeysib-...`) and a Brevo-verified `DEFAULT_FROM_EMAIL`.
    """

    api_url = "https://api.brevo.com/v3/smtp/email"

    def __init__(self, fail_silently: bool = False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.api_key = getattr(settings, "BREVO_API_KEY", "").strip()
        self.timeout = int(getattr(settings, "EMAIL_API_TIMEOUT", 15))

    def send_messages(self, email_messages) -> int:
        if not email_messages:
            return 0
        if not self.api_key:
            err = RuntimeError(
                "BREVO_API_KEY is not configured. Set a valid Brevo v3 API key (xkeysib-...) in your environment."
            )
            if self.fail_silently:
                logger.error("%s", err)
                return 0
            raise err

        sent_count = 0
        for message in email_messages:
            if not getattr(message, "to", None):
                continue
            try:
                self._send_one(message)
                sent_count += 1
            except Exception:
                if not self.fail_silently:
                    raise
                logger.exception("Brevo email delivery failed (fail_silently=True)")
        return sent_count

    def _send_one(self, message) -> None:
        from_name, from_email = _split_sender(
            message.from_email or settings.DEFAULT_FROM_EMAIL
        )
        if not from_email:
            raise ValueError(
                "DEFAULT_FROM_EMAIL must contain a valid Brevo-verified sender email address."
            )

        sender: dict[str, str] = {"email": from_email}
        if from_name:
            sender["name"] = from_name

        payload: dict = {
            "sender": sender,
            "to": [{"email": addr} for addr in message.to],
            "subject": str(message.subject or ""),
            "textContent": str(message.body or ""),
        }
        if getattr(message, "cc", None):
            payload["cc"] = [{"email": addr} for addr in message.cc]
        if getattr(message, "bcc", None):
            payload["bcc"] = [{"email": addr} for addr in message.bcc]
        if getattr(message, "reply_to", None):
            reply_name, reply_addr = _split_sender(message.reply_to[0])
            if reply_addr:
                payload["replyTo"] = (
                    {"email": reply_addr, "name": reply_name}
                    if reply_name
                    else {"email": reply_addr}
                )
        html_body = _extract_html_alternative(message)
        if html_body:
            payload["htmlContent"] = html_body

        req = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "api-key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                if status not in (200, 201, 202):
                    body = resp.read().decode("utf-8", errors="replace")
                    raise RuntimeError(f"Brevo API returned HTTP {status}: {body[:300]}")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            logger.error(
                "Brevo API HTTP %s while sending to %s: %s",
                exc.code,
                message.to,
                err_body[:500],
            )
            raise RuntimeError(f"Brevo API HTTP {exc.code}: {err_body[:300]}") from exc
