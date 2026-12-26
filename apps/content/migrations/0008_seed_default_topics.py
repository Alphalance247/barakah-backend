"""
Data migration: ensures the 12 curated Barakah Islamic learning topics exist
in every fresh or migrated database (Neon dev, staging, production, and local SQLite).
Strictly idempotent (`get_or_create` by slug) and never creates dummy clips or users.
"""
from django.db import migrations


DEFAULT_BARAKAH_TOPICS = [
    ("quran", "Quran & Tafsir", "menu_book"),
    ("seerah", "Seerah", "explore"),
    ("fiqh", "Fiqh Basics", "balance"),
    ("tazkiyah", "Tazkiyah (Soul)", "spa"),
    ("hadith", "Hadith & Sunnah", "history_edu"),
    ("duas", "Duas & Adhkar", "favorite"),
    ("prayer", "Prayer (Salah)", "front_hand"),
    ("character", "Character (Akhlaq)", "psychology"),
    ("family", "Family & Youth", "diversity_1"),
    ("fasting", "Fasting & Seasons", "bedtime"),
    ("heritage", "Islamic Heritage", "account_balance"),
    ("identity", "Modern Identity", "wb_twilight"),
]


def seed_default_topics(apps, schema_editor):
    Topic = apps.get_model("content", "Topic")
    for slug, name, icon_name in DEFAULT_BARAKAH_TOPICS:
        Topic.objects.get_or_create(
            slug=slug,
            defaults={
                "name": name,
                "icon_name": icon_name,
            },
        )


def noop_reverse(apps, schema_editor):
    # Do not delete user-referenced topics on reverse migration
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0007_clipuploadattachment_uploadedmedia_clip_published_at_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_default_topics, noop_reverse),
    ]
