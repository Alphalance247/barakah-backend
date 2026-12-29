"""
Management command to generate a fresh ECDSA P-256 VAPID key pair for Web Push.

Usage:
    python manage.py generate_vapid_keys
"""
import base64
from django.core.management.base import BaseCommand
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class Command(BaseCommand):
    help = "Generate a VAPID public/private key pair for Web Push notifications."

    def handle(self, *args, **options):
        private_key = ec.generate_private_key(ec.SECP256R1())
        private_bytes = private_key.private_numbers().private_value.to_bytes(32, "big")
        public_bytes = private_key.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )

        self.stdout.write(self.style.SUCCESS("Generated fresh VAPID keys:\n"))
        self.stdout.write(f"VAPID_PUBLIC_KEY={_b64url(public_bytes)}")
        self.stdout.write(f"VAPID_PRIVATE_KEY={_b64url(private_bytes)}")
        self.stdout.write("VAPID_SUBJECT=mailto:support@barakah.app")
