"""
Seeds the Barakah database with:
1. Admin Superuser (`admin@barakah.app` / `BarakahAdmin123!`) for the Django Admin Dashboard.
2. Default Creator (`tariq@barakah.app` / `BarakahUser123!`) and Verified Scholars.
3. The 12 Curated Islamic Topics for `/onboarding` and `/library`.
4. Full Library Catalog of 'Popular this week' and 'Explore Short Clips' with distinct timestamps,
   durations (45s - 90s), view counts, and save counts for testing filters and sorting.
"""
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone
from apps.accounts.models import User
from apps.content.models import Topic, Clip


ONBOARDING_TOPICS_SEED = [
    ("quran", "Quran & Tafsir", "menu_book", 180),
    ("prayer", "Prayer (Salah)", "front_hand", 95),
    ("seerah", "Seerah", "explore", 140),
    ("character", "Character (Akhlaq)", "psychology", 110),
    ("family", "Family & Youth", "diversity_1", 75),
    ("duas", "Duas & Adhkar", "favorite", 130),
    ("fiqh", "Fiqh Basics", "balance", 85),
    ("fasting", "Fasting & Seasons", "bedtime", 60),
    ("hadith", "Hadith & Sunnah", "history_edu", 165),
    ("tazkiyah", "Tazkiyah (Soul)", "spa", 90),
    ("identity", "Modern Identity", "wb_twilight", 105),
    ("heritage", "Islamic Heritage", "account_balance", 80),
]

IMG_KHUSHU = "https://lh3.googleusercontent.com/aida-public/AB6AXuDoU1Ub7dlxDm2tJDwlNMExW4vaVYwqbxwpvMKdE7heb5DWx4M_3VHhYa3YD3p4g8ZjxsHCYOnH_ezyuADMe93l4l2J8Kyi4Knt-sMT85D8TqSNlguXsWKtp8FxavQABvLFHoHffEODvaagjuWNbiD3GQOD1t8O8fgRx9eobxaTWz5_b_O15WgW-UYEaeNe1-kAf9VjnsnyPV22k1RvAhkSVnbFdiI05NvjOgF9Up8"
IMG_TRIALS = "https://lh3.googleusercontent.com/aida-public/AB6AXuBsoe0rzpMs1U21yB0FQpLuK6Q_N-e6H_UmMg9FUpGzkK5pFDu6kJQqvLJaqgX8Af-35cc9OW9W3ypasmo6_QtLH0o8o0kqh1F5I76O1FrjkLyOp-kO0jbAUTAmT4Hsj0H21sZoG1ZngVL4hY-IDopTR4UkBLaQ4jB3c1sugUiZILizFksYQE-rQ2dHT5MfilRYmpswQS-35wcnIzsnDZ2Zn7T3FgHt97zrIEBtMa4"
IMG_GRATITUDE = "https://lh3.googleusercontent.com/aida-public/AB6AXuBgkoZ3GGofXLHC5tk35xZn-tcjXtuDml9lmT_zvKdltWgSYrxhl51QO8A0VVUEzcQ821fmOlRKMwF9wXFWfI3oCwhm2-01iTJrvZvZphi1B2ICYYJvkSIWkBj36c-LqKsylddArPYhlvJygCRjIp6kA56nJ5oaMFw2d6os_ZpQKQRQY5gCog3ROov0XAPLsfd_lJtu14n0A7YHWfdcvgweHHwW3TQjxvXt4Gp7Mf4"
IMG_FAJR = "https://lh3.googleusercontent.com/aida-public/AB6AXuDfK5lZeHrzp0-ASdOKABN4476iRwWAinQKVpU1LU4dhv9YNgGItjb-Y8pZeompJGRw9HzRpWxHKLDKQ4BJ8E9WDisgirvkbjlVEqzotv6g1-3gq1ymDb5FjgHGOfJ6IlSUzx1YJBk65hDowgFn-elmsauCEVa7p2LkSW_Mt3YjQAHFZTzGAXfvWd3bOCuKGSVXWXx-6NSDTPAqDDnV_OcFwWPZasQPdg7-jdaq-ow"

