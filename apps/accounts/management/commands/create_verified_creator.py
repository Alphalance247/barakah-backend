"""
Terminal management command to provision, promote, or revoke Verified Creator Studio accounts.

Examples:
    python manage.py create_verified_creator \
        --email creator@example.com \
        --username ustadh_bilal \
        --name "Ustadh Bilal"

    python manage.py create_verified_creator \
        --email existing@example.com \
        --username ustadh_bilal \
        --promote

    python manage.py create_verified_creator \
        --email creator@example.com \
        --revoke
"""
import re
import secrets
from django.core.management.base import BaseCommand, CommandError
from django.db.models import F
from apps.accounts.models import User

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,29}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


class Command(BaseCommand):
    help = "Create, promote, or revoke a Verified Creator account for the private Creator Studio."

    def add_arguments(self, parser):
        parser.add_argument(
            "--email",
            required=True,
            help="Login email address (private — never displayed publicly as their handle).",
        )
        parser.add_argument(
            "--username",
            default="",
            help="Public @username handle attached to this creator (3-30 chars, lowercase letters/digits/._-).",
        )
        parser.add_argument(
            "--name",
            default="",
            help="Public display name (e.g. 'Ustadh Bilal' or 'Verinoor Curated').",
        )
        parser.add_argument(
            "--password",
            default="",
            help="Password for studio login. If omitted when creating a new account, a strong password is generated.",
        )
        parser.add_argument(
            "--badge-title",
            default="Verified Creator",
            help="Public creator badge title (default: 'Verified Creator').",
        )
        parser.add_argument(
            "--specialty",
            default="Islamic Reminders",
            help="Creator specialty shown on public profile.",
        )
        parser.add_argument(
            "--bio",
            default="Sharing verified Islamic reminders and daily reflections.",
            help="Public creator bio.",
        )
        parser.add_argument(
            "--country",
            default="NG",
            help="2-letter country code (default: NG).",
        )
        parser.add_argument(
            "--promote",
            action="store_true",
            help="Promote an existing user with this email to verified creator status.",
        )
        parser.add_argument(
            "--revoke",
            action="store_true",
            help="Revoke verified creator status for this email and immediately invalidate active sessions.",
        )

    def handle(self, *args, **options):
        email = (options["email"] or "").strip().lower()
        if not EMAIL_RE.match(email):
            raise CommandError(f"Invalid email address: '{email}'")

        if options["revoke"]:
            user = User.objects.filter(email__iexact=email).first()
            if not user:
                raise CommandError(f"No user found with email '{email}'.")
            user.is_verified_creator = False
            if user.role == User.Role.SCHOLAR:
                user.role = User.Role.USER
            user.token_version = F("token_version") + 1
            user.save(update_fields=["is_verified_creator", "role", "token_version"])
            self.stdout.write(
                self.style.WARNING(
                    f"Revoked verified creator access for @{user.username} ({user.email}) and invalidated active sessions."
                )
            )
            return

        raw_username = (options["username"] or "").strip().lstrip("@").lower()
        raw_name = (options["name"] or "").strip()
        raw_password = options["password"] or ""

        existing = User.objects.filter(email__iexact=email).first()
        if existing:
            if not options["promote"]:
                raise CommandError(
                    f"A user with email '{email}' already exists (@{existing.username}). "
                    "Pass --promote to grant verified creator status (and optionally update --username / --password)."
                )
            update_fields = [
                "is_verified_creator",
                "role",
                "trust_level",
                "is_email_verified",
                "onboarding_completed",
                "is_active",
            ]
            if raw_username and raw_username != existing.username:
                self._validate_username(raw_username, exclude_user_id=existing.id)
                existing.username = raw_username
                update_fields.append("username")
            if raw_name:
                existing.full_name = raw_name[:150]
                update_fields.append("full_name")
            if options["badge_title"]:
                existing.badge_title = options["badge_title"].strip()[:80]
                update_fields.append("badge_title")
            if raw_password:
                if len(raw_password) < 8:
                    raise CommandError("Password must be at least 8 characters long.")
                existing.set_password(raw_password)
                existing.token_version = int(getattr(existing, "token_version", 1) or 1) + 1
                update_fields.extend(["password", "token_version"])

            existing.is_verified_creator = True
            existing.role = User.Role.SCHOLAR
            existing.trust_level = User.TrustLevel.TRUSTED
            existing.is_email_verified = True
            existing.onboarding_completed = True
            existing.is_active = True
            existing.save(update_fields=update_fields)

            self.stdout.write(self.style.SUCCESS("Promoted user to Verified Creator:"))
            self.stdout.write(f"  Email:    {existing.email}")
            self.stdout.write(f"  Username: @{existing.username}")
            self.stdout.write(f"  Name:     {existing.full_name}")
            if raw_password:
                self.stdout.write("  Password: (updated as provided)")
            return

        # Creating a brand-new verified creator account
        if not raw_username:
            raise CommandError(
                "--username is required when creating a new verified creator so their email is never used as a public handle."
            )
        self._validate_username(raw_username)

        display_name = raw_name or raw_username.replace("_", " ").replace(".", " ").title()
        generated_password = False
        password = raw_password
        if not password:
            password = f"Vn!{secrets.token_urlsafe(12)}"
            generated_password = True
        elif len(password) < 8:
            raise CommandError("Password must be at least 8 characters long.")

        user = User.objects.create_user(
            username=raw_username,
            email=email,
            password=password,
            full_name=display_name[:150],
            country_code=(options["country"] or "NG").strip()[:10],
            role=User.Role.SCHOLAR,
            is_verified_creator=True,
            badge_title=(options["badge_title"] or "Verified Creator").strip()[:80],
            specialty=(options["specialty"] or "Islamic Reminders").strip()[:80],
            bio=(options["bio"] or "").strip()[:320],
            trust_level=User.TrustLevel.TRUSTED,
            is_email_verified=True,
            onboarding_completed=True,
            is_active=True,
        )

        self.stdout.write(self.style.SUCCESS("Created Verified Creator account successfully:"))
        self.stdout.write(f"  Email:    {user.email}")
        self.stdout.write(f"  Username: @{user.username}")
        self.stdout.write(f"  Name:     {user.full_name}")
        if generated_password:
            self.stdout.write(f"  Password: {password}  (save this now — it will not be shown again)")
        else:
            self.stdout.write("  Password: (set as provided)")

    def _validate_username(self, username: str, *, exclude_user_id=None) -> None:
        if not USERNAME_RE.match(username):
            raise CommandError(
                f"Invalid username '{username}'. Use 3-30 lowercase characters (a-z, 0-9, '.', '_', '-'), starting with a letter or digit."
            )
        qs = User.objects.filter(username__iexact=username)
        if exclude_user_id is not None:
            qs = qs.exclude(id=exclude_user_id)
        if qs.exists():
            raise CommandError(f"Username '@{username}' is already taken. Choose another --username.")
