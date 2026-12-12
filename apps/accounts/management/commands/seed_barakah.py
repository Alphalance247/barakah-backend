"""
Seeds ONLY Barakah's canonical Islamic topic taxonomy for `/onboarding` and `/library`.

Safety guarantees:
- Refuses to run in production (`DEBUG=False`) unless explicitly passed `--allow-production`.
- Never creates user accounts or hard-coded passwords (use `python manage.py createsuperuser`).
- Never creates invented scholar clips, fake engagement counters, or expiring mockup URLs.
- Never reassigns or deletes any user's clips, collections, or bookmarks.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from apps.content.models import Topic


CANONICAL_TOPICS = [
    ("quran", "Quran & Tafsir", "menu_book"),
    ("prayer", "Prayer (Salah)", "front_hand"),
    ("seerah", "Seerah", "explore"),
    ("character", "Character (Akhlaq)", "psychology"),
    ("family", "Family & Youth", "diversity_1"),
    ("duas", "Duas & Adhkar", "favorite"),
    ("fiqh", "Fiqh Basics", "balance"),
    ("fasting", "Fasting & Seasons", "bedtime"),
    ("hadith", "Hadith & Sunnah", "history_edu"),
    ("tazkiyah", "Tazkiyah (Soul)", "spa"),
    ("identity", "Modern Identity", "wb_twilight"),
    ("heritage", "Islamic Heritage", "account_balance"),
]


class Command(BaseCommand):
    help = "Non-destructively seeds Barakah's canonical Topic categories (zero dummy users or clips)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--allow-production",
            action="store_true",
            help="Explicitly allow seeding the canonical Topic taxonomy when DEBUG=False.",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG and not options.get("allow_production"):
            raise CommandError(
                "Refusing to run seed_barakah while DEBUG=False. "
                "Pass --allow-production if you intentionally want to ensure canonical Topic records exist."
            )

        created_count = 0
        for slug, name, icon_name in CANONICAL_TOPICS:
            _, created = Topic.objects.get_or_create(
                slug=slug,
                defaults={
                    "name": name,
                    "icon_name": icon_name,
                    "clips_count": 0,
                },
            )
            if created:
                created_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Ensured {len(CANONICAL_TOPICS)} canonical Topic categories exist "
                f"({created_count} newly created). No user accounts or sample clips were created or modified."
            )
        )