LIBRARY_CLIPS_SEED = [
    # Popular This Week (also appear in Explore Clips)
    {
        "title": "The Secret to Khushu",
        "caption": "Presence in salah begins the moment you pause your worldly tasks to answer the Adhan.",
        "scholar_name": "Ustadh Bilal Ismail",
        "institute_name": "AlKauthar Institute",
        "filter_key": "prayer",
        "category_label": "Prayer • Focus",
        "is_popular_this_week": True,
        "duration_seconds": 90,
        "views_count": 740_000,
        "likes_count": 42_000,
        "saves_count": 18_500,
        "poster_url": IMG_KHUSHU,
        "video_url": "/videos/feedb2.mp4",
        "hours_ago": 4,
    },
    {
        "title": "Why Trials are Blessings",
        "caption": "Every test from Allah carries a hidden gift of closeness to Him. Look for the mercy inside the difficulty.",
        "scholar_name": "Dr. Haifaa Younis",
        "institute_name": "Jannah Institute",
        "filter_key": "akhlaq",
        "category_label": "Spiritual Growth",
        "is_popular_this_week": True,
        "duration_seconds": 90,
        "views_count": 1_250_000,
        "likes_count": 88_000,
        "saves_count": 34_200,
        "poster_url": IMG_TRIALS,
        "video_url": "/videos/feed3.mp4",
        "hours_ago": 10,
    },
    {
        "title": "Living with Gratitude",
        "caption": "When you thank Allah for the small blessings in your morning, He opens doors you never imagined.",
        "scholar_name": "Sh. Omar Suleiman",
        "institute_name": "Yaqeen Institute",
        "filter_key": "duas",
        "category_label": "Daily Sunnah",
        "is_popular_this_week": True,
        "duration_seconds": 90,
        "views_count": 980_000,
        "likes_count": 64_000,
        "saves_count": 29_100,
        "poster_url": IMG_GRATITUDE,
        "video_url": "/videos/feed4.mp4",
        "hours_ago": 18,
    },
    {
        "title": "Surah Ad-Duha: Hope in Hardship",
        "caption": "Your Lord has not taken leave of you, nor has He detested you. Morning light always follows the quiet night.",
        "scholar_name": "Dr. Omar Farooq",
        "institute_name": "Al-Azhar University",
        "filter_key": "quran",
        "category_label": "Quran & Tafsir",
        "is_popular_this_week": True,
        "duration_seconds": 75,
        "views_count": 620_000,
        "likes_count": 41_500,
        "saves_count": 21_400,
        "poster_url": IMG_FAJR,
        "video_url": "/videos/feed1.mp4",
        "hours_ago": 2,
    },
    # Explore Short Clips Grid
    {
        "title": "Patience in hardships",
        "caption": "Sabr is not passive waiting—it is active trust in Allah's wisdom while taking sincere steps forward.",
        "scholar_name": "Dr. Haifaa Younis",
        "institute_name": "Jannah Institute",
        "filter_key": "akhlaq",
        "category_label": "Character (Akhlaq)",
        "is_popular_this_week": False,
        "duration_seconds": 58,
        "views_count": 416_000,
        "likes_count": 31_000,
        "saves_count": 14_200,
        "poster_url": IMG_TRIALS,
        "video_url": "/videos/feed3.mp4",
        "hours_ago": 6,
    },
    {
        "title": "Surah Al-Kahf reflection",
        "caption": "Four stories in Surah Al-Kahf protect the believer from four great trials: faith, wealth, knowledge, and power.",
        "scholar_name": "Ustadh Nouman Ali Khan",
        "institute_name": "Bayyinah Institute",
        "filter_key": "quran",
        "category_label": "Quran & Tafsir",
        "is_popular_this_week": False,
        "duration_seconds": 80,
        "views_count": 1_600_000,
        "likes_count": 112_000,
        "saves_count": 48_900,
        "poster_url": IMG_KHUSHU,
        "video_url": "/videos/feed5.mp4",
        "hours_ago": 14,
    },
    {
        "title": "Tahajjud blessing",
        "caption": "An arrow shot in the last third of the night never misses its target. Whisper your needs to Ar-Rahman.",
        "scholar_name": "Sh. Omar Suleiman",
        "institute_name": "Yaqeen Institute",
        "filter_key": "prayer",
        "category_label": "Prayer (Salah)",
        "is_popular_this_week": False,
        "duration_seconds": 90,
        "views_count": 890_000,
        "likes_count": 59_000,
        "saves_count": 31_700,
        "poster_url": IMG_GRATITUDE,
        "video_url": "/videos/feed1.mp4",
        "hours_ago": 22,
    },
    {
        "title": "Daily morning adhkar",
        "caption": "Fortify your heart after Fajr with the authentic prophetic morning remembrances.",
        "scholar_name": "Mufti Menk",
        "institute_name": "Sacred Footsteps",
        "filter_key": "duas",
        "category_label": "Duas & Adhkar",
        "is_popular_this_week": False,
        "duration_seconds": 45,
        "views_count": 63_400,
        "likes_count": 7_400,
        "saves_count": 4_100,
        "poster_url": IMG_KHUSHU,
        "video_url": "/videos/feed4.mp4",
        "hours_ago": 1,
    },
    {
        "title": "Dua for inner tranquility",
        "caption": "O Turner of the hearts, keep my heart firm upon Your religion and fill my chest with sakina.",
        "scholar_name": "Dr. Omar Farooq",
        "institute_name": "Al-Azhar University",
        "filter_key": "duas",
        "category_label": "Duas & Adhkar",
        "is_popular_this_week": False,
        "duration_seconds": 72,
        "views_count": 245_000,
        "likes_count": 19_800,
        "saves_count": 11_300,
        "poster_url": IMG_TRIALS,
        "video_url": "/videos/feedb2.mp4",
        "hours_ago": 30,
    },
    {
        "title": "Etiquettes of seeking knowledge",
        "caption": "Knowledge is not measured by volume of debate, but by the humility and adab it produces in your character.",
        "scholar_name": "Ustadh Bilal Ismail",
        "institute_name": "AlKauthar Institute",
        "filter_key": "akhlaq",
        "category_label": "Character (Akhlaq)",
        "is_popular_this_week": False,
        "duration_seconds": 90,
        "views_count": 512_000,
        "likes_count": 38_400,
        "saves_count": 19_200,
        "poster_url": IMG_GRATITUDE,
        "video_url": "/videos/feed5.mp4",
        "hours_ago": 42,
    },
    {
        "title": "Prophetic Kindness in the Home",
        "caption": "The best of you are those who are best to their families—gentleness is the sunnah that transforms a house into a sanctuary.",
        "scholar_name": "Sh. Omar Suleiman",
        "institute_name": "Yaqeen Institute",
        "filter_key": "seerah",
        "category_label": "Seerah & Sunnah",
        "is_popular_this_week": False,
        "duration_seconds": 54,
        "views_count": 328_000,
        "likes_count": 26_100,
        "saves_count": 15_800,
        "poster_url": IMG_FAJR,
        "video_url": "/videos/feed1.mp4",
        "hours_ago": 8,
    },
    {
        "title": "Healing the Restless Heart",
        "caption": "Tazkiyah begins when you replace pointless noise with quiet dhikr and reflection upon the signs of Allah.",
        "scholar_name": "Dr. Omar Farooq",
        "institute_name": "Al-Azhar University",
        "filter_key": "tazkiyah",
        "category_label": "Tazkiyah (Soul)",
        "is_popular_this_week": False,
        "duration_seconds": 50,
        "views_count": 189_000,
        "likes_count": 15_900,
        "saves_count": 9_400,
        "poster_url": IMG_TRIALS,
        "video_url": "/videos/feed3.mp4",
        "hours_ago": 3,
    },
]


class Command(BaseCommand):
    help = "Seeds Barakah superuser, scholars, 12 onboarding topics, and full Library catalog."

    def handle(self, *args, **options):
        # 1. Admin Superuser
        admin_email = "admin@barakah.app"
        admin_user, created = User.objects.get_or_create(
            email=admin_email,
            defaults={
                "username": "barakah.admin",
                "full_name": "Barakah Sanctuary Admin",
                "country_code": "US",
                "role": User.Role.MODERATOR,
                "is_staff": True,
                "is_superuser": True,
                "is_verified_creator": True,
                "is_email_verified": True,
                "onboarding_completed": True,
            },
        )
        if created:
            admin_user.set_password("BarakahAdmin123!")
            admin_user.save()

        # 2. Default User (Brother Tariq Al-Hashimi)
        tariq, created = User.objects.get_or_create(
            email="tariq@barakah.app",
            defaults={
                "username": "tariq.hashimi",
                "full_name": "Brother Tariq Al-Hashimi",
                "country_code": "US",
                "role": User.Role.SCHOLAR,
                "is_verified_creator": True,
                "is_email_verified": True,
                "badge_title": "Verified Creator • Tadabbur",
                "specialty": "Tadabbur",
                "institution": "Barakah Sanctuary",
                "bio": "Sharing intentional Tadabbur reflections, Qur'an insights, and Fajr reminders for daily peace.",
                "avatar_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs",
                "followers_count": 1200,
                "following_count": 18,
                "uploads_count": 8,
                "barakah_views_count": 48500,
                "onboarding_completed": True,
                "selected_topic_slugs": ["quran", "prayer", "seerah", "character"],
            },
        )
        if created:
            tariq.set_password("BarakahUser123!")
            tariq.save()

        # 3. Dr. Omar Farooq
        omar, created = User.objects.get_or_create(
            email="omar.farooq@barakah.app",
            defaults={
                "username": "dr-omar-farooq",
                "full_name": "Dr. Omar Farooq",
                "country_code": "US",
                "role": User.Role.SCHOLAR,
                "is_verified_creator": True,
                "is_email_verified": True,
                "badge_title": "Verified Scholar",
                "specialty": "Quranic Studies",
                "institution": "Al-Azhar University • Yaqeen Alum",
                "bio": "Sharing daily reminders on purifying the heart (Tazkiyah), Seerah insights, and nurturing mindful family homes. Guided by verified authentic sources.",
                "avatar_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDQJjRkz_bGa6CkvIUG9qyKhajX0bv0rjmA8KWgedodUDI85TBlXVzTqeO0hfZ6aP5WCfujmuZEsMKBx3ScuENphqEfScl3CuUDFzBZjSCwBXFSWNPdvoGdPC3MVmIjbytZwevzbJ0G-iawZQzhR4qNpfYKcCJZa6DToXf86pJTYgsbEUOsfoDa-rsJlTAH1EYxTlRhjncyIEjbdlIhI_4l-m7viwha76CcKCNKBag",
                "followers_count": 34800,
                "following_count": 12,
                "uploads_count": 142,
                "barakah_views_count": 4_200_000,
                "onboarding_completed": True,
            },
        )
        if created:
            omar.set_password("BarakahScholar123!")
            omar.save()

        User.objects.filter(
            email__in=[
                "admin@barakah.app",
                "tariq@barakah.app",
                "omar.farooq@barakah.app",
            ]
        ).update(is_email_verified=True)

        # 4. Seed 12 Onboarding Topics
        for slug, name, icon_name, clips_count in ONBOARDING_TOPICS_SEED:
            Topic.objects.update_or_create(
                slug=slug,
                defaults={
                    "name": name,
                    "icon_name": icon_name,
                    "clips_count": clips_count,
                },
            )

        # 5. Seed Full Library Catalog
        now = timezone.now()
        for item in LIBRARY_CLIPS_SEED:
            clip_obj, _ = Clip.objects.update_or_create(
                title=item["title"],
                defaults={
                    "creator": omar,
                    "format": Clip.FormatChoices.REEL,
                    "caption": item["caption"],
                    "scholar_name": item["scholar_name"],
                    "institute_name": item["institute_name"],
                    "filter_key": item["filter_key"],
                    "category_label": item["category_label"],
                    "is_popular_this_week": item["is_popular_this_week"],
                    "duration_seconds": item["duration_seconds"],
                    "views_count": item["views_count"],
                    "likes_count": item["likes_count"],
                    "saves_count": item["saves_count"],
                    "poster_url": item["poster_url"],
                    "video_url": item["video_url"],
                    "verification_status": Clip.VerificationStatus.APPROVED,
                    "verified_at": now - timedelta(hours=item["hours_ago"]),
                },
            )
            # Backdate created_at so "Sort by Most Recent" orders them realistically
            Clip.objects.filter(id=clip_obj.id).update(
                created_at=now - timedelta(hours=item["hours_ago"])
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {len(LIBRARY_CLIPS_SEED)} verified Library clips (Popular This Week + Explore Short Clips)."
            )
        )
